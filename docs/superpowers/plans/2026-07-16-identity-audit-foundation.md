# Identity And Audit Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add server-enforced user/admin identity, ownership-scoped conversations, CSRF protection, and append-only audit records that the Skill control plane can safely depend on.

**Architecture:** Keep Flask as the HTTP boundary and introduce focused `identity` and `audit` packages backed by the existing SQLite database. Authentication uses opaque server-side sessions in an HttpOnly cookie; authorization is enforced by decorators and repository queries, never by hidden UI alone.

**Tech Stack:** Python 3.11, Flask 3.1, SQLite, Werkzeug password hashing, pytest

---

## File Map

- Create `identity/models.py`: immutable authenticated-user value object.
- Create `identity/repository.py`: users, roles, and auth-session persistence.
- Create `identity/service.py`: login, logout, session rotation, and bootstrap admin policy.
- Create `identity/http.py`: Flask authentication and role decorators.
- Create `audit/repository.py`: append-only security event persistence.
- Modify `conversation_repository.py`: attach every session to an owner.
- Modify `app_factory.py`: wire identity, CSRF, ownership checks, and audit APIs.
- Modify `settings.py`: authentication and bootstrap settings.
- Modify `.env.example`: document new settings without secrets.
- Test `tests/identity/test_repository.py`, `tests/identity/test_http.py`, `tests/test_conversation_repository.py`, and `tests/test_api.py`.

### Task 1: Add identity configuration

**Files:**
- Modify: `settings.py`
- Modify: `.env.example`
- Test: `tests/test_settings.py`

- [ ] **Step 1: Write failing settings tests**

```python
def test_auth_settings_are_safe_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    settings = Settings.from_env(load_file=False)
    assert settings.auth_session_hours == 12
    assert settings.bootstrap_admin_email == ""

def test_production_rejects_partial_bootstrap_admin(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("FLASK_SECRET_KEY", "a-production-secret")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_EMAIL", "admin@example.com")
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    with pytest.raises(SettingsError, match="BOOTSTRAP_ADMIN"):
        Settings.from_env(load_file=False).validate()
```

- [ ] **Step 2: Run the tests and confirm failure**

Run: `pytest tests/test_settings.py -q`

Expected: FAIL because the new attributes do not exist.

- [ ] **Step 3: Add the settings fields and validation**

```python
@dataclass(frozen=True, repr=False)
class Settings:
    # existing fields remain unchanged
    auth_session_hours: int
    bootstrap_admin_email: str
    bootstrap_admin_password: str

# in from_env()
auth_session_hours=_positive_int("AUTH_SESSION_HOURS", 12),
bootstrap_admin_email=os.getenv("BOOTSTRAP_ADMIN_EMAIL", "").strip().lower(),
bootstrap_admin_password=os.getenv("BOOTSTRAP_ADMIN_PASSWORD", ""),

# in validate()
if bool(self.bootstrap_admin_email) != bool(self.bootstrap_admin_password):
    raise SettingsError("BOOTSTRAP_ADMIN_EMAIL and BOOTSTRAP_ADMIN_PASSWORD must be set together")
```

Also redact `bootstrap_admin_password` in `Settings.__repr__` and add commented examples to `.env.example`.

- [ ] **Step 4: Run the settings tests**

Run: `pytest tests/test_settings.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add settings.py .env.example tests/test_settings.py
git commit -m "feat: add identity configuration"
```

### Task 2: Persist users, roles, and opaque sessions

**Files:**
- Create: `identity/__init__.py`
- Create: `identity/models.py`
- Create: `identity/repository.py`
- Test: `tests/identity/test_repository.py`

- [ ] **Step 1: Write failing repository tests**

```python
from identity.repository import SQLiteIdentityRepository

def test_user_roles_and_rotating_sessions(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    user = repo.create_user("owner@example.com", "password-hash", roles={"admin"})
    raw_token = "raw-session-token"
    repo.create_session(user.user_id, raw_token, ttl_hours=12)
    loaded = repo.resolve_session(raw_token)
    assert loaded.user_id == user.user_id
    assert loaded.roles == frozenset({"admin"})
    repo.revoke_session(raw_token)
    assert repo.resolve_session(raw_token) is None

def test_session_table_never_stores_raw_token(tmp_path):
    repo = SQLiteIdentityRepository(tmp_path / "app.sqlite3")
    user = repo.create_user("u@example.com", "hash", roles={"user"})
    repo.create_session(user.user_id, "secret-token", ttl_hours=12)
    assert "secret-token" not in (tmp_path / "app.sqlite3").read_bytes().decode("latin1")
```

