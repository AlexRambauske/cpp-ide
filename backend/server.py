from __future__ import annotations

import fcntl
import hmac
import hashlib
import atexit
import json
import signal
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from functools import wraps
from typing import Callable

from flask import Flask, jsonify, redirect, request, render_template, session
from werkzeug.security import check_password_hash, generate_password_hash


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
USERS_DIR = DATA_DIR / "users"
RUNNERS_DIR = DATA_DIR / "runners"
DB_PATH = DATA_DIR / "app.db"
DATA_DIR.mkdir(parents=True, exist_ok=True)
USERS_DIR.mkdir(parents=True, exist_ok=True)
RUNNERS_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(
    __name__,
    static_folder=str(BASE_DIR / "static"),
    template_folder=str(BASE_DIR / "templates"),
)

is_production = os.getenv("APP_ENV", "").lower() == "production"
secret_key = os.getenv("CPP_IDE_SESSION_SECRET")
if is_production and (not secret_key or len(secret_key) < 32):
    raise RuntimeError("CPP_IDE_SESSION_SECRET must contain at least 32 characters in production")

# Sign-in goes through alexram.app accounts. This site never sees those passwords: the
# browser comes back with a one-time code, swapped for the account id with a direct call
# to alexram.app that carries this site's own secret.
SSO_APP_ID = "cpp-ide"
SSO_SECRET = os.getenv("ALEXRAM_SSO_SECRET", "")
SSO_ORIGIN = os.getenv("ALEXRAM_SSO_ORIGIN", "https://alexram.app").rstrip("/")
SSO_INTERNAL = os.getenv("ALEXRAM_SSO_INTERNAL", "http://127.0.0.1:5003").rstrip("/")
SSO_STATE_SECONDS = 600
SSO_SUB_RE = re.compile(r"^[0-9a-f]{32}$")
SSO_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,24}$")
if is_production and len(SSO_SECRET) < 32:
    raise RuntimeError("ALEXRAM_SSO_SECRET must contain at least 32 characters in production")

app.config.update(
    SECRET_KEY=secret_key or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=is_production,
    PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
    MAX_CONTENT_LENGTH=250 * 1024,
)

MAX_CODE_BYTES = 200 * 1024
MAX_STDIN_BYTES = 100 * 1024
MAX_OUTPUT_BYTES = 100 * 1024
MAX_USER_SAVE_BYTES = int(os.getenv("CPP_IDE_MAX_USER_SAVE_BYTES", str(50 * 1024 * 1024)))
MAX_PERSISTENT_RUNNERS = max(1, int(os.getenv("CPP_IDE_MAX_PERSISTENT_RUNNERS", "25")))
MAX_CONCURRENT_RUNNERS = max(1, int(os.getenv("CPP_IDE_MAX_CONCURRENT_RUNNERS", "8")))
# Built from runner/Dockerfile: gcc:14 plus /usr/local/bin/cpp-ide-launch, which
# runs user programs under a seccomp filter that forbids execve/execveat (no
# system(), popen() or shells from user code).
# The image also carries a precompiled <bits/stdc++.h> built for COMPILE_FLAGS.
RUNNER_IMAGE = os.getenv("CPP_RUNNER_IMAGE", "cpp-ide-runner:2")
RUNNER_LAUNCHER = "/usr/local/bin/cpp-ide-launch"
# Must match the flags in runner/Dockerfile, or the precompiled header goes unused.
COMPILE_FLAGS = "-std=c++23 -O2 -pipe -fstack-protector-strong -D_FORTIFY_SOURCE=2"
# Address-space caps enforced with ulimit -v, per process.
RUN_MEMORY_KB = max(65536, int(os.getenv("CPP_IDE_RUN_MEMORY_KB", str(512 * 1024))))
COMPILE_MEMORY_KB = max(262144, int(os.getenv("CPP_IDE_COMPILE_MEMORY_KB", str(1536 * 1024))))
# Memory cgroup limit for each runner container (Docker --memory), for everything in it
# together, /workspace and /tmp included. Needs the kernel's memory cgroup, which Raspberry
# Pi OS turns off unless cmdline.txt has cgroup_enable=memory.
RUNNER_MEMORY_MB = max(256, int(os.getenv("CPP_IDE_RUNNER_MEMORY_MB", "1024")))

RUNNER_LOCKS_GUARD = threading.Lock()
ENSURED_RUNNERS: set[str] = set()
RUNNER_CREATION_LOCK = threading.Lock()
GLOBAL_RUN_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_RUNNERS)
DOCKER_INFO_CACHE: tuple[float, bool] = (0.0, False)


