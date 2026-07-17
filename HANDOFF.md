# Agent Workbench Recovery and Implementation Handoff

Last updated: 2026-07-17 (Asia/Hong_Kong)

This file is the authoritative recovery document for the current development line. It is intentionally detailed so that a new human or AI agent can clone the repository on a clean computer, reproduce the verified state, understand what is complete, and continue without relying on the previous machine or chat history.

## 1. Recovery first

Repository:

- GitHub: `https://github.com/lwxiaoye/Agent-`
- Development branch: `codex/skill-sandbox`
- Target/default branch: `main`
- Latest completed feature commit before this handoff: `fb13119dec5754dc935f30c2a3d8e69ed3aefa88`

On a clean Windows computer:

```powershell
git clone https://github.com/lwxiaoye/Agent-.git
Set-Location Agent-
git fetch origin codex/skill-sandbox
git switch --track origin/codex/skill-sandbox
git status
```

If the branch is not visible immediately:

```powershell
git fetch --all --prune
git switch -c codex/skill-sandbox origin/codex/skill-sandbox
```

Expected result: a clean working tree on `codex/skill-sandbox`.

Important security action: a GitHub PAT was pasted into the previous chat. It was **not** intentionally written to this repository, `.env`, source code, command files, or documentation. Revoke that PAT in GitHub immediately and create a new one only if necessary. Never commit the replacement token.

## 2. Clean-machine installation

Required software:

- Git for Windows
- Python 3.11 (the project and scripts assume Python 3.11)
- Docker Desktop with Docker Compose v2
- PowerShell 5.1 or newer
- Optional: GitHub CLI (`gh`) for PR/publish workflows
- Production sandbox host later: patched Linux with gVisor `runsc`; plain Docker Desktop is development-only isolation

Create the Python environment:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install.ps1
```

Equivalent manual commands:

```powershell
py -3.11 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
& .\.venv\Scripts\python.exe -m pip check
```

Create local configuration:

```powershell
Copy-Item .env.example .env
```

At minimum, replace these values in `.env`:

- `FLASK_SECRET_KEY`: random secret, at least 16 characters; use a high-entropy value in production.
- `DEEPSEEK_API_KEY`: real key if model calls are required.
- `BOOTSTRAP_ADMIN_EMAIL` and `BOOTSTRAP_ADMIN_PASSWORD`: set both together only for initial admin bootstrap. Remove/rotate bootstrap credentials after use.
- `TAVILY_API_KEY`: required only when trusted web fallback is enabled.

Do not commit `.env`, database files, logs, model caches, Chroma data, GitHub tokens, API keys, cookies, CSRF values, or sandbox HMAC secrets.

## 3. Start and verify

Local Windows development:

```powershell
docker compose up -d chroma
powershell -ExecutionPolicy Bypass -File scripts/start_local.ps1
```

Docker workflow:

```powershell
docker compose build
docker compose up -d
docker compose ps
```

Application URL:

- `http://127.0.0.1:5000`

Run the complete test suite before changing anything:

```powershell
& .\.venv\Scripts\python.exe -m pytest -q
```

Verified handoff baseline:

- `399 passed, 1 skipped`
- The skipped Git-importer symlink test is caused by Windows accounts that do not have permission to create symbolic links. It is not a passing security assertion; rerun it on Linux or Windows Developer Mode before final release.

