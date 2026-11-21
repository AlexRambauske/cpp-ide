import shutil
import sqlite3
import sys
import uuid
from pathlib import Path


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "backend"))

import server


def make_test_client():
    server.app.config.update(TESTING=True)
    return server.app.test_client()


def test_authentication_gates():
    client = make_test_client()

    assert client.post("/run", json={"code": "int main(){}", "input": ""}).status_code == 401
    assert client.post("/save", json={"filename": "test.cpp", "code": ""}).status_code == 401
    assert client.get("/saves").status_code == 401
    assert client.get("/load?filename=test.cpp").status_code == 401


def test_csrf_required_for_mutations():
    client = make_test_client()
    assert client.post("/auth/signup", json={
        "username": "no_csrf",
        "password": "CorrectHorseBattery1!",
    }).status_code == 403


def test_signup_save_root_rename_and_cleanup():
    client = make_test_client()
    client.get("/")
    csrf = client.get("/api/csrf").get_json()["csrf"]
    username = f"test_{uuid.uuid4().hex[:12]}"

    response = client.post(
        "/auth/signup",
        headers={"X-CSRF-Token": csrf},
        json={"username": username, "password": "CorrectHorseBattery1!"},
    )
    assert response.status_code == 200
    csrf = client.get("/api/csrf").get_json()["csrf"]

    saved = client.post(
        "/save",
        headers={"X-CSRF-Token": csrf},
        json={"filename": "old.cpp", "code": "int main(){}"},
    )
    assert saved.status_code == 200

    renamed = client.post(
        "/rename",
        headers={"X-CSRF-Token": csrf},
        json={"old_name": "old.cpp", "new_name": "new.cpp"},
    )
    assert renamed.status_code == 200

    loaded = client.get("/load?filename=new.cpp")
    assert loaded.status_code == 200
    assert loaded.get_json()["code"] == "int main(){}"

    client.post("/auth/logout", headers={"X-CSRF-Token": csrf})
    with sqlite3.connect(server.DB_PATH) as connection:
        row = connection.execute(
            "SELECT id FROM users WHERE username = ?", (username,)
        ).fetchone()
        if row:
            connection.execute("DELETE FROM users WHERE username = ?", (username,))
    if row:
        shutil.rmtree(server.USERS_DIR / row[0], ignore_errors=True)