class RunnerLock:
    """One run at a time per user, across threads and across gunicorn worker processes
    (each worker has its own memory, so a threading lock alone lets two workers share a
    runner's /workspace at once)."""

    def __init__(self, user_id: str):
        self.thread_lock = threading.Lock()
        digest = hashlib.sha256(f"cpp-ide:{user_id}".encode("utf-8")).hexdigest()[:24]
        self.path = RUNNERS_DIR / f"{digest}.lock"
        self.fd: int | None = None

    def acquire(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        if not self.thread_lock.acquire(timeout=timeout):
            return False
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            self.thread_lock.release()
            return False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    self.thread_lock.release()
                    return False
                time.sleep(0.02)

    def release(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            os.close(fd)  # closing the descriptor drops the flock
        self.thread_lock.release()


RUNNER_LOCKS: dict[str, RunnerLock] = {}


def runner_lock(user_id: str) -> RunnerLock:
    with RUNNER_LOCKS_GUARD:
        lock = RUNNER_LOCKS.get(user_id)
        if lock is None:
            lock = RunnerLock(user_id)
            RUNNER_LOCKS[user_id] = lock
        return lock

MAX_PASSWORD_LENGTH = 1024


def db() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def init_db() -> None:
    with db() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rate_limits (
                key TEXT PRIMARY KEY,
                window_start INTEGER NOT NULL,
                count INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                action TEXT NOT NULL,
                ip TEXT,
                created_at INTEGER NOT NULL
            );
            """
        )
        # Every gunicorn worker runs this at import. The write lock makes them take turns, so a
        # second worker sees the first one's columns instead of failing to add them again.
        connection.execute("BEGIN IMMEDIATE")
        # Repair a CREATE TABLE typo from older iterations if a DB has that exact schema.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(users)").fetchall()}
        if "created_at" not in columns:
            connection.execute("ALTER TABLE users ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
        # sso_sub: the alexram.app account this user belongs to (NULL = old account not merged yet).
        # sso_epoch: bumped to sign every session of this user out.
        if "sso_sub" not in columns:
            connection.execute("ALTER TABLE users ADD COLUMN sso_sub TEXT")
        if "sso_epoch" not in columns:
            connection.execute("ALTER TABLE users ADD COLUMN sso_epoch INTEGER NOT NULL DEFAULT 0")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS users_sso_sub ON users(sso_sub) WHERE sso_sub IS NOT NULL"
        )


init_db()


def client_ip() -> str:
    # Do not trust forwarding headers unless the deployment explicitly opts in.
    if os.getenv("TRUST_PROXY", "").lower() in {"1", "true", "yes"}:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            candidate = forwarded.split(",", 1)[0].strip()
            if len(candidate) <= 45:
                return candidate
    return request.remote_addr or "unknown"


def rate_limit(key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
    now = int(time.time())
    window_start = now - (now % window_seconds)
    storage_key = f"{key}:{window_start}"
    with db() as connection:
        row = connection.execute(
            "SELECT count FROM rate_limits WHERE key = ?", (storage_key,)
        ).fetchone()
        count = 0 if row is None else int(row["count"])
        if count >= limit:
            return False, max(1, window_start + window_seconds - now)
        connection.execute(
            """
            INSERT INTO rate_limits (key, window_start, count)
            VALUES (?, ?, 1)
            ON CONFLICT(key) DO UPDATE SET count = count + 1
            """,
            (storage_key, window_start),
        )
        connection.execute(
            "DELETE FROM rate_limits WHERE window_start < ?", (now - window_seconds * 2,)
        )
    return True, 0


def audit(user_id: str | None, action: str) -> None:
    now = int(time.time())
    with db() as connection:
        connection.execute(
            "INSERT INTO audit_log (user_id, action, ip, created_at) VALUES (?, ?, ?, ?)",
            (user_id, action[:64], client_ip()[:45], now),
        )
        connection.execute(
            "DELETE FROM audit_log WHERE created_at < ?",
            (now - 90 * 24 * 60 * 60,),
        )


def ensure_csrf() -> str:
    token = session.get("csrf")
    if not isinstance(token, str) or len(token) < 32:
        token = secrets.token_urlsafe(32)
        session["csrf"] = token
    return token


def csrf_required(view: Callable):
    @wraps(view)
    def wrapped(*args, **kwargs):
        token = ensure_csrf()
        supplied = request.headers.get("X-CSRF-Token", "")
        if not supplied or not hmac.compare_digest(supplied, token):
            return jsonify({"status": "error", "message": "Invalid CSRF token"}), 403
        return view(*args, **kwargs)
    return wrapped


def session_user() -> dict | None:
    """The signed-in user, or None. Only users that belong to an alexram.app account can
    be signed in, and only while their sign-out counter still matches the session's."""
    user_id = session.get("user_id")
    epoch = session.get("sso_epoch")
    if not isinstance(user_id, str) or not isinstance(epoch, int):
        return None
    with db() as connection:
        user = connection.execute(
            "SELECT id, sso_sub, sso_epoch FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    if user is None or user["sso_sub"] is None or user["sso_epoch"] != epoch:
        return None
    display_name = session.get("display_name")
    return {"id": user["id"], "username": display_name if isinstance(display_name, str) else ""}


def login_required(view: Callable):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = session_user()
        if user is None:
            session.clear()
            return jsonify({"status": "error", "message": "Authentication required"}), 401
        request.current_user = user
        return view(*args, **kwargs)
    return wrapped


@app.after_request
def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store, private, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), usb=(), payment=()"
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if is_production:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self' data:; "
        "img-src 'self' data:; "
        "connect-src 'self' https://codeforces.com https://api.codetabs.com; "
        "worker-src 'self' blob:; child-src 'self' blob:; "
        "object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response


SIGNIN_MESSAGES = {
    "failed": "Sign-in did not finish. Please try again.",
    "expired": "That sign-in took too long. Please try again.",
}


@app.route("/")
def index():
    user = session_user()
    if user is None:
        session.clear()
    ensure_csrf()

    main_cpp_path = BASE_DIR / "templates" / "main.cpp"
    initial_code = main_cpp_path.read_text(encoding="utf-8") if main_cpp_path.is_file() else "// main.cpp unavailable\n"
    return render_template(
        "index.html",
        initial_code=initial_code,
        authenticated=user is not None,
        username=user["username"] if user else "",
        csrf_token=ensure_csrf(),
        signin_error=SIGNIN_MESSAGES.get(request.args.get("signin", ""), "") if user is None else "",
    )


@app.route("/api/csrf")
def csrf_api():
    return jsonify({"status": "ok", "csrf": ensure_csrf()})


@app.route("/api/me")
def me():
    user = session_user()
    if user is None:
        session.clear()
        return jsonify({"status": "error", "authenticated": False}), 401
    return jsonify({"status": "ok", "authenticated": True, "username": user["username"]})


@app.route("/api/template")
@login_required
def template_code():
    main_cpp_path = BASE_DIR / "templates" / "main.cpp"
    if not main_cpp_path.is_file():
        return jsonify({"status": "ok", "code": "// main.cpp unavailable\n"})
    try:
        code = main_cpp_path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        code = "// main.cpp unavailable\n"
    return jsonify({"status": "ok", "code": code})


# Accounts are made and signed in to at alexram.app. Old accounts of this site cannot sign
# in on their own any more; alexram.app merges them by checking their old password through
# /internal/sso/verify and /internal/sso/link below.
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_hex(16), method="scrypt")
UNUSABLE_PASSWORD_HASH = "!"  # never matches: users made through alexram.app have no password here


@app.route("/auth/sso/start")
def sso_start():
    state = secrets.token_urlsafe(32)
    session.clear()
    ensure_csrf()
    session["sso_state"] = state
    session["sso_state_at"] = int(time.time())
    query = urllib.parse.urlencode({"app": SSO_APP_ID, "state": state})
    return redirect(f"{SSO_ORIGIN}/sso/authorize?{query}", code=303)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The secret goes to alexram.app and nowhere else, not even through a redirect."""

    def redirect_request(self, *args, **kwargs):
        return None


def exchange_sso_code(code: str) -> dict | None:
    request_body = json.dumps({"app": SSO_APP_ID, "code": code}).encode("utf-8")
    exchange = urllib.request.Request(
        f"{SSO_INTERNAL}/sso/token",
        data=request_body,
        method="POST",
        headers={
            "Authorization": f"Bearer {SSO_SECRET}",
            "Content-Type": "application/json",
            "Host": urllib.parse.urlsplit(SSO_ORIGIN).netloc,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(exchange, timeout=10) as response:
            data = json.loads(response.read(16 * 1024))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    sub, name = data.get("sub"), data.get("username")
    if not isinstance(sub, str) or not SSO_SUB_RE.fullmatch(sub):
        return None
    if not isinstance(name, str) or not SSO_NAME_RE.fullmatch(name):
        return None
    return {"sub": sub, "username": name}


@app.route("/auth/sso/callback")
def sso_callback():
    expected = session.pop("sso_state", None)
    started = session.pop("sso_state_at", 0)
    state = request.args.get("state", "")
    code = request.args.get("code", "")
    if (not isinstance(expected, str) or not state
            or not hmac.compare_digest(expected.encode(), state.encode())):
        return redirect("/?signin=failed", code=303)
    if not isinstance(started, int) or time.time() - started > SSO_STATE_SECONDS:
        return redirect("/?signin=expired", code=303)
    if not 20 <= len(code) <= 128 or len(SSO_SECRET) < 32:
        return redirect("/?signin=failed", code=303)
    identity = exchange_sso_code(code)
    if identity is None:
        return redirect("/?signin=failed", code=303)

    created = False
    try:
        with db() as connection:
            user = connection.execute(
                "SELECT id, sso_epoch FROM users WHERE sso_sub = ?", (identity["sub"],)
            ).fetchone()
            if user is None:
                # First visit with an account that chose to start fresh on this site.
                user_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT INTO users (id, username, password_hash, created_at, sso_sub, sso_epoch) "
                    "VALUES (?, ?, ?, ?, ?, 0)",
                    (user_id, f"sso:{identity['sub']}", UNUSABLE_PASSWORD_HASH, int(time.time()), identity["sub"]),
                )
                user = {"id": user_id, "sso_epoch": 0}
                created = True
    except sqlite3.IntegrityError:
        # Two sign-ins raced to create the same user; the other one won.
        return redirect("/auth/sso/start", code=303)
    if created:
        audit(user["id"], "signup")
    (USERS_DIR / user["id"] / "saves").mkdir(parents=True, exist_ok=True)

    session.clear()
    ensure_csrf()
    session["user_id"] = user["id"]
    session["sso_epoch"] = user["sso_epoch"]
    session["display_name"] = identity["username"]
    session.permanent = True
    audit(user["id"], "login")
    return redirect("/", code=303)


@app.route("/auth/logout", methods=["POST"])
@csrf_required
def logout():
    audit(session.get("user_id"), "logout")
    session.clear()
    ensure_csrf()
    query = urllib.parse.urlencode({"app": SSO_APP_ID})
    return jsonify({"status": "ok", "redirect": f"{SSO_ORIGIN}/sso/logout?{query}"})


def internal_request_ok() -> bool:
    """Calls from alexram.app come straight to the loopback port with this site's secret.
    Anything that came through nginx or the tunnel carries forwarding headers and is refused."""
    if len(SSO_SECRET) < 32:
        return False
    if request.remote_addr not in ("127.0.0.1", "::1"):
        return False
    for header in ("X-Forwarded-For", "X-Real-IP", "X-Forwarded-Proto", "CF-Connecting-IP", "Forwarded"):
        if header in request.headers:
            return False
    supplied = request.headers.get("Authorization", "")
    return hmac.compare_digest(supplied.encode(), f"Bearer {SSO_SECRET}".encode())


def internal_payload() -> dict | None:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def legacy_user(data: dict):
    """Checks an old account's username and password. Returns (row, None) or (None, response)."""
    username = data.get("username")
    password = data.get("password")
    if (not isinstance(username, str) or not isinstance(password, str)
            or len(username) > 128 or len(password) > MAX_PASSWORD_LENGTH):
        return None, (jsonify({"valid": False}), 401)
    username = username.strip()
    allowed, _ = rate_limit(f"sso-legacy:{username.lower()}", 10, 900)
    if not allowed:
        return None, (jsonify({"valid": False}), 429)
    with db() as connection:
        user = connection.execute(
            "SELECT id, password_hash, sso_sub FROM users WHERE username = ? AND username NOT LIKE 'sso:%'",
            (username,),
        ).fetchone()
    # Hash even for unknown users so the time taken does not tell which usernames exist.
    stored = user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
    if not check_password_hash(stored, password) or user is None:
        audit(None, "failed_merge")
        return None, (jsonify({"valid": False}), 401)
    return user, None


@app.route("/internal/sso/verify", methods=["POST"])
def internal_verify():
    if not internal_request_ok():
        return jsonify({"error": "forbidden"}), 403
    data = internal_payload()
    if data is None:
        return jsonify({"valid": False}), 400
    user, failure = legacy_user(data)
    if failure:
        return failure
    return jsonify({"valid": True, "linked": user["sso_sub"] is not None})


@app.route("/internal/sso/link", methods=["POST"])
def internal_link():
    if not internal_request_ok():
        return jsonify({"error": "forbidden"}), 403
    data = internal_payload()
    if data is None or not isinstance(data.get("sub"), str) or not SSO_SUB_RE.fullmatch(data["sub"]):
        return jsonify({"ok": False}), 400
    user, failure = legacy_user(data)
    if failure:
        return failure
    with db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        taken = connection.execute("SELECT 1 FROM users WHERE sso_sub = ?", (data["sub"],)).fetchone()
        if taken:
            return jsonify({"ok": False, "error": "account_has_user"}), 409
        updated = connection.execute(
            "UPDATE users SET sso_sub = ?, sso_epoch = sso_epoch + 1 WHERE id = ? AND sso_sub IS NULL",
            (data["sub"], user["id"]),
        ).rowcount
    if updated != 1:
        return jsonify({"ok": False, "error": "already_linked"}), 409
    audit(user["id"], "merged")
    return jsonify({"ok": True})


@app.route("/internal/sso/revoke", methods=["POST"])
def internal_revoke():
    if not internal_request_ok():
        return jsonify({"error": "forbidden"}), 403
    data = internal_payload()
    if data is None or not isinstance(data.get("sub"), str) or not SSO_SUB_RE.fullmatch(data["sub"]):
        return jsonify({"ok": False}), 400
    with db() as connection:
        connection.execute("UPDATE users SET sso_epoch = sso_epoch + 1 WHERE sso_sub = ?", (data["sub"],))
    return jsonify({"ok": True})


def current_save_dir() -> Path:
    user_id = session["user_id"]
    save_dir = (USERS_DIR / user_id / "saves").resolve()
    allowed_parent = (USERS_DIR / user_id).resolve()
    if not save_dir.is_relative_to(allowed_parent):
        raise ValueError("Invalid user storage")
    save_dir.mkdir(parents=True, exist_ok=True)
    return save_dir


INVALID_CHARS = set('<>:"/\\|?*')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def validate_relative_path(relative: str, require_cpp: bool = False) -> str:
    if not isinstance(relative, str):
        raise ValueError("Invalid path")
    relative = relative.strip().replace("\\", "/")
    if not relative or len(relative) > 300 or "\x00" in relative:
        raise ValueError("Invalid path")
    parts = relative.split("/")
    if len(parts) > 6 or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Invalid path")
    for part in parts:
        if len(part) > 100 or any(char in INVALID_CHARS for char in part):
            raise ValueError("Invalid filename")
        if part.lower() == "deleted" and not (
            require_cpp and part == parts[-1] and part.lower().endswith(".cpp")
        ):
            raise ValueError("This folder name is reserved")
        if any(ord(char) < 32 or ord(char) == 127 for char in part):
            raise ValueError("Invalid filename")
        if part.endswith(" ") or part.endswith("."):
            raise ValueError("Invalid filename")
        root = Path(part).stem.upper()
        if root in WINDOWS_RESERVED_NAMES:
            raise ValueError("Reserved filename")
    if require_cpp and not parts[-1].lower().endswith(".cpp"):
        raise ValueError("Only .cpp files are allowed")
    return "/".join(parts)


def resolve_save_path(relative: str, require_cpp: bool = False) -> Path:
    relative = validate_relative_path(relative, require_cpp)
    base = current_save_dir().resolve()
    candidate = (base / Path(*relative.split("/"))).resolve()
    if not candidate.is_relative_to(base):
        raise ValueError("Invalid path")
    return candidate


def save_usage_bytes(base: Path) -> int:
    total = 0
    for entry in base.rglob("*"):
        if entry.is_symlink():
            continue
        if entry.is_file() and entry.suffix.lower() == ".cpp":
            try:
                total += entry.stat().st_size
            except OSError:
                continue
    return total


def list_saves(directory: Path, base: Path) -> list[dict]:
    items = []
    for entry in sorted(directory.iterdir(), key=lambda item: item.name.lower()):
        if entry.is_symlink():
            continue
        if entry.is_dir():
            if entry.name == "deleted":
                continue
            items.append({
                "type": "folder",
                "name": entry.name,
                "contents": list_saves(entry, base),
            })
        elif entry.is_file() and entry.suffix.lower() == ".cpp":
            items.append({"type": "file", "name": entry.name})
    return items


@app.route("/saves")
@login_required
def saves():
    base = current_save_dir()
    return jsonify({"status": "ok", "files": list_saves(base, base)})


@app.route("/save", methods=["POST"])
@login_required
@csrf_required
def save_file():
    allowed, retry = rate_limit(f"save:{request.current_user['id']}", 60, 60)
    if not allowed:
        return jsonify({"status": "error", "message": "Too many save requests"}), 429
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "Invalid request"}), 400
    filename = str(data.get("filename", "")).strip().replace("\\", "/")
    code = data.get("code", "")
    overwrite = data.get("overwrite") is True
    if not isinstance(code, str):
        return jsonify({"status": "error", "message": "Invalid code"}), 400
    if len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return jsonify({"status": "error", "message": "File is too large"}), 413
    if not filename.lower().endswith(".cpp"):
        filename += ".cpp"
    try:
        dest = resolve_save_path(filename, require_cpp=True)
    except ValueError as error:
        return jsonify({"status": "invalid_filename", "message": str(error)}), 400

    if dest.exists():
        if dest.is_symlink():
            return jsonify({"status": "error", "message": "Invalid file"}), 400
        if not overwrite:
            return jsonify({"status": "exists", "message": "File exists. Overwrite?"}), 200

    base = current_save_dir()
    existing_size = dest.stat().st_size if dest.is_file() and not dest.is_symlink() else 0
    projected = save_usage_bytes(base) - existing_size + len(code.encode("utf-8", "replace"))
    if projected > MAX_USER_SAVE_BYTES:
        return jsonify({"status": "error", "message": "User save quota exceeded"}), 413

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{uuid.uuid4().hex}.tmp")
    tmp.write_text(code, encoding="utf-8", newline="")
    os.replace(tmp, dest)
    audit(request.current_user["id"], "save")
    return jsonify({"status": "ok", "filename": dest.relative_to(current_save_dir()).as_posix()})