Additional verification:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/verify.ps1
& .\.venv\Scripts\python.exe scripts/verify_model.py
& .\.venv\Scripts\python.exe scripts/smoke_test.py
git diff --check
```

## 4. Product goal and approved design

The requested product is a production-grade personal Agent workbench/customer-service Agent with:

1. A warm-white, black and red visual language based on the supplied MiMo-style reference, replacing the current green palette.
2. A left-side `Skills` area containing Agent-created Skills and imported external Skills.
3. Marketplace-like Skill cards with descriptions, developer/license/source/version/status, and routing metadata.
4. Strict `when_to_use`, `when_not_to_use`, examples, negative examples, input/output schemas, permissions, confidence threshold, and ambiguity policy so the main Agent cannot hallucinate or call the wrong Skill.
5. A production sandbox boundary for untrusted Skill execution.
6. Per-conversation isolated context quotas, shown as a circular usage ring.
7. Automatic context compression: extract durable user/task facts, save them, and compact older conversation content when the quota is reached.
8. A user memory/profile card that stores preferences and lets the user inspect, correct, or remove Agent summaries.
9. An administrator console for Skill import, inspection, approval, enable/disable, rollback, audit, runtime policy, and incident response.
10. A minimalist main-Agent cover using the supplied atomic logo asset with its warm-white background removed, retaining only black lines/core and the red accent.

Approved primary design document:

- `docs/superpowers/specs/2026-07-16-production-skill-memory-workbench-design.md`

Approved implementation plans already in the repository:

- `docs/superpowers/plans/2026-07-16-identity-audit-foundation.md`
- `docs/superpowers/plans/2026-07-16-production-skill-sandbox.md`

These files are requirements, not historical notes. The next agent must read them completely before implementing the remaining work.

## 5. Completed work

### 5.1 Design and plans

Completed:

- Production Skill/memory/workbench product design.
- Identity/audit implementation plan.
- Production Skill sandbox implementation plan.
- Runtime decision: build this repository's control plane; use gVisor as the preferred production OCI runtime; use plain Docker only for local development; keep Kata Containers or Firecracker as future VM-backed options.

Key commits:

- `940ca3c` — product/workbench design specification
- `ceb4ab2` — identity and Skill sandbox implementation plans

### 5.2 Identity configuration and persistence

Completed and tested:

- Authentication configuration in `settings.py` and `.env.example`.
- Bootstrap admin email/password must be configured as a pair.
- Password is redacted from settings representations.
- SQLite users, roles, user-role mapping, and opaque server-side sessions.
- Closed role set and normalized email handling.
- Raw session tokens are never stored; SHA-256 token hashes are stored.
- Session expiry, revocation, schema versioning, incompatible-schema rejection, concurrency-safe initialization, and deterministic Windows connection cleanup.
- Server-side CSRF hash stored with the auth session; raw CSRF token is not persisted.

Important commits:

- `5c9393a` — identity settings
- `3aa7148` and hardening commits through `ae6534d` — identity repository
- `feb3264` — deterministic identity SQLite connection cleanup

### 5.3 Authentication, CSRF, authorization, and login protection

Completed and tested:

- `POST /api/auth/login`
- `POST /api/auth/logout`
- `GET /api/auth/me`
- Opaque `agent_session` cookie with `HttpOnly`, `SameSite=Lax`, and production-only `Secure`.
- Existing data APIs require authentication; state-changing APIs require CSRF.
- Health/index remain public.
- Generic invalid-login response.
- Dummy password hash verification for missing accounts to reduce timing-based account enumeration.
- SQLite-backed atomic login throttling by principal/source and source.
- Bounded cleanup/capacity, `429` plus `Retry-After`, success reset, untrusted `X-Forwarded-For` ignored.
- Concurrent SQLite initialization retry and deterministic handle release on Windows.
- Existing normal bootstrap user is promoted idempotently to admin without overwriting the password.

Important commits:

- `cb66547`, `607f9fe` — authenticated/CSRF API and server-side session hardening
- `92db214`, `a998308` — enumeration/brute-force protection and SQLite limiter hardening

### 5.4 Per-user conversation isolation

Completed and tested:

- Every conversation has `owner_user_id`.
- Repository create/list/get/delete/message operations are owner-scoped.
- Routes pass `g.current_user.user_id`.
- Cross-user read, delete, and message attempts return `404`, avoiding existence leaks.
- `CustomerService.handle` checks ownership.
- Legacy local conversations migrate idempotently to a legacy owner.
- Production rejects the legacy owner state.
- Concurrent initialization/migration is covered.

Commit:

- `fb13119dec5754dc935f30c2a3d8e69ed3aefa88` — isolate conversations by user

Status note: focused suite `72 passed`; full suite at commit `399 passed, 1 skipped`. This task has not yet received a fresh independent spec and quality review after the urgent handoff request, so the next agent should review it before calling the identity foundation fully finished.

### 5.5 Strict Skill contracts

Completed, independently reviewed, and tested:

- Strict Pydantic models with forbidden extra fields.
- `SkillManifest`, routing policy, resource limits, route decision, execution envelope, and execution result.
- Closed permission values.
- Required detailed routing metadata: when to use, when not to use, examples, negative examples, schemas, confidence threshold, ambiguity/no-match policies.
- Immutable canonical JSON with defensive copies.
- Generated Pydantic/OpenAPI schemas expose public fields and work with JSON Schema Draft 2020-12.
- NaN/Infinity and duplicate values rejected.
- Success/error result invariants enforced.

Main commits:

- `fbe7eae` through `5f33463`

### 5.6 Immutable Skill registry and approvals

Completed and heavily adversarially tested:

- SQLite Skill/version/permission/approval/invocation/event registry.
- Closed lifecycle: `STAGED`, `PENDING_APPROVAL`, `APPROVED`, `ENABLED`, `DISABLED`, `REJECTED`.
- Exactly one enabled version per Skill.
- Only enabled, valid, approved versions are callable.
- Canonical manifest/package/source/permissions are immutable at the database layer.
- Approval snapshots, invocations, and execution events are append-only.
- Direct SQL tampering, `INSERT OR REPLACE`, schema spoofing, trigger spoofing, lifecycle bypasses, permission subset approvals, identity mismatches, collation bypasses, and lowercase literal/index bypasses are rejected.
- Schema validators preserve quoted SQL literal case and require binary-exact approval snapshots.
- Rollback and concurrent enable/stage behavior covered.

Main commits:

- `4007574`, `6a555dd`, `2fbdfa9`, `3acd4e0`, `007e8b6`

### 5.7 Safe ZIP Skill import

Completed and tested:

- Content-addressed storage under `packages/<digest>`.
- Atomic and concurrent-idempotent import.
- Requires a usable root `SKILL.md`.
- Strict manifest parsing/generation; duplicate JSON/YAML keys and routing conflicts fail closed.
- Rejects POSIX, Windows drive, UNC, traversal, alternate stream, trailing dot/space, and case/Unicode collision paths.
- Rejects Windows devices, reparse points, unsafe DOS attributes, links, special files, and superscript device aliases such as `COM¹`, `COM²`, and `LPT³`.
- Rejects excess entry count, file size, total expansion, unsupported compression, and suspicious compression ratios.
- Failure cleanup does not silently ignore leaked staging directories.
- Deterministic package/content digests.

Main commits:

- `fbb6939`, `93ba8d9`, `5a96780`

### 5.8 Registry-bound Skill routing

Completed, spec-approved, and tested:

- Exact Skill ID and version must be among supplied callable candidates.
- Hallucinated/missing/duplicate/ambiguous candidates fail closed.
- Manifest confidence threshold is authoritative; equality invokes, lower confidence asks the user according to policy.
- Input validation uses the declared JSON Schema draft and standard formats.
- Remote `$ref` cannot trigger network retrieval.
- Invalid schemas/inputs, NaN, oversized values, and malicious decisions return `do_not_invoke`.
- Public reasons are constant, sanitized, and bounded.
- Result and returned arguments are immutable/defensively copied.

Commit:

- `688b0c7` — prevent hallucinated Skill routing

### 5.9 Pinned Git Skill import — implemented but NOT approved

Implemented in:

- `8dc7b54` — import pinned Git Skills

Current tests at implementation time:

- Git + ZIP: `77 passed, 1 skipped`
- Full suite then: `397 passed, 1 skipped`

Implemented behaviors include HTTPS-only source validation, exact lowercase 40-character commit SHA, argument-array subprocess calls, noninteractive credential-disabled Git, pinned checkout verification, VCS metadata removal, bounded output, shared strict package validation, and content-addressed storage.

However, independent spec review found two unresolved P1 issues. Treat this feature as **not production-ready**:

1. DNS rebinding/private-address bypass: source validation rejects literal private IPs and localhost but does not resolve the hostname and validate all resolved addresses. A hostname such as `127.0.0.1.nip.io` can resolve to loopback/private space.
2. Timeout process-tree leak: timeout handling kills only the direct process even though Git is started in a new session. Helper processes such as `git-remote-https` may continue, hold pipes, exceed the 60-second bound, and prevent temporary directory cleanup.

Required fix:

- Resolve the hostname using a bounded resolver before Git execution; reject loopback, private, link-local, multicast, unspecified, reserved, and metadata addresses for every A/AAAA result. Re-resolve/verify at the connection boundary where possible because a preflight-only DNS check is still vulnerable to rebinding.
- On POSIX, terminate/kill the entire process group. On Windows, use a Job Object or a tested equivalent (`taskkill /T` only if implemented without shell interpolation and with sanitized bounded behavior). Ensure stdout/stderr reader threads terminate and cleanup completes inside the deadline.
- Add adversarial tests for DNS aliases, mixed public/private answers, IPv4-mapped IPv6, hanging child processes, output pipe retention, and cleanup after timeout.
- Rerun Git/ZIP and full suites, then obtain a new spec and code-quality review.

## 6. Work not yet implemented

The following items are still required. Do not mark the overall product complete until all are implemented, independently reviewed, and verified.

### 6.1 Identity/audit plan remainder

From `docs/superpowers/plans/2026-07-16-identity-audit-foundation.md`:

- Task 5: append-only security audit repository and admin audit API.
- Record successful/failed login, logout, session create/delete, access denial, and all future Skill actions.
- Redact passwords, cookies, CSRF tokens, API keys, raw Skill inputs, and sensitive paths.
- Task 6: update `scripts/verify.ps1` and production operations documentation for identity/bootstrap/rotation/legacy-owner rules.
- Independent spec and code-quality review of conversation ownership commit `fb13119`.

### 6.2 Sandbox plan remainder

From `docs/superpowers/plans/2026-07-16-production-skill-sandbox.md`:

- Finish and re-review Task 4 Git import P1 fixes listed above.
- Task 6: signed app-to-controller protocol with canonical HMAC, nonce replay protection, 60-second timestamp window, and 64 KiB body limit.
- Task 7: closed sandbox policy and container runner abstraction.
- Task 8: private controller API and worker JSON/schema boundary.
- Task 9: governed admin Skill import/inspect/approve/enable/disable/rollback and invocation APIs.
- Task 10: hardened controller/worker Dockerfiles and Compose profiles; app must never mount the runtime socket.
- Task 11: approved-domain egress proxy, DNS/IP blocking, short-lived per-invocation authorization, internal-only worker network.
- Task 12: real containment tests for host secret access, fork bombs, and network probes; run under Docker and gVisor.
- Task 13: sandbox operations/incident/rotation documentation and release verification.

Production sandbox invariants:

- Flask app never receives the Docker/containerd socket.
- Only the trusted private sandbox controller owns the runtime connection.
- Worker runs non-root, read-only root filesystem, all capabilities dropped, `no-new-privileges`, bounded PIDs/CPU/memory/time/output, no host paths, immutable worker image digest.
- Default network is none.
- Approved-domain network uses an internal-only worker network and a dedicated egress proxy; workers never receive a direct external route.
- Plain Docker on Windows is development isolation, not a hostile multi-tenant production boundary.
- Production uses gVisor `runsc` or a reviewed VM-backed runtime.

### 6.3 Context quota and compression

Not yet planned at task-file granularity and not implemented.

Required behavior:

- Per-conversation context isolation.
- A configurable token/character budget per conversation.
- Circular usage indicator in the UI.
- Warning thresholds before compaction.
- When near the limit: extract durable user facts, explicit preferences, stable task decisions, and open commitments; store them in typed records with provenance and timestamps; compact older conversational content into a bounded summary.
- Never silently turn uncertain inferences into user facts.
- Preserve recent turns, safety constraints, user corrections, and unresolved actions.
- User can inspect and delete stored memory.
- Compaction must be idempotent, concurrency-safe, and scoped by user + conversation.
- Add tests for isolation, threshold behavior, repeated compaction, conflicting preferences, corrections, deletion, and recovery after restart.

Before implementation, create a new spec/plan under `docs/superpowers/` that defines schemas, retention, provenance, deletion, and prompt assembly.

### 6.4 User profile/memory card

Not yet implemented.

Required behavior:

- Per-user structured profile containing explicit preferences, communication style, product/account context, accessibility needs, and confirmed durable facts.
- Each record has provenance, confidence/type, created/updated timestamps, and user-visible wording.
- Separate explicit user statements from Agent inferences.
- UI button opens the profile card and shows what the Agent believes it knows.
- User can correct, pin, or delete every record.
- No cross-user leakage; export/delete support; audit all administrative access.
- Do not store passwords, authentication tokens, payment data, or raw sensitive Skill inputs.

### 6.5 Administrator console

Not yet implemented.

Required sections:

- Skill catalog/cards and detailed manifest/routing information.
- ZIP/Git import and quarantine.
- Version diff, source/digest, permissions, resource limits, and routing examples.
- Submit/approve/reject/enable/disable/rollback controls.
- Active executions, termination, controller/runtime health.
- Audit log and export.
- User/memory policy management with strict role checks.
- Context budget defaults and retention controls.

All mutations require authentication, admin role, CSRF, optimistic resource version, and append-only audit.

### 6.6 Warm-white product UI and logo

Not yet implemented. The current `templates/index.html` still contains the old UI and some source text appears mojibake when read in the current PowerShell encoding.

Approved visual direction:

- Warm white background similar to the supplied MiMo reference; no current green theme.
- Black typography/line work with restrained red accent.
- Integrated left sidebar layout (selected direction A).
- Main-Agent cover is minimalist, with generous whitespace and the atomic logo.
- Skills shown as information-rich cards, not just names.
- Context quota ring and profile/memory button visible without overwhelming the chat.
- Admin functions clearly separated by role while sharing the same visual system.

Original reference images were local temporary files and will be lost after reinstall unless separately backed up. Their previous paths were:

- `C:/Users/31898/AppData/Local/Temp/codex-clipboard-aa73f26c-7196-45fb-929c-7ebf63b053c8.png` — atomic black/red logo on warm-white background
- `C:/Users/31898/AppData/Local/Temp/codex-clipboard-0eff6b14-3fad-4994-88b5-01831e6771dc.png` — current/old customer-service layout reference
- `C:/Users/31898/AppData/Local/Temp/codex-clipboard-0538a02a-48c9-4786-a4d8-eacafb91a0b9.png` — MiMo warm-white visual reference
- `C:/Users/31898/AppData/Local/Temp/codex-clipboard-58c4b3f9-c873-464b-8a97-4377cd9b0e07.png` — minimalist Agent cover reference
- `C:/Users/31898/AppData/Local/Temp/codex-clipboard-2793018a-63a3-4b4d-b2e3-4ea8281bec8f.png` — marketplace Skill-card reference

Action before reinstall if possible: copy these five images into a safe external location. They are not currently committed because they came from a temp clipboard directory and the logo requires a deliberate transparent-background derivative, not an accidental screenshot commit.

When resuming UI work:

1. Restore/reattach the references.
2. Inspect existing HTML/CSS/components and preserve functional flows.
3. Create or prepare the real transparent-background logo asset; do not fake it with CSS, ASCII, or an approximate SVG.
4. Implement the selected integrated sidebar design.
5. Make all primary controls functional with realistic data.
6. Capture the same viewport/state for the reference and implementation, compare them side by side, fix visible differences, and repeat.
7. Test keyboard focus, contrast, reduced motion, responsive layout, empty/loading/error/disabled states, and Chinese text rendering.

## 7. Recommended continuation order

Use this order to minimize rework and avoid exposing unsafe APIs:

1. Clone and run the `399 passed, 1 skipped` baseline.
2. Fix and re-review the two Git importer P1 issues.
3. Independently spec-review and code-quality-review conversation ownership.
4. Implement append-only audit and wire identity/conversation events.
5. Implement signed sandbox controller authentication.
6. Implement policy and container runner with fake-engine unit tests.
7. Implement controller API and worker boundary.
8. Add hardened Compose profiles and real containment tests.
9. Add approved-domain egress proxy.
10. Implement governed admin Skill APIs using identity + audit + registry + sandbox client.
11. Create and execute a detailed context/memory plan.
12. Implement admin console, Skills UI, context ring, profile card, and warm-white chat/cover UI.
13. Run complete unit/integration/security/deployment/visual acceptance.
14. Sync with remote `main`, resolve conflicts without discarding remote work, open/update PR, and merge only after CI passes.

## 8. Development and review discipline for the next AI

The previous work followed a strict loop. Continue it:

1. Read the relevant spec and plan completely.
2. Inspect existing similar code before creating new abstractions.
3. Use an isolated branch/worktree.
4. Write a failing test first and record the RED cause.
5. Implement the smallest secure change.
6. Run focused tests, then the full suite.
7. Commit only the owned files.
8. Have a fresh reviewer check specification compliance.
9. Fix every concrete deviation and re-review.
10. Have a different fresh reviewer check code quality/security.
11. Fix and re-review until both reviewers approve.
12. Before claiming completion, run full tests, deployment validation, security tests, and `git diff --check` from a clean worktree.

Do not accept "tests pass" as sufficient when a reviewer demonstrates a realistic bypass. Many completed hardening commits exist because adversarial review found valid issues after ordinary tests were green.

Never weaken a production check merely to preserve an old test fixture. Update the fixture to model authenticated, owner-scoped behavior.

## 9. Database and migration cautions

- Identity, limiter, conversation, and Skill tables share SQLite paths in some configurations. Initialization must tolerate unrelated tables but reject incompatible owned tables.
- Always enable and verify foreign keys on every connection.
- `sqlite3.Connection` as a context manager does not close the handle; use deterministic closing context managers, especially on Windows.
- Schema validation must check columns, nullability, PK shape, FKs, constraints, indexes, triggers, collations, and exact security-relevant literals.
- Do not uppercase quoted SQL string literals while canonicalizing schema SQL.
- Append-only and immutable invariants must be enforced by SQLite triggers/constraints, not only Python service methods.
- Concurrent initialization and migrations require bounded busy/locked retries and immediate file-handle cleanup tests.
- Production must reject legacy conversation ownership before serving traffic.

## 10. Git and remote integration state

Local remotes before handoff:

```text
agent-intelligent-customer-service  https://github.com/lwxiaoye/Agent-.git
origin                              https://github.com/handsomestWei/customer-service-ai-agent.git
```

The backup/publish target is `lwxiaoye/Agent-`.

The development branch and remote `main` diverged after common history. Do **not** force-push over `main`. Preserve the remote's existing controlled-Skill/customer-service work. Push `codex/skill-sandbox` as an independent branch and open a draft PR. Before merging, fetch current `main`, merge/rebase carefully, resolve overlapping Skill contracts/registry/customer-service behavior deliberately, and rerun the entire suite.

The repository-local Git SSL backend was set to Windows `schannel` because OpenSSL CA discovery failed on the previous machine. This setting lives in Git config, not source; a clean clone may not need it. If HTTPS fetch reports a local issuer error on Windows:

```powershell
git config http.sslBackend schannel
git fetch --all --prune
```

Do not disable SSL verification.

## 11. Useful focused test commands

```powershell
# Everything
& .\.venv\Scripts\python.exe -m pytest -q

