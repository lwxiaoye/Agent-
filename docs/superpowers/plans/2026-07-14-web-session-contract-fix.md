# Web Session Contract Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make browser-created conversations use server-issued UUIDs and preserve normal HTTP 404 responses.

**Architecture:** The existing `/api/new_session` endpoint is the single authority for session IDs. The browser awaits that endpoint before enabling sends, while Flask handles Werkzeug HTTP exceptions separately from unexpected application failures.

**Tech Stack:** Python 3.11, Flask 3, vanilla JavaScript, pytest

---

## File Structure

- `tests/test_api.py`: verify a server-created UUID can immediately be used for chat and missing routes stay 404.
- `tests/test_frontend_contract.py`: verify the rendered browser code uses `/api/new_session` and removes timestamp IDs.
- `app_factory.py`: preserve Werkzeug HTTP status codes as JSON.
- `templates/index.html`: asynchronously request and store a UUID for each new conversation.

### Task 1: Session API Contract

**Files:**
- Modify: `tests/test_api.py`

- [ ] **Step 1: Add the failing end-to-end API test**

Give `FakeConversations` a `create_session` method returning a fixed UUID, then post to `/api/new_session`, pass its returned ID to `/api/chat`, and assert both responses are HTTP 200 and use the same ID.

- [ ] **Step 2: Verify RED**

Run: `.venv\Scripts\python.exe -m pytest tests/test_api.py::test_new_session_id_is_accepted_by_chat -q`
Expected: FAIL before the fake implements the route's required `create_session` behavior.

- [ ] **Step 3: Add the minimal fake behavior**

```python
def create_session(self, session_id=None):
    return session_id or "00000000-0000-0000-0000-000000000002"
```

- [ ] **Step 4: Verify GREEN**

Run the same pytest node; expected: PASS.

### Task 2: Preserve HTTP 404

**Files:**
- Modify: `tests/test_api.py`
- Modify: `app_factory.py`

- [ ] **Step 1: Add the failing 404 test**

```python
def test_missing_route_remains_not_found(tmp_path):
    response = _client(tmp_path).get("/favicon.ico")
    assert response.status_code == 404
    assert response.get_json()["error"]
```

- [ ] **Step 2: Verify RED**

Run the test node; expected: FAIL because the catch-all handler returns 500.

- [ ] **Step 3: Add the minimal HTTP exception handler**

Import `HTTPException` and register a handler that returns `jsonify({"error": error.description}), error.code`. Keep the existing generic exception handler unchanged.

- [ ] **Step 4: Verify GREEN**

Run the test node; expected: PASS with HTTP 404.

### Task 3: Browser UUID Flow

**Files:**
- Create: `tests/test_frontend_contract.py`
- Modify: `templates/index.html`

- [ ] **Step 1: Add the failing static contract test**

Read `templates/index.html` and assert it contains `fetch('/api/new_session'` and does not contain `currentSessionId = 'web_' + Date.now()`.

- [ ] **Step 2: Verify RED**

Run: `.venv\Scripts\python.exe -m pytest tests/test_frontend_contract.py -q`
Expected: FAIL because the page still creates `web_` timestamp IDs.

- [ ] **Step 3: Implement asynchronous server-issued sessions**

Change `createNewSession` to `async`. Set `currentSessionId = null`, clear the chat, update the composer, POST `/api/new_session`, parse JSON, reject non-OK or missing IDs, then assign `data.session_id` and refresh the list. On error, keep the ID null and call `addSystemMessage` with a concise creation failure.

- [ ] **Step 4: Verify GREEN**

Run the frontend contract test; expected: PASS.

### Task 4: Verification

**Files:**
- Verify all modified files without changing `docs/LOCAL_PRODUCTION.md`.

- [ ] **Step 1: Run focused tests**

Run: `.venv\Scripts\python.exe -m pytest tests/test_api.py tests/test_frontend_contract.py -q`
Expected: zero failures.

- [ ] **Step 2: Run the complete suite**

Run: `.venv\Scripts\python.exe -m pytest -q`
Expected: zero failures.

- [ ] **Step 3: Exercise the real contract**

Start `web_app.py`, POST `/api/new_session`, use the returned UUID in `/api/chat`, and require HTTP 200. Request `/favicon.ico` and require HTTP 404 without an unhandled-error traceback.

- [ ] **Step 4: Inspect scope**

Run `git diff --check` and `git status --short`; confirm the user's `docs/LOCAL_PRODUCTION.md` change is not part of the implementation diff.