- [ ] **Step 2: Run the repository tests**

Run: `pytest tests/identity/test_repository.py -q`

Expected: FAIL with `ModuleNotFoundError: identity`.

- [ ] **Step 3: Add the authenticated user model**

```python
# identity/models.py
from dataclasses import dataclass

@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str
    email: str
    roles: frozenset[str]

    def has_role(self, role: str) -> bool:
        return role in self.roles
```

- [ ] **Step 4: Implement SQLite identity persistence**

Create `users`, `roles`, `user_roles`, and `auth_sessions` tables. Hash raw session tokens with `sha256`, store UTC expiry timestamps, and return `AuthenticatedUser` from `resolve_session`. Reject duplicate normalized emails and unknown roles with `IdentityError`.

Core public contract:

```python
class SQLiteIdentityRepository:
    def create_user(self, email: str, password_hash: str, *, roles: set[str]) -> AuthenticatedUser: ...
    def get_user_by_email(self, email: str) -> dict | None: ...
    def create_session(self, user_id: str, raw_token: str, *, ttl_hours: int) -> None: ...
    def resolve_session(self, raw_token: str) -> AuthenticatedUser | None: ...
    def revoke_session(self, raw_token: str) -> None: ...
```

- [ ] **Step 5: Run the repository tests**

Run: `pytest tests/identity/test_repository.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add identity tests/identity/test_repository.py
git commit -m "feat: persist users roles and auth sessions"
```

### Task 3: Add login, logout, authentication, and CSRF

**Files:**
- Create: `identity/service.py`
- Create: `identity/http.py`
- Modify: `app_factory.py`
- Test: `tests/identity/test_http.py`

- [ ] **Step 1: Write failing HTTP tests**

```python
def test_login_sets_http_only_cookie_and_returns_csrf(client, identity_repo):
    identity_repo.create_user("admin@example.com", generate_password_hash("correct"), roles={"admin"})
    response = client.post("/api/auth/login", json={"email": "admin@example.com", "password": "correct"})
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert response.get_json()["csrf_token"]

def test_mutating_route_requires_csrf(authenticated_client):
    response = authenticated_client.post("/api/new_session")
    assert response.status_code == 403
    assert response.get_json()["error"] == "csrf token is invalid"

def test_admin_route_rejects_normal_user(user_client):
    assert user_client.get("/api/admin/audit").status_code == 403
```

- [ ] **Step 2: Run the HTTP tests**

Run: `pytest tests/identity/test_http.py -q`

Expected: FAIL because the routes and decorators do not exist.

- [ ] **Step 3: Implement the identity service**

```python
class IdentityService:
    def login(self, email: str, password: str) -> tuple[AuthenticatedUser, str, str]:
        record = self.repository.get_user_by_email(email)
        if record is None or not check_password_hash(record["password_hash"], password):
            raise AuthenticationError("invalid email or password")
        session_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        self.repository.create_session(record["user_id"], session_token, ttl_hours=self.session_hours)
        return self.repository.resolve_session(session_token), session_token, csrf_token
```

Store only a SHA-256 hash of the CSRF token with the session row and compare using `hmac.compare_digest`.

- [ ] **Step 4: Implement Flask decorators and routes**

`load_authenticated_user` resolves the `agent_session` cookie into `flask.g.current_user`. `require_auth` rejects missing users. `require_role("admin")` rejects users without the role. `require_csrf` protects POST/PATCH/PUT/DELETE using the `X-CSRF-Token` header.

- [ ] **Step 5: Run the HTTP tests**

Run: `pytest tests/identity/test_http.py tests/test_api.py -q`

Expected: PASS after existing test fixtures are updated to authenticate.

- [ ] **Step 6: Commit**

```bash
git add identity app_factory.py tests/identity/test_http.py tests/test_api.py
git commit -m "feat: enforce authenticated csrf protected api"
```

### Task 4: Scope conversations to their owner

**Files:**
- Modify: `conversation_repository.py`
- Modify: `customer_service.py`
- Modify: `app_factory.py`
- Test: `tests/test_conversation_repository.py`
- Test: `tests/test_api.py`

- [ ] **Step 1: Write failing isolation tests**