# Identity/auth/conversation
& .\.venv\Scripts\python.exe -m pytest tests/identity tests/test_api.py tests/test_conversation_repository.py tests/test_customer_service.py -q

# Skill contracts/registry/router/importers
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime -q

# ZIP import only
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_zip_importer.py -q

# Git import only
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_git_importer.py -q

# Router only
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_router.py -q

# Registry only
& .\.venv\Scripts\python.exe -m pytest tests/skill_runtime/test_skill_repository.py -q
```

## 12. Copy/paste prompt for the next AI

Use the following as the first instruction after cloning:

```text
Work in the repository's codex/skill-sandbox branch. Read HANDOFF.md completely, then read:
- docs/superpowers/specs/2026-07-16-production-skill-memory-workbench-design.md
- docs/superpowers/plans/2026-07-16-identity-audit-foundation.md
- docs/superpowers/plans/2026-07-16-production-skill-sandbox.md

Run the complete baseline tests first. Do not claim the project is complete merely because the baseline is green. Begin with the two unresolved P1 Git importer issues documented in HANDOFF.md, using TDD. Then independently review conversation ownership, implement append-only audit, and continue the sandbox plan task by task. For every task use implementer -> spec reviewer -> code-quality reviewer, fixing and re-reviewing until approved. Preserve unrelated remote main work, never force-push main, never store secrets, and keep the user updated with exact test evidence. The final product must still include context quota/compression, per-user inspectable memory, admin console, warm-white UI, Skill cards, and the real black/red atomic logo asset.
```

## 13. Definition of final completion

The project is complete only when all of the following are true:

- All identity, ownership, audit, Skill contract/registry/import/router, controller, worker, egress, context, memory, admin, and UI requirements are implemented.
- Git importer DNS/process-tree P1 issues are fixed and reviewed.
- Every task has independent spec and code-quality approval.
- Full unit/integration suite passes with no unexplained skips.
- Real sandbox containment tests pass locally and with gVisor on Linux.
- Docker Compose configurations validate and the app never mounts a runtime socket.
- Production rejects insecure runtime/profile combinations.
- Visual reference comparison and accessibility/responsive checks pass.
- Operations, incident response, secret rotation, rollback, data export/delete, and recovery docs are current.
- Remote `main` changes are integrated without loss, CI passes, and the PR is merged intentionally.

Until then, this branch is a secure, tested foundation and recovery checkpoint, not the finished product.