@app.route("/load")
@login_required
def load_file():
    filename = request.args.get("filename", "")
    try:
        path = resolve_save_path(filename, require_cpp=True)
    except ValueError as error:
        return jsonify({"status": "error", "message": str(error)}), 400
    if path.is_symlink() or not path.is_file():
        return jsonify({"status": "error", "message": "File not found"}), 404
    try:
        content = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return jsonify({"status": "error", "message": "Unreadable file"}), 400
    if len(content.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return jsonify({"status": "error", "message": "File is too large"}), 413
    return jsonify({"status": "ok", "code": content})


def move_to_deleted(source: Path) -> Path:
    base = current_save_dir()
    deleted = (base / "deleted").resolve()
    if deleted.is_symlink():
        raise ValueError("Invalid deleted directory")
    deleted.mkdir(parents=True, exist_ok=True)
    destination = deleted / f"{source.name}.{uuid.uuid4().hex}"
    source.rename(destination)
    return destination


@app.route("/delete", methods=["POST"])
@login_required
@csrf_required
def delete_file():
    allowed, retry = rate_limit(f"mutation:{request.current_user['id']}", 60, 60)
    if not allowed:
        return jsonify({"status": "error", "message": "Too many mutation requests"}), 429
    data = request.get_json(silent=True) or {}
    try:
        path = resolve_save_path(str(data.get("filename", "")), require_cpp=True)
    except ValueError as error:
        return jsonify({"status": "error", "message": str(error)}), 400
    if path.is_symlink() or not path.is_file():
        return jsonify({"status": "error", "message": "File not found"}), 404
    move_to_deleted(path)
    audit(request.current_user["id"], "delete")
    return jsonify({"status": "ok"})


@app.route("/rename", methods=["POST"])
@login_required
@csrf_required
def rename_file():
    allowed, retry = rate_limit(f"mutation:{request.current_user['id']}", 60, 60)
    if not allowed:
        return jsonify({"status": "error", "message": "Too many mutation requests"}), 429
    data = request.get_json(silent=True) or {}
    old_name = str(data.get("old_name", "")).strip()
    new_name = str(data.get("new_name", "")).strip()
    if not new_name.lower().endswith(".cpp"):
        new_name += ".cpp"
    try:
        old_path = resolve_save_path(old_name, require_cpp=True)
        if "/" not in new_name and "\\" not in new_name:
            parent_relative = old_path.parent.relative_to(current_save_dir()).as_posix()
            new_name = new_name if parent_relative == "." else f"{parent_relative}/{new_name}"
        new_path = resolve_save_path(new_name, require_cpp=True)
    except ValueError as error:
        return jsonify({"status": "error", "message": str(error)}), 400
    if old_path.is_symlink() or not old_path.is_file():
        return jsonify({"status": "error", "message": "Original file not found"}), 404
    if new_path.exists() or new_path.is_symlink():
        return jsonify({"status": "error", "message": "A file with that name already exists"}), 409
    new_path.parent.mkdir(parents=True, exist_ok=True)
    os.rename(old_path, new_path)
    return jsonify({"status": "ok"})


@app.route("/rename-folder", methods=["POST"])
@login_required
@csrf_required
def rename_folder():
    allowed, retry = rate_limit(f"mutation:{request.current_user['id']}", 60, 60)
    if not allowed:
        return jsonify({"status": "error", "message": "Too many mutation requests"}), 429
    data = request.get_json(silent=True) or {}
    old_name = str(data.get("old_name", "")).strip()
    new_name = str(data.get("new_name", "")).strip()
    if "/" in new_name or "\\" in new_name:
        return jsonify({"status": "error", "message": "Invalid folder name"}), 400
    try:
        old_path = resolve_save_path(old_name)
        validate_relative_path(new_name)
        new_path = (old_path.parent / new_name).resolve()
    except ValueError as error:
        return jsonify({"status": "error", "message": str(error)}), 400
    if old_path.is_symlink() or not old_path.is_dir():
        return jsonify({"status": "error", "message": "Original folder not found"}), 404
    if not new_path.is_relative_to(current_save_dir()) or new_path.exists():
        return jsonify({"status": "error", "message": "Invalid or existing folder name"}), 409
    os.rename(old_path, new_path)
    return jsonify({"status": "ok"})


@app.route("/delete-folder", methods=["POST"])
@login_required
@csrf_required
def delete_folder():
    allowed, retry = rate_limit(f"mutation:{request.current_user['id']}", 60, 60)
    if not allowed:
        return jsonify({"status": "error", "message": "Too many mutation requests"}), 429
    data = request.get_json(silent=True) or {}
    try:
        path = resolve_save_path(str(data.get("foldername", "")))
    except ValueError as error:
        return jsonify({"status": "error", "message": str(error)}), 400
    base = current_save_dir()
    if path == base or path.is_symlink() or not path.is_dir():
        return jsonify({"status": "error", "message": "Folder not found"}), 404
    move_to_deleted(path)
    return jsonify({"status": "ok"})


def docker_available() -> bool:
    global DOCKER_INFO_CACHE
    now = time.monotonic()
    if now - DOCKER_INFO_CACHE[0] < 5:
        return DOCKER_INFO_CACHE[1]
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{json .ServerVersion}}"],
            capture_output=True,
            timeout=8,
            check=False,
        )
        available = result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        available = False
    DOCKER_INFO_CACHE = (now, available)
    return available


