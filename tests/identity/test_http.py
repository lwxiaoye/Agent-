import hashlib
import sqlite3
from dataclasses import replace

import pytest
from flask import jsonify
from werkzeug.security import check_password_hash, generate_password_hash

from app_factory import create_app
from identity.http import require_auth, require_role
from identity.repository import SQLiteIdentityRepository
from identity.service import AuthenticationError, IdentityService
from settings import Settings


class FakeService:
    def handle(self, message, session_id=None):
        return {"response": message, "session_id": session_id or "new"}


class FakeConversations:
    def create_session(self):
        return "00000000-0000-0000-0000-000000000001"

    def list_sessions(self):
        return []

    def get_session(self, session_id):
        return {"session_id": session_id}

    def delete_session(self, session_id):
        return True

    def health(self):
        return {"status": "ok"}


class FakeKnowledge:
    def health(self):
        return {"status": "ok"}

    def list_sources(self):
        return []


def make_app(tmp_path, *, app_env="development"):
    settings = replace(
        Settings.from_env(load_file=False).with_paths_resolved(tmp_path),
        app_env=app_env,
        flask_secret_key="test-signing-secret",
        database_path=tmp_path / "app.sqlite3",
    )
    repository = SQLiteIdentityRepository(settings.database_path)
    identity = IdentityService(repository, session_hours=settings.auth_session_hours)
    app = create_app(settings, FakeService(), FakeConversations(), FakeKnowledge(), identity)
    app.config["TESTING"] = True
    return app, repository, identity


def create_user(repository, email="admin@example.com", password="correct", roles=None):
    return repository.create_user(
        email, generate_password_hash(password), roles or {"admin"}
    )


def login(client, email="admin@example.com", password="correct"):
    return client.post("/api/auth/login", json={"email": email, "password": password})


def test_identity_service_login_stores_opaque_hash_and_logout_revokes(tmp_path):
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    expected = create_user(repository)
    service = IdentityService(repository, session_hours=12)

    user, session_token, csrf_token = service.login(" ADMIN@example.com ", "correct")

    assert user == expected
    assert len(session_token) >= 32
    assert len(csrf_token) >= 32
    with sqlite3.connect(repository.database_path) as connection:
        stored = connection.execute("SELECT token_hash FROM auth_sessions").fetchone()[0]
    assert stored == hashlib.sha256(session_token.encode()).hexdigest()
    assert session_token not in repository.database_path.read_bytes().decode("latin1")
    service.logout(session_token)
    assert service.authenticate(session_token) is None


@pytest.mark.parametrize(
    ("email", "password"),
    [("missing@example.com", "wrong"), ("admin@example.com", "wrong"), ("bad", "wrong")],
)
def test_identity_service_uses_one_generic_invalid_credentials_error(tmp_path, email, password):
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    create_user(repository)
    service = IdentityService(repository, session_hours=12)

    with pytest.raises(AuthenticationError, match="^invalid email or password$"):
        service.login(email, password)


def test_bootstrap_admin_is_idempotent_and_never_overwrites_password(tmp_path):
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    service = IdentityService(repository, session_hours=12)

    first = service.bootstrap_admin("admin@example.com", "original-password")
    second = service.bootstrap_admin("admin@example.com", "replacement-password")

    assert first == second
    record = repository.get_user_by_email("admin@example.com")
    assert check_password_hash(record["password_hash"], "original-password")
    assert not check_password_hash(record["password_hash"], "replacement-password")
    assert service.bootstrap_admin("", "password") is None
    assert service.bootstrap_admin("other@example.com", "") is None


def test_bootstrap_admin_elevates_existing_user_without_overwriting_password(tmp_path):
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    original = create_user(
        repository,
        email="admin@example.com",
        password="original-password",
        roles={"user"},
    )
    service = IdentityService(repository, session_hours=12)

    bootstrapped = service.bootstrap_admin("admin@example.com", "replacement-password")

    assert bootstrapped.user_id == original.user_id
    assert bootstrapped.roles == frozenset({"admin", "user"})
    record = repository.get_user_by_email("admin@example.com")
    assert check_password_hash(record["password_hash"], "original-password")
    assert not check_password_hash(record["password_hash"], "replacement-password")


