# Local Chroma and Flask Startup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make direct Python and Flask CLI startup work without Docker while retaining HTTP Chroma in Docker.

**Architecture:** Settings explicitly select `persistent` or `http` Chroma. Repository constructors hide client creation, default assembly selects the configured constructor, and Flask's public factory supports either zero arguments or a complete injected dependency set.

**Tech Stack:** Python 3.11, Flask 3, ChromaDB 1.x, pytest, Docker Compose

---

## File Structure

- `settings.py`: parse and validate `CHROMA_MODE`.
- `knowledge/repository.py`: construct persistent or HTTP Chroma repositories and report HTTP connection failures clearly.
- `app_factory.py`: select the configured repository and expose a Flask-compatible no-argument factory.
- `scripts/index_knowledge.py`: index into the same configured repository used by the app.
- `docker-compose.yml`: force the containerized app to use HTTP mode.
- `.env.example`: document the local persistent default.
- `tests/test_settings.py`: configuration regression coverage.
- `tests/knowledge/test_repository.py`: Chroma client-construction and error coverage.
- `tests/test_api.py`: Flask factory regression coverage.
- `tests/test_deployment_config.py`: Docker-mode regression coverage.

### Task 1: Chroma Mode Settings

**Files:**
- Modify: `tests/test_settings.py`
- Modify: `settings.py`
- Modify: `.env.example`

- [ ] **Step 1: Write failing tests**

Add assertions that the default is persistent and invalid values fail validation:

```python
assert settings.chroma_mode == "persistent"

def test_settings_reject_invalid_chroma_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CHROMA_MODE", "automatic")
    with pytest.raises(SettingsError, match="CHROMA_MODE"):
        Settings.from_env(load_file=False).validate()
```

- [ ] **Step 2: Verify RED**

Run: `.venv\Scripts\python.exe -m pytest tests/test_settings.py -q`
Expected: failure because `Settings` has no `chroma_mode`.

- [ ] **Step 3: Implement minimal settings support**

Add `chroma_mode: str`, read `CHROMA_MODE` with default `persistent`, and validate membership in `{"persistent", "http"}`. Add `CHROMA_MODE=persistent` to `.env.example`.

- [ ] **Step 4: Verify GREEN**

Run: `.venv\Scripts\python.exe -m pytest tests/test_settings.py -q`
Expected: all settings tests pass.

### Task 2: Repository Client Constructors

**Files:**
- Modify: `tests/knowledge/test_repository.py`
- Modify: `knowledge/repository.py`

- [ ] **Step 1: Write failing constructor tests**

Monkeypatch `chromadb.PersistentClient` and `chromadb.HttpClient`, then assert:

```python
repo = ChromaKnowledgeRepository.from_persistent(
    path=tmp_path / "chroma", embeddings=FakeEmbeddings(), collection_name="support"
)
assert captured["path"] == str(tmp_path / "chroma")
```

Also make `HttpClient` raise `RuntimeError("offline")` and assert `KnowledgeRepositoryError` includes `http://db.local:8000` and retains the original exception as `__cause__`.

- [ ] **Step 2: Verify RED**

Run: `.venv\Scripts\python.exe -m pytest tests/knowledge/test_repository.py -q`
Expected: failure because `from_persistent` does not exist and HTTP exceptions are unwrapped.

- [ ] **Step 3: Implement minimal constructors**

Implement:

```python
@classmethod
def from_persistent(cls, *, path: Path, embeddings: Any, collection_name: str):
    import chromadb
    client = chromadb.PersistentClient(path=str(path))
    return cls(client, embeddings, collection_name)
```

Wrap HTTP client/repository construction in `try/except Exception` and raise `KnowledgeRepositoryError` with the configured scheme, host, port, and an instruction to start or inspect Chroma.

- [ ] **Step 4: Verify GREEN**

Run: `.venv\Scripts\python.exe -m pytest tests/knowledge/test_repository.py -q`
Expected: all repository tests pass.

### Task 3: Application and Index Assembly

**Files:**
- Modify: `tests/test_api.py`
- Modify: `app_factory.py`
- Modify: `scripts/index_knowledge.py`

- [ ] **Step 1: Write failing factory tests**

Patch `app_factory.build_default_app` and assert `create_app()` delegates to it. Assert a partial call such as `create_app(_settings(tmp_path))` raises `TypeError` with `all dependencies` in the message.

- [ ] **Step 2: Verify RED**

Run: `.venv\Scripts\python.exe -m pytest tests/test_api.py -q`
Expected: failure because `create_app` requires four positional arguments.

- [ ] **Step 3: Implement the no-argument factory**

Change the signature to optional dependencies. If all four are omitted, return `build_default_app()`. If only some are supplied, raise `TypeError`. Preserve the existing route assembly for the complete injected set.

- [ ] **Step 4: Select the configured Chroma constructor**

In both `build_default_app` and `scripts/index_knowledge.py`, call `from_persistent(path=settings.app_data_dir / "chroma", ...)` for persistent mode and retain `from_http(...)` for HTTP mode.

- [ ] **Step 5: Verify GREEN**

Run: `.venv\Scripts\python.exe -m pytest tests/test_api.py -q`
Expected: all API tests pass.

### Task 4: Docker Configuration

**Files:**
- Modify: `tests/test_deployment_config.py`
- Modify: `docker-compose.yml`

- [ ] **Step 1: Write failing Compose test**

Add:

```python
assert compose["services"]["app"]["environment"]["CHROMA_MODE"] == "http"
```

- [ ] **Step 2: Verify RED**

Run: `.venv\Scripts\python.exe -m pytest tests/test_deployment_config.py -q`
Expected: failure with missing `CHROMA_MODE`.

- [ ] **Step 3: Configure container HTTP mode**

Add `CHROMA_MODE: http` to the app service environment in `docker-compose.yml`.

- [ ] **Step 4: Verify GREEN**

Run: `.venv\Scripts\python.exe -m pytest tests/test_deployment_config.py -q`
Expected: all deployment configuration tests pass.

### Task 5: Full Verification

**Files:**
- Verify all modified files; do not modify `docs/LOCAL_PRODUCTION.md`.

- [ ] **Step 1: Run focused tests**

Run: `.venv\Scripts\python.exe -m pytest tests/test_settings.py tests/knowledge/test_repository.py tests/test_api.py tests/test_deployment_config.py -q`
Expected: zero failures.

- [ ] **Step 2: Run the complete suite**

Run: `.venv\Scripts\python.exe -m pytest -q`
Expected: zero failures.

- [ ] **Step 3: Validate Flask discovery**

Run with a temporary `APP_DATA_DIR`: `.venv\Scripts\python.exe -m flask --app app_factory routes`
Expected: exit code 0 and routes including `/health/live` and `/api/chat`.

- [ ] **Step 4: Validate production entry point**

Launch `.venv\Scripts\python.exe web_app.py` with a temporary `APP_DATA_DIR`, poll `http://127.0.0.1:5000/health/live`, require HTTP 200, and terminate the child process.

- [ ] **Step 5: Review scope and secrets**

Run `git diff --check`, inspect `git status --short`, confirm `docs/LOCAL_PRODUCTION.md` remains untouched by this implementation, and ensure no API key is present in tracked diffs.