def runner_name(user_id: str) -> str:
    digest = hashlib.sha256(f"cpp-ide:{user_id}".encode("utf-8")).hexdigest()[:24]
    return f"cpp-ide-v2-{digest}"


def _ensure_runner_unlocked(user_id: str) -> str:
    name = runner_name(user_id)
    if name in ENSURED_RUNNERS:
        running = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if running.returncode == 0 and running.stdout.strip() == "true":
            return name

    # One docker call for everything we check (each call costs ~25 ms on the Pi).
    inspect = subprocess.run(
        ["docker", "inspect", "-f",
         "{{.State.Running}}\n{{.Config.Image}}\n{{.HostConfig.Memory}}\n{{json .HostConfig.Tmpfs}}", name],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    fields = inspect.stdout.split("\n", 3) if inspect.returncode == 0 else []
    workspace_ok = (
        len(fields) == 4
        and '"/workspace":' in fields[3]
        and "mode=1777" in fields[3]
        # Recreate runners built from an older image (e.g. one without the launcher)
        # or with an older memory limit.
        and fields[1].strip() == RUNNER_IMAGE
        # (0 when the kernel has no memory cgroup and docker dropped the limit)
        and fields[2].strip() in (str(RUNNER_MEMORY_MB * 1024 * 1024), "0")
    )
    if inspect.returncode == 0:
        if workspace_ok:
            if fields[0].strip() != "true":
                subprocess.run(
                    ["docker", "start", name],
                    capture_output=True,
                    timeout=8,
                    check=True,
                )
            ENSURED_RUNNERS.add(name)
            return name
        subprocess.run(
            ["docker", "rm", "-f", name],
            capture_output=True,
            timeout=10,
            check=False,
        )

    count_result = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name=cpp-ide-v2-", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    existing_count = sum(
        1 for line in count_result.stdout.splitlines() if line.strip()
    ) if count_result.returncode == 0 else 0
    if existing_count >= MAX_PERSISTENT_RUNNERS:
        raise RuntimeError("persistent runner limit reached")

    subprocess.run(
        [
            "docker", "run", "-d",
            "--name", name,
            "--network", "none",
            "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
            "--tmpfs", "/workspace:rw,nosuid,nodev,exec,uid=65532,gid=65532,mode=1777,size=64m",
            "--memory", f"{RUNNER_MEMORY_MB}m",
            "--memory-swap", f"{RUNNER_MEMORY_MB}m",
            "--cpus", "1",
            "--pids-limit", "64",
            "--security-opt", "no-new-privileges",
            "--cap-drop", "ALL",
            "--user", "65532:65532",
            RUNNER_IMAGE,
            "sh", "-c",
            "while true; do sleep 3600; done",
        ],
        capture_output=True,
        timeout=20,
        check=True,
    )
    ENSURED_RUNNERS.add(name)
    return name


