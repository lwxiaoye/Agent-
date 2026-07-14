# Local Chroma and Flask Startup Design

## Goal

Make both supported local entry points work without Docker:

- `.venv\Scripts\python.exe web_app.py`
- `.venv\Scripts\python.exe -m flask --app app_factory run`

Container deployments must continue using the separate Chroma HTTP service.

## Configuration

Add `CHROMA_MODE` with two accepted values:

- `persistent`: use Chroma's embedded persistent client and store vectors below
  `APP_DATA_DIR/chroma`. This is the default for direct local execution.
- `http`: connect with `CHROMA_HOST`, `CHROMA_PORT`, and `CHROMA_SSL`. Docker Compose
  explicitly selects this mode.

Invalid modes fail settings validation with a configuration error. The application
does not silently fall back from HTTP to persistent mode because that would conceal
bad production configuration.

## Application Assembly

`build_default_app` chooses the Chroma client from `CHROMA_MODE`, while the existing
repository interface and knowledge indexing behavior remain unchanged.

The Flask-discoverable `create_app` accepts no arguments for normal startup. Tests
and callers may still pass all existing dependencies explicitly, preserving the
current dependency-injection seam. A partial dependency set is rejected rather than
creating a mixed application graph.

## Data Flow

For local startup, settings resolve `APP_DATA_DIR`, the persistent client opens
`APP_DATA_DIR/chroma`, and the application creates or updates the existing knowledge
collection. For Docker, Compose passes `CHROMA_MODE=http` and the application waits
for and connects to the `chroma:8000` service as before.

## Error Handling

Persistent-client initialization errors propagate with their original cause. HTTP
connection failures are wrapped with a concise message containing the configured
endpoint and a prompt to start or inspect Chroma. No API key or other secret is
included in diagnostics.

## Tests and Verification

Regression tests cover settings defaults and validation, persistent and HTTP client
construction, Docker's explicit HTTP setting, Flask's no-argument factory, and
rejection of partial dependency injection. The full pytest suite must pass. Fresh
process probes must demonstrate that both entry points get past application factory
construction; startup verification uses a temporary data directory and avoids
leaving a server running.

## Scope

This change does not alter retrieval, embeddings, chat behavior, the collection
schema, or the user's existing documentation edits.