```python
def test_users_cannot_read_or_delete_each_others_sessions(app_clients):
    alice, bob = app_clients
    session_id = alice.post("/api/new_session", headers=alice.csrf_headers).get_json()["session_id"]
    assert bob.get(f"/api/sessions/{session_id}").status_code == 404
    assert bob.delete(f"/api/sessions/{session_id}", headers=bob.csrf_headers).status_code == 404

def test_repository_lists_only_owner_sessions(repository):
    alice_id = repository.create_session(owner_user_id="alice")
    repository.create_session(owner_user_id="bob")
    assert [row["session_id"] for row in repository.list_sessions("alice")] == [alice_id]
```

- [ ] **Step 2: Run isolation tests**

Run: `pytest tests/test_conversation_repository.py tests/test_api.py -q`

Expected: FAIL because sessions have no owner.

- [ ] **Step 3: Add owner migration and scoped methods**

Add `owner_user_id TEXT NOT NULL` to new session records and expose:

```python
def create_session(self, owner_user_id: str, session_id: str | None = None) -> str: ...
def list_sessions(self, owner_user_id: str) -> list[dict]: ...
def get_session(self, owner_user_id: str, session_id: str) -> dict | None: ...
def delete_session(self, owner_user_id: str, session_id: str) -> bool: ...
```

Use a migration table and a one-time legacy owner constant only for existing local data; production validation must reject the legacy owner.

- [ ] **Step 4: Pass the authenticated user through routes and service calls**

Every session query includes `g.current_user.user_id`. `CustomerService.handle` receives `user_id` and verifies that a supplied session belongs to that user before adding messages.

- [ ] **Step 5: Run tests**

Run: `pytest tests/test_conversation_repository.py tests/test_customer_service.py tests/test_api.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add conversation_repository.py customer_service.py app_factory.py tests
git commit -m "feat: isolate conversations by user"
```

### Task 5: Add append-only audit events

**Files:**
- Create: `audit/__init__.py`
- Create: `audit/repository.py`
- Modify: `app_factory.py`
- Test: `tests/audit/test_repository.py`
- Test: `tests/identity/test_http.py`

- [ ] **Step 1: Write failing audit tests**

```python
def test_audit_is_append_only_and_ordered(tmp_path):
    repo = SQLiteAuditRepository(tmp_path / "app.sqlite3")
    first = repo.append(actor_user_id="u1", action="auth.login", target_type="user", target_id="u1", details={})
    second = repo.append(actor_user_id="u1", action="session.create", target_type="session", target_id="s1", details={})
    assert [row["audit_id"] for row in repo.list(limit=10)] == [second, first]

def test_admin_can_read_audit_but_user_cannot(admin_client, user_client):
    assert admin_client.get("/api/admin/audit").status_code == 200
    assert user_client.get("/api/admin/audit").status_code == 403
```

- [ ] **Step 2: Run audit tests**

Run: `pytest tests/audit/test_repository.py tests/identity/test_http.py -q`

Expected: FAIL because audit persistence is missing.

- [ ] **Step 3: Implement append-only persistence**

Create an `audit_entries` table with `audit_id`, actor, action, target, canonical JSON details, request ID, and UTC timestamp. Expose only `append` and paginated `list`; do not expose update or delete methods.

- [ ] **Step 4: Wire audit events**

Record successful and failed login, logout, session creation/deletion, access denial, and future Skill actions. Redact passwords, cookies, CSRF tokens, API keys, and raw Skill inputs.

- [ ] **Step 5: Run tests**

Run: `pytest tests/audit tests/identity tests/test_api.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add audit app_factory.py tests/audit tests/identity
git commit -m "feat: add append only security audit"
```

### Task 6: Verify the foundation

**Files:**
- Modify: `scripts/verify.ps1`
- Modify: `docs/LOCAL_PRODUCTION.md`
- Test: all tests

- [ ] **Step 1: Add focused verification commands**

Add authentication, ownership, and audit test paths to `scripts/verify.ps1` before the full suite.

- [ ] **Step 2: Document bootstrap and rotation**

Document initial admin creation, immediate password rotation, cookie behavior, CSRF header use, and the production ban on the legacy conversation owner.

- [ ] **Step 3: Run the complete test suite**

Run: `pytest -q`

Expected: all tests pass.

- [ ] **Step 4: Run deployment configuration tests**

Run: `pytest tests/test_deployment_config.py tests/test_operations.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add scripts/verify.ps1 docs/LOCAL_PRODUCTION.md
git commit -m "docs: document identity and audit operations"
```