def ensure_runner(user_id: str) -> str:
    with RUNNER_CREATION_LOCK:
        return _ensure_runner_unlocked(user_id)


# Kills everything a program left running in the runner and empties its folders.
RESET_SCRIPT = (
    "for pid in $(ps -eo pid=); do "
    "[ \"$pid\" = 1 ] && continue; "
    "[ \"$pid\" = $$ ] && continue; "
    "kill -9 \"$pid\" 2>/dev/null || true; "
    "done; "
    "find /workspace/cpp-ide -mindepth 1 -delete 2>/dev/null || true; "
    "find /tmp -mindepth 1 -delete 2>/dev/null || true"
)


def reset_runner(name: str) -> None:
    subprocess.run(
        [
            "docker", "exec", name, "sh", "-c", RESET_SCRIPT,
        ],
        capture_output=True,
        timeout=5,
        check=False,
    )


def stop_and_reset_runner(name: str) -> None:
    reset_runner(name)


def cleanup_runners() -> None:
    try:
        result = subprocess.run(
            ["docker", "ps", "-a", "--filter", "name=cpp-ide-", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if names:
            subprocess.run(
                ["docker", "rm", "-f", *names],
                capture_output=True,
                timeout=20,
                check=False,
            )
    except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired):
        pass
    ENSURED_RUNNERS.clear()


atexit.register(cleanup_runners)


def handle_shutdown_signal(signum, _frame) -> None:
    cleanup_runners()
    raise SystemExit(128 + signum)


@app.route("/run", methods=["POST"])
@login_required
@csrf_required
def run_code():
    allowed, retry = rate_limit(f"run:{request.current_user['id']}", 30, 60)
    if not allowed:
        response = jsonify({"status": "error", "message": "Execution rate limit reached"})
        response.status_code = 429
        response.headers["Retry-After"] = str(retry)
        return response

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "Invalid request"}), 400
    code = data.get("code", "")
    stdin = data.get("input", "")
    if not isinstance(code, str) or not isinstance(stdin, str):
        return jsonify({"status": "error", "message": "Invalid code or input"}), 400
    if "\x00" in code or "\x00" in stdin:
        return jsonify({"status": "error", "message": "NUL bytes are not allowed"}), 400
    if len(code.encode("utf-8", "replace")) > MAX_CODE_BYTES:
        return jsonify({"status": "error", "message": "Code is too large"}), 413
    if len(stdin.encode("utf-8", "replace")) > MAX_STDIN_BYTES:
        return jsonify({"status": "error", "message": "Input is too large"}), 413
    if not docker_available():
        audit(request.current_user["id"], "run_blocked_docker")
        return jsonify({
            "status": "error",
            "error": "Secure execution is unavailable because Docker is not running.",
            "exit_code": -1,
        }), 503

    if not GLOBAL_RUN_SEMAPHORE.acquire(timeout=15):
        audit(request.current_user["id"], "run_capacity")
        return jsonify({
            "status": "error",
            "message": "Execution capacity reached",
        }), 503

    lock = runner_lock(request.current_user["id"])
    if not lock.acquire(timeout=15):
        GLOBAL_RUN_SEMAPHORE.release()
        return jsonify({"status": "error", "message": "Execution is busy"}), 429
    try:
        try:
            runner = ensure_runner(request.current_user["id"])
        except (subprocess.SubprocessError, subprocess.TimeoutExpired, OSError, RuntimeError):
            audit(request.current_user["id"], "run_unavailable")
            return jsonify({
                "status": "error",
                "error": "Secure execution could not start.",
                "exit_code": -1,
            }), 503

        # Each docker exec costs ~85 ms on the Pi, so a run uses two: one writes the
        # source and compiles it, one runs the program and then cleans the runner.
        needs_reset = True
        try:
            compile_marker = f"__CPP_IDE_COMPILE_NS_{uuid.uuid4().hex}__"
            compile_start = time.perf_counter()
            try:
                compile_proc = subprocess.run(
                    [
                        "docker", "exec", "-i", runner, "sh", "-c",
                        "{ rm -rf /workspace/cpp-ide && mkdir -m 700 /workspace/cpp-ide && "
                        "head -c 204800 > /workspace/cpp-ide/main.cpp; } || exit 97; "
                        "start=$(date +%s%N); "
                        "ulimit -f 1024; "
                        f"ulimit -v {COMPILE_MEMORY_KB}; "
                        f"timeout -k 1s 20s g++ {COMPILE_FLAGS} "
                        "/workspace/cpp-ide/main.cpp -o /workspace/cpp-ide/main "
                        "> /workspace/cpp-ide/compiler.stdout 2> /workspace/cpp-ide/compiler.stderr; status=$?; "
                        "if [ $status -eq 0 ]; then chmod 700 /workspace/cpp-ide/main; fi; "
                        "end=$(date +%s%N); "
                        f"printf '\\n{compile_marker}%s' \"$((end-start))\" >&2; "
                        "head -c 65536 /workspace/cpp-ide/compiler.stdout; "
                        "head -c 65536 /workspace/cpp-ide/compiler.stderr >&2; "
                        "exit $status",
                    ],
                    input=code.encode("utf-8"),
                    capture_output=True,
                    timeout=24,
                )
            except OSError:
                return jsonify({
                    "status": "error",
                    "error": "Secure execution setup failed.",
                    "exit_code": -1,
                }), 503
            except subprocess.TimeoutExpired:
                return jsonify({
                    "status": "error",
                    "error": "Compilation timed out.",
                    "compile_time": 22,
                    "exit_code": -1,
                }), 504
            compile_proc.stderr = (compile_proc.stderr or b"").decode("utf-8", "replace")
            compile_proc.stdout = (compile_proc.stdout or b"").decode("utf-8", "replace")
            compile_time = round(time.perf_counter() - compile_start, 4)
            marker_match = re.search(rf"{re.escape(compile_marker)}([0-9]+)", compile_proc.stderr or "")
            if marker_match:
                compile_time = round(int(marker_match.group(1)) / 1_000_000_000, 4)
                compile_proc.stderr = re.sub(rf"\n?{re.escape(compile_marker)}[0-9]+", "", compile_proc.stderr)
            if not marker_match:  # the source could not be written, or docker exec failed
                return jsonify({
                    "status": "error",
                    "error": "Secure execution setup failed.",
                    "exit_code": -1,
                }), 503
            if compile_proc.returncode != 0:
                needs_reset = False  # no user code ran; the next run starts a fresh folder
                compiler_output = "\n".join(
                    value for value in (compile_proc.stdout, compile_proc.stderr) if value
                ).strip()
                return jsonify({
                    "status": "ok",
                    "error": compiler_output or "Compilation failed.",
                    "compile_time": compile_time,
                    "exit_code": compile_proc.returncode,
                })

            run_marker = f"__CPP_IDE_RUN_NS_{uuid.uuid4().hex}__"
            run_start = time.perf_counter()
            try:
                run_proc = subprocess.run(
                    [
                        "docker", "exec", "-i", runner, "sh", "-c",
                        "start=$(date +%s%N); "
                        "ulimit -f 1024; "
                        f"ulimit -v {RUN_MEMORY_KB}; "
                        f"timeout -k 1s 5s {RUNNER_LAUNCHER} /workspace/cpp-ide/main "
                        "> /workspace/cpp-ide/program.stdout 2> /workspace/cpp-ide/program.stderr; status=$?; "
                        "end=$(date +%s%N); "
                        f"printf '\\n{run_marker}%s' \"$((end-start))\" >&2; "
                        "head -c 102400 /workspace/cpp-ide/program.stdout; "
                        "head -c 102400 /workspace/cpp-ide/program.stderr >&2; "
                        f"{RESET_SCRIPT}; "
                        "exit $status",
                    ],
                    input=stdin.encode("utf-8"),
                    capture_output=True,
                    timeout=7,
                )
                # The run script already killed leftovers and emptied the folders.
                needs_reset = not re.search(rf"{re.escape(run_marker)}[0-9]+",
                                            (run_proc.stderr or b"").decode("utf-8", "replace"))
                run_proc.stdout = (run_proc.stdout or b"").decode("utf-8", "replace")
                run_proc.stderr = (run_proc.stderr or b"").decode("utf-8", "replace")
                runtime = round(time.perf_counter() - run_start, 4)
                marker_match = re.search(rf"{re.escape(run_marker)}([0-9]+)", run_proc.stderr or "")
                if marker_match:
                    runtime = round(int(marker_match.group(1)) / 1_000_000_000, 4)
                    run_proc.stderr = re.sub(rf"\n?{re.escape(run_marker)}[0-9]+", "", run_proc.stderr)
                if len(run_proc.stdout.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
                    run_proc.stdout = run_proc.stdout[:MAX_OUTPUT_BYTES]
                if len(run_proc.stderr.encode("utf-8", "replace")) > MAX_OUTPUT_BYTES:
                    run_proc.stderr = run_proc.stderr[:MAX_OUTPUT_BYTES]
                audit(request.current_user["id"], "run")
                return jsonify({
                    "status": "ok",
                    "output": run_proc.stdout,
                    "error": run_proc.stderr,
                    "compile_time": compile_time,
                    "runtime": runtime,
                    "exit_code": run_proc.returncode,
                })
            except subprocess.TimeoutExpired:
                audit(request.current_user["id"], "run_timeout")
                return jsonify({
                    "status": "ok",
                    "error": "Execution timed out.",
                    "compile_time": compile_time,
                    "runtime": 5,
                    "exit_code": -1,
                })
            except OSError:
                return jsonify({
                    "status": "error",
                    "error": "Could not execute in the secure runner.",
                    "compile_time": compile_time,
                    "exit_code": -1,
                }), 500
        finally:
            if needs_reset:
                stop_and_reset_runner(runner)
    finally:
        lock.release()
        GLOBAL_RUN_SEMAPHORE.release()


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"status": "error", "message": "Request is too large"}), 413


@app.errorhandler(404)
def not_found(_error):
    if request.path.startswith("/api") or request.path in {
        "/run", "/save", "/load", "/saves", "/delete", "/rename",
        "/rename-folder", "/delete-folder",
    }:
        return jsonify({"status": "error", "message": "Not found"}), 404
    return render_template("index.html",
        initial_code="// main.cpp unavailable\n",
        authenticated=False,
        username="",
        csrf_token=ensure_csrf(),
    ), 404


if __name__ == "__main__":
    if is_production:
        raise RuntimeError(
            "Production mode requires a WSGI server; do not use Flask's development server."
        )
    cleanup_runners()
    signal.signal(signal.SIGINT, handle_shutdown_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_shutdown_signal)
    app.run(
        debug=False,
        host=os.getenv("CPP_IDE_HOST", "127.0.0.1"),
        port=int(os.getenv("CPP_IDE_PORT", "5004")),
        threaded=True,
    )
