import hashlib
import shutil
import sqlite3
import sys
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from werkzeug.security import generate_password_hash


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "backend"))

import server

SSO_SECRET = "s" * 48
INTERNAL = {"Authorization": f"Bearer {SSO_SECRET}"}


@pytest.fixture(autouse=True)
def sso_secret(monkeypatch):
    monkeypatch.setattr(server, "SSO_SECRET", SSO_SECRET)
    with sqlite3.connect(server.DB_PATH) as connection:
        connection.execute("DELETE FROM rate_limits WHERE key LIKE 'sso-legacy:%'")


def make_test_client():
    server.app.config.update(TESTING=True)
    return server.app.test_client()


def sub_for(name):
    return hashlib.md5(name.encode("utf-8")).hexdigest()


def sso_sign_in(client, name, sub=None):
    """Signs in the way alexram.app does, with the code exchange faked."""
    identity = {"sub": sub or sub_for(name), "username": name}
    with patch.object(server, "exchange_sso_code", return_value=identity):
        start = client.get("/auth/sso/start")
        assert start.status_code == 303
        state = parse_qs(urlsplit(start.location).query)["state"][0]
        response = client.get(f"/auth/sso/callback?code={'c' * 30}&state={state}")
    assert response.status_code == 303
    assert response.location == "/"
    return response


def csrf_of(client):
    return client.get("/api/csrf").get_json()["csrf"]


def remove_users(*where):
    with sqlite3.connect(server.DB_PATH) as connection:
        rows = connection.execute(
            "SELECT id FROM users WHERE " + " OR ".join(["sso_sub = ? OR username = ?"] * len(where)),
            [value for item in where for value in (item, item)],
        ).fetchall()
        for (user_id,) in rows:
            connection.execute("DELETE FROM users WHERE id = ?", (user_id,))
    for (user_id,) in rows:
        shutil.rmtree(server.USERS_DIR / user_id, ignore_errors=True)


def add_legacy_user(name, password):
    user_id = str(uuid.uuid4())
    with sqlite3.connect(server.DB_PATH) as connection:
        connection.execute(
            "INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, 0)",
            (user_id, name, generate_password_hash(password, method="scrypt")),
        )
    (server.USERS_DIR / user_id / "saves").mkdir(parents=True)
    (server.USERS_DIR / user_id / "saves" / "legacy.cpp").write_text("int main(){}", encoding="utf-8")
    return user_id


def test_authentication_gates():
    client = make_test_client()

    assert client.post("/run", json={"code": "int main(){}", "input": ""}).status_code == 401
    assert client.post("/save", json={"filename": "test.cpp", "code": ""}).status_code == 401
    assert client.get("/saves").status_code == 401
    assert client.get("/load?filename=test.cpp").status_code == 401


def test_csrf_required_for_mutations():
    client = make_test_client()
    name = f"csrf_{uuid.uuid4().hex[:8]}"
    sso_sign_in(client, name)
    try:
        assert client.post("/save", json={"filename": "x.cpp", "code": ""}).status_code == 403
        assert client.post("/auth/logout").status_code == 403
    finally:
        remove_users(sub_for(name))


def test_old_password_sign_in_and_sign_up_are_gone():
    client = make_test_client()
    csrf = csrf_of(client)
    for path in ("/auth/login", "/auth/signup"):
        response = client.post(path, headers={"X-CSRF-Token": csrf},
                               json={"username": "someone", "password": "CorrectHorseBattery1!"})
        assert response.status_code in (404, 405)


def test_sso_start_sends_the_browser_to_alexram():
    start = make_test_client().get("/auth/sso/start")
    target = urlsplit(start.location)
    assert (target.scheme, target.netloc, target.path) == ("https", "alexram.app", "/sso/authorize")
    query = parse_qs(target.query)
    assert query["app"] == ["cpp-ide"]
    assert len(query["state"][0]) >= 32


def test_sso_callback_requires_the_state_this_browser_was_given():
    client = make_test_client()
    with patch.object(server, "exchange_sso_code") as exchange:
        client.get("/auth/sso/start")
        assert client.get(f"/auth/sso/callback?code={'c' * 30}&state=wrong").location == "/?signin=failed"
        assert make_test_client().get(f"/auth/sso/callback?code={'c' * 30}&state=x").location == "/?signin=failed"
        exchange.assert_not_called()
    assert client.get("/api/me").status_code == 401


