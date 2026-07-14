# Web Session Contract Fix Design

## Goal

Make the browser's new-conversation flow use the same UUID session contract as the
Flask API and SQLite repository, so the first message no longer receives HTTP 400.
Also preserve normal HTTP status codes for missing routes instead of logging them as
unhandled server failures.

## Root Cause

The browser currently assigns `currentSessionId` to `web_` plus a timestamp. The
`/api/chat` route and conversation repository accept only UUID values. Every first
message from a newly created browser session therefore violates the API contract.

Separately, the catch-all exception handler handles Werkzeug `NotFound` exceptions,
turning ordinary requests such as `/favicon.ico` into HTTP 500 responses and noisy
tracebacks.

## Browser Session Flow

`createNewSession` becomes asynchronous and requests `POST /api/new_session`. It
clears the current ID before the request, refreshes the empty chat state, and keeps
the composer unable to send while no ID exists. On success it assigns the UUID from
the response and refreshes the session list. On failure it leaves the ID unset and
shows a system message with the server-provided error when available.

Existing callers may invoke the async function without awaiting it when no subsequent
operation depends on completion. The initial page setup and deletion flow remain
safe because the send button stays disabled until the UUID arrives.

## API Error Handling

Register a handler for Werkzeug `HTTPException` that returns a JSON error with the
exception's original status code. Existing more-specific handlers for 400, 413, and
415 remain in place. Unexpected non-HTTP exceptions continue to be logged and return
HTTP 500.

## Tests

Add API tests proving that `/api/new_session` returns a UUID accepted by `/api/chat`
and that a missing route remains HTTP 404. Add a browser-contract test proving the
template requests `/api/new_session` and no longer generates `web_` timestamp IDs.
Each regression test must fail against the current implementation before production
code is changed. After implementation, run the complete pytest suite and exercise a
real browser-created session followed by a chat request.

## Scope

This change does not relax UUID validation, alter stored conversation data, change
retrieval or model behavior, modify visual styling, or touch the user's existing
`docs/LOCAL_PRODUCTION.md` work.