def test_login_sets_cookie_contract_and_does_not_return_raw_session(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    create_user(repository)

    response = login(app.test_client())

    assert response.status_code == 200
    cookie = response.headers["Set-Cookie"]
    assert "agent_session=" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie
    assert "Path=/" in cookie
    payload = response.get_json()
    assert payload["email"] == "admin@example.com"
    assert payload["roles"] == ["admin", "user"]
    assert payload["csrf_token"]
    assert "session_token" not in payload
    assert payload["csrf_token"] not in cookie


def test_login_replaces_stale_auth_cookie_without_after_request_deleting_it(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    create_user(repository)
    client = app.test_client()
    client.set_cookie("agent_session", "invalid-session-cookie")

    response = login(client)

    assert response.status_code == 200
    assert client.get("/api/auth/me").status_code == 200


def test_login_persists_only_csrf_hash_with_server_side_auth_session(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    create_user(repository)
    client = app.test_client()

    response = login(client)

    csrf_token = response.get_json()["csrf_token"]
    session_token = client.get_cookie("agent_session").value
    with sqlite3.connect(repository.database_path) as connection:
        row = connection.execute(
            "SELECT token_hash, csrf_hash FROM auth_sessions"
        ).fetchone()
    assert row == (
        hashlib.sha256(session_token.encode()).hexdigest(),
        hashlib.sha256(csrf_token.encode()).hexdigest(),
    )
    assert csrf_token not in repository.database_path.read_bytes().decode("latin1")
    with client.session_transaction() as flask_session:
        assert "_agent_csrf_hash" not in flask_session


def test_production_login_cookie_is_secure(tmp_path):
    app, repository, _identity = make_app(tmp_path, app_env="production")
    create_user(repository)
    assert "Secure" in login(app.test_client()).headers["Set-Cookie"]


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"email": "admin@example.com"}, {"email": 1, "password": "x"}],
)
def test_login_validates_json_email_and_password(tmp_path, payload):
    app, _repository, _identity = make_app(tmp_path)
    client = app.test_client()
    response = (
        client.post("/api/auth/login", json=payload)
        if payload is not None
        else client.post("/api/auth/login", data="not-json", content_type="text/plain")
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "email and password are required"


def test_invalid_login_is_generic(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    create_user(repository)
    missing = login(app.test_client(), "missing@example.com", "wrong")
    wrong = login(app.test_client(), "admin@example.com", "wrong")
    assert missing.status_code == wrong.status_code == 401
    assert missing.get_json() == wrong.get_json() == {"error": "invalid email or password"}


def test_auth_required_and_me_never_returns_secrets(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    user = create_user(repository)
    client = app.test_client()
    assert client.get("/api/auth/me").status_code == 401
    login(client)
    assert client.get("/api/auth/me").get_json() == {
        "user_id": user.user_id,
        "email": "admin@example.com",
        "roles": ["admin", "user"],
    }


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/sessions"),
        ("get", "/api/knowledge/sources"),
        ("get", "/api/test"),
        ("post", "/api/chat"),
        ("post", "/api/new_session"),
        ("delete", "/api/sessions/00000000-0000-0000-0000-000000000001"),
    ],
)
def test_user_data_routes_require_authentication(tmp_path, method, path):
    app, _repository, _identity = make_app(tmp_path)

    response = getattr(app.test_client(), method)(path)

    assert response.status_code == 401
    assert response.get_json() == {"error": "authentication required"}


def test_expired_and_revoked_sessions_are_rejected_and_cookies_cleared(tmp_path):
    app, repository, identity = make_app(tmp_path)
    create_user(repository)
    for revoke in (False, True):
        client = app.test_client()
        login(client)
        token = client.get_cookie("agent_session").value
        if revoke:
            identity.logout(token)
        else:
            with sqlite3.connect(repository.database_path) as connection:
                connection.execute(
                    "UPDATE auth_sessions SET expires_at = '2000-01-01T00:00:00+00:00' WHERE token_hash = ?",
                    (hashlib.sha256(token.encode()).hexdigest(),),
                )
        response = client.get("/api/auth/me")
        assert response.status_code == 401
        assert "agent_session=;" in response.headers["Set-Cookie"]


def test_csrf_missing_wrong_and_correct(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    create_user(repository)
    client = app.test_client()
    csrf = login(client).get_json()["csrf_token"]
    assert client.post("/api/new_session").status_code == 403
    assert client.post("/api/new_session", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.post("/api/new_session", headers={"X-CSRF-Token": csrf}).status_code == 200


def test_logout_requires_csrf_revokes_and_clears_auth_state(tmp_path):
    app, repository, _identity = make_app(tmp_path)
    create_user(repository)
    client = app.test_client()
    csrf = login(client).get_json()["csrf_token"]
    response = client.post("/api/auth/logout", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert "agent_session=;" in response.headers["Set-Cookie"]
    assert client.get("/api/auth/me").status_code == 401


def test_role_decorator_allows_admin_and_rejects_user(tmp_path):
    app, repository, _identity = make_app(tmp_path)

    @app.get("/api/admin/probe")
    @require_auth
    @require_role("admin")
    def admin_probe():
        return jsonify({"ok": True})

    create_user(repository)
    create_user(repository, "user@example.com", roles={"user"})
    admin_client = app.test_client()
    user_client = app.test_client()
    login(admin_client)
    login(user_client, "user@example.com")
    assert admin_client.get("/api/admin/probe").status_code == 200
    assert user_client.get("/api/admin/probe").status_code == 403