def test_sso_sign_in_save_rename_and_sign_out():
    client = make_test_client()
    name = f"user_{uuid.uuid4().hex[:8]}"
    sso_sign_in(client, name)
    try:
        assert client.get("/api/me").get_json()["username"] == name
        csrf = csrf_of(client)

        saved = client.post("/save", headers={"X-CSRF-Token": csrf},
                            json={"filename": "old.cpp", "code": "int main(){}"})
        assert saved.status_code == 200
        renamed = client.post("/rename", headers={"X-CSRF-Token": csrf},
                              json={"old_name": "old.cpp", "new_name": "new.cpp"})
        assert renamed.status_code == 200
        loaded = client.get("/load?filename=new.cpp")
        assert loaded.status_code == 200
        assert loaded.get_json()["code"] == "int main(){}"

        signed_out = client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
        assert signed_out.get_json()["redirect"] == "https://alexram.app/sso/logout?app=cpp-ide"
        assert client.get("/api/me").status_code == 401
    finally:
        remove_users(sub_for(name))


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Bearer wrong"},
    {**INTERNAL, "X-Forwarded-For": "203.0.113.5"},
    {**INTERNAL, "X-Real-IP": "203.0.113.5"},
    {**INTERNAL, "CF-Connecting-IP": "203.0.113.5"},
])
def test_internal_endpoints_refuse_anything_but_alexram(headers):
    client = make_test_client()
    payload = {"username": "x", "password": "y", "sub": sub_for("x")}
    for path in ("/internal/sso/verify", "/internal/sso/link", "/internal/sso/revoke"):
        assert client.post(path, headers=headers, json=payload).status_code == 403


def test_internal_endpoints_refuse_other_hosts():
    response = make_test_client().post("/internal/sso/verify", headers=INTERNAL, json={"username": "x", "password": "y"},
                                       environ_base={"REMOTE_ADDR": "192.0.2.7"})
    assert response.status_code == 403


def test_merging_an_old_account_keeps_its_files_and_ends_old_sessions():
    name = f"old_{uuid.uuid4().hex[:8]}"
    user_id = add_legacy_user(name, "old password 123")
    internal = make_test_client()
    sub = sub_for(name)
    try:
        assert internal.post("/internal/sso/verify", headers=INTERNAL,
                             json={"username": name, "password": "wrong"}).status_code == 401
        assert internal.post("/internal/sso/verify", headers=INTERNAL,
                             json={"username": name, "password": "old password 123"}).get_json() == {"valid": True, "linked": False}
        linked = internal.post("/internal/sso/link", headers=INTERNAL,
                               json={"username": name, "password": "old password 123", "sub": sub, "display_name": "New"})
        assert linked.get_json() == {"ok": True}
        assert internal.post("/internal/sso/link", headers=INTERNAL, json={
            "username": name, "password": "old password 123", "sub": sub_for("someone else")}).status_code == 409
        assert internal.post("/internal/sso/verify", headers=INTERNAL,
                             json={"username": name, "password": "old password 123"}).get_json()["linked"] is True

        browser = make_test_client()
        sso_sign_in(browser, "New", sub)
        assert browser.get("/api/me").get_json()["username"] == "New"
        assert "legacy.cpp" in browser.get("/saves").get_data(as_text=True)

        assert internal.post("/internal/sso/revoke", headers=INTERNAL, json={"sub": sub}).get_json() == {"ok": True}
        assert browser.get("/saves").status_code == 401
    finally:
        remove_users(user_id)


def test_users_made_through_alexram_cannot_be_merged():
    client = make_test_client()
    name = f"fresh_{uuid.uuid4().hex[:8]}"
    sso_sign_in(client, name)
    try:
        response = make_test_client().post("/internal/sso/verify", headers=INTERNAL,
                                           json={"username": f"sso:{sub_for(name)}", "password": "!"})
        assert response.status_code == 401
    finally:
        remove_users(sub_for(name))


def test_old_account_checks_are_throttled_per_username():
    name = f"slow_{uuid.uuid4().hex[:8]}"
    user_id = add_legacy_user(name, "old password 123")
    client = make_test_client()
    try:
        for _ in range(10):
            assert client.post("/internal/sso/verify", headers=INTERNAL,
                               json={"username": name, "password": "guess"}).status_code == 401
        assert client.post("/internal/sso/verify", headers=INTERNAL,
                           json={"username": name, "password": "old password 123"}).status_code == 429
    finally:
        remove_users(user_id)
