import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from flask import jsonify
from werkzeug.security import check_password_hash, generate_password_hash

import identity.service as identity_service_module
from app_factory import create_app
from identity.http import require_auth, require_role
from identity.repository import SQLiteIdentityRepository
from identity.service import AuthenticationError, IdentityService
from settings import Settings


class FakeService:
    def handle(self, message, session_id=None):
        return {"response": message, "session_id": session_id or "new"}


class FakeConversations:
    def create_session(self, owner_user_id):
        return "00000000-0000-0000-0000-000000000001"

    def list_sessions(self, owner_user_id):
        return []

    def get_session(self, owner_user_id, session_id):
        return {"session_id": session_id}

    def delete_session(self, owner_user_id, session_id):
        return True

    def health(self):
        return {"status": "ok"}


class FakeKnowledge:
    def health(self):
        return {"status": "ok"}

    def list_sources(self):
        return []


def make_app(tmp_path, *, app_env="development", login_limiter=None):
    settings = replace(
        Settings.from_env(load_file=False).with_paths_resolved(tmp_path),
        app_env=app_env,
        flask_secret_key="test-signing-secret",
        database_path=tmp_path / "app.sqlite3",
    )
    repository = SQLiteIdentityRepository(settings.database_path)
    identity = IdentityService(
        repository,
        session_hours=settings.auth_session_hours,
        login_limiter=login_limiter,
    )
    app = create_app(settings, FakeService(), FakeConversations(), FakeKnowledge(), identity)
    app.config["TESTING"] = True
    return app, repository, identity


def create_user(repository, email="admin@example.com", password="correct", roles=None):
    return repository.create_user(
        email, generate_password_hash(password), roles or {"admin"}
    )


def login(client, email="admin@example.com", password="correct"):
    return client.post("/api/auth/login", json={"email": email, "password": password})


class FakeClock:
    def __init__(self, initial=1_000.0):
        self.value = initial

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def make_login_limiter(
    database_path,
    *,
    clock=None,
    principal_attempts=2,
    source_attempts=20,
    window_seconds=60,
    max_buckets=64,
):
    return identity_service_module.SQLiteLoginAttemptLimiter(
        database_path,
        clock=clock,
        principal_attempts=principal_attempts,
        source_attempts=source_attempts,
        window_seconds=window_seconds,
        max_buckets=max_buckets,
    )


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


@pytest.mark.parametrize("email", ["missing@example.com", "bad", None])
def test_missing_or_invalid_user_executes_precomputed_dummy_password_verifier(
    tmp_path, monkeypatch, email
):
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    service = IdentityService(repository, session_hours=12)
    calls = []

    def recording_verifier(password_hash, password):
        calls.append((password_hash, password))
        return False

    monkeypatch.setattr(identity_service_module, "check_password_hash", recording_verifier)

    with pytest.raises(AuthenticationError, match="^invalid email or password$"):
        service.login(email, "wrong")

    assert calls == [(identity_service_module._DUMMY_PASSWORD_HASH, "wrong")]
    assert check_password_hash(identity_service_module._DUMMY_PASSWORD_HASH, "wrong") is False


def test_limited_principal_stops_expensive_password_verification(tmp_path, monkeypatch):
    repository = SQLiteIdentityRepository(tmp_path / "identity.sqlite3")
    limiter = make_login_limiter(
        repository.database_path,
        clock=FakeClock(),
        principal_attempts=2,
        source_attempts=20,
    )
    service = IdentityService(repository, session_hours=12, login_limiter=limiter)
    verifier_calls = 0

    def rejecting_verifier(_password_hash, _password):
        nonlocal verifier_calls
        verifier_calls += 1
        return False

    monkeypatch.setattr(identity_service_module, "check_password_hash", rejecting_verifier)

    for _ in range(2):
        with pytest.raises(AuthenticationError):
            service.login("missing@example.com", "wrong", source="198.51.100.8")
    with pytest.raises(identity_service_module.AuthenticationRateLimitError) as error:
        service.login("missing@example.com", "wrong", source="198.51.100.8")

    assert error.value.retry_after == 60
    assert verifier_calls == 2


def test_login_rate_limit_is_atomic_across_independent_sqlite_limiters(tmp_path):
    database = tmp_path / "identity.sqlite3"
    first = make_login_limiter(database, principal_attempts=3, source_attempts=100)
    second = make_login_limiter(database, principal_attempts=3, source_attempts=100)

    def reserve(index):
        limiter = first if index % 2 else second
        try:
            limiter.reserve("admin@example.com", "203.0.113.10")
        except identity_service_module.AuthenticationRateLimitError:
            return "limited"
        return "reserved"

    with ThreadPoolExecutor(max_workers=12) as executor:
        results = list(executor.map(reserve, range(12)))

    assert results.count("reserved") == 3
    assert results.count("limited") == 9


def test_login_rate_limit_initializes_concurrently_on_a_fresh_database(tmp_path):
    database = tmp_path / "identity.sqlite3"
    workers = 16
    barrier = Barrier(workers)

    def initialize(index):
        barrier.wait()
        limiter = make_login_limiter(database)
        limiter.reserve(f"user-{index}@example.com", f"203.0.113.{index + 1}")
        return limiter.tracked_bucket_count

    with ThreadPoolExecutor(max_workers=workers) as executor:
        counts = list(executor.map(initialize, range(workers)))

    assert len(counts) == workers
    assert make_login_limiter(database).tracked_bucket_count == workers * 2


def test_login_rate_limit_rejects_an_incompatible_owned_table(tmp_path):
    database = tmp_path / "identity.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE login_rate_limit_buckets (bucket_key TEXT PRIMARY KEY)"
        )

    with pytest.raises(RuntimeError, match="login rate limit schema is incompatible"):
        make_login_limiter(database)


def test_login_rate_limit_releases_database_file_without_garbage_collection(tmp_path):
    database = tmp_path / "identity.sqlite3"
    limiter = make_login_limiter(database)
    reservation = limiter.reserve("admin@example.com", "203.0.113.10")
    limiter.record_success(reservation)
    assert limiter.tracked_bucket_count == 0

    renamed = tmp_path / "renamed.sqlite3"
    database.rename(renamed)
    renamed.unlink()


def test_login_rate_limit_expires_and_cleans_bounded_storage(tmp_path):
    clock = FakeClock()
    limiter = make_login_limiter(
        tmp_path / "identity.sqlite3",
        clock=clock,
        principal_attempts=1,
        source_attempts=100,
        window_seconds=10,
        max_buckets=4,
    )

    limiter.reserve("first@example.com", "198.51.100.1")
    with pytest.raises(identity_service_module.AuthenticationRateLimitError) as error:
        limiter.reserve("first@example.com", "198.51.100.1")
    assert error.value.retry_after == 10

    for index in range(10):
        limiter.reserve(f"user-{index}@example.com", f"198.51.100.{index + 2}")
    assert limiter.tracked_bucket_count <= 4

    clock.advance(11)
    assert limiter.tracked_bucket_count == 0
    limiter.reserve("first@example.com", "198.51.100.1")


def test_successful_login_resets_the_principal_source_failure_bucket(tmp_path):
    database = tmp_path / "identity.sqlite3"
    limiter = make_login_limiter(database, principal_attempts=2, source_attempts=20)
    repository = SQLiteIdentityRepository(database)
    create_user(repository)
    service = IdentityService(repository, session_hours=12, login_limiter=limiter)

    with pytest.raises(AuthenticationError):
        service.login("admin@example.com", "wrong", source="198.51.100.8")
    service.login("admin@example.com", "correct", source="198.51.100.8")
    for _ in range(2):
        with pytest.raises(AuthenticationError):
            service.login("admin@example.com", "wrong", source="198.51.100.8")
    with pytest.raises(identity_service_module.AuthenticationRateLimitError):
        service.login("admin@example.com", "wrong", source="198.51.100.8")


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


def test_rate_limited_login_is_generic_and_returns_retry_after(tmp_path):
    database = tmp_path / "app.sqlite3"
    limiter = make_login_limiter(
        database,
        clock=FakeClock(),
        principal_attempts=1,
        source_attempts=20,
        window_seconds=60,
    )
    app, repository, _identity = make_app(tmp_path, login_limiter=limiter)
    create_user(repository)
    client = app.test_client()

    assert login(client, "missing@example.com", "wrong").status_code == 401
    missing = login(client, "missing@example.com", "wrong")
    assert login(client, "admin@example.com", "wrong").status_code == 401
    known = login(client, "admin@example.com", "wrong")

    assert missing.status_code == known.status_code == 429
    assert missing.get_json() == known.get_json() == {"error": "too many login attempts"}
    assert missing.headers["Retry-After"] == known.headers["Retry-After"] == "60"


def test_source_limit_uses_remote_addr_and_ignores_untrusted_forwarded_for(tmp_path):
    database = tmp_path / "app.sqlite3"
    limiter = make_login_limiter(
        database,
        principal_attempts=100,
        source_attempts=2,
        window_seconds=60,
    )
    app, _repository, _identity = make_app(tmp_path, login_limiter=limiter)
    client = app.test_client()

    for index in range(2):
        response = client.post(
            "/api/auth/login",
            json={"email": f"missing-{index}@example.com", "password": "wrong"},
            headers={"X-Forwarded-For": f"203.0.113.{index + 1}"},
            environ_base={"REMOTE_ADDR": "198.51.100.8"},
        )
        assert response.status_code == 401

    limited = client.post(
        "/api/auth/login",
        json={"email": "third@example.com", "password": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.200"},
        environ_base={"REMOTE_ADDR": "198.51.100.8"},
    )
    other_source = client.post(
        "/api/auth/login",
        json={"email": "third@example.com", "password": "wrong"},
        environ_base={"REMOTE_ADDR": "198.51.100.9"},
    )

    assert limited.status_code == 429
    assert limited.get_json() == {"error": "too many login attempts"}
    assert other_source.status_code == 401


def test_pair_limit_does_not_lock_another_principal_at_the_same_source(tmp_path):
    database = tmp_path / "app.sqlite3"
    limiter = make_login_limiter(
        database,
        principal_attempts=1,
        source_attempts=20,
    )
    app, repository, _identity = make_app(tmp_path, login_limiter=limiter)
    create_user(repository)
    client = app.test_client()

    assert login(client, "missing@example.com", "wrong").status_code == 401
    assert login(client, "missing@example.com", "wrong").status_code == 429
    assert login(client, "admin@example.com", "correct").status_code == 200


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
