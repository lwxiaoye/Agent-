# Production Skill Sandbox Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Import ZIP/Git Skills into an immutable registry, prevent hallucinated routing, and execute approved code in a constrained sandbox service without exposing the application process or its secrets.

**Architecture:** The Flask application owns Skill metadata, approvals, routing, and audit. A separate private `sandbox-controller` owns the container-runtime connection and accepts only signed, bounded execution envelopes referencing immutable package digests. Local development uses hardened `runc` containers; Linux production uses the same OCI contract with gVisor `runsc`, leaving Kata or Firecracker as later runtime substitutions.

**Tech Stack:** Python 3.11, Flask, Pydantic 2, SQLite, Docker Engine API, Docker Compose, gVisor `runsc`, pytest

---

## Runtime Decision

- Build the control plane and protocol in this repository.
- Reuse [gVisor](https://github.com/google/gvisor) as the preferred production OCI runtime because it adds a two-layer sandbox while preserving the container workflow.
- Do not copy an unreviewed third-party Agent sandbox repository.
- Keep [Kata Containers](https://github.com/kata-containers/kata-containers) and [Firecracker](https://github.com/firecracker-microvm/firecracker) as stronger VM-backed alternatives when a dedicated Linux/KVM platform is available.
- Treat plain Docker on a developer workstation as functional isolation, not the final hostile multi-tenant security boundary.

## File Map

- Create `skill_runtime/contracts.py`: strict manifests, routing decisions, execution envelopes, and results.
- Create `skill_runtime/repository.py`: immutable Skill/version/approval/invocation records.
- Create `skill_runtime/importer.py`: safe ZIP and pinned Git import.
- Create `skill_runtime/router.py`: registry-bound candidate and selection validation.
- Create `skill_runtime/client.py`: HMAC-authenticated controller client.
- Create `sandbox_controller/app.py`: private execution API and policy validation.
- Create `sandbox_controller/runner.py`: constrained Docker Engine adapter.
- Create `sandbox_worker/runner.py`: Skill entrypoint and JSON I/O boundary.
- Create `docker/sandbox-controller.Dockerfile` and `docker/sandbox-worker.Dockerfile`.
- Modify `app_factory.py`, `settings.py`, `requirements.txt`, `docker-compose.yml`, and `.env.example`.
- Test under `tests/skill_runtime/` and `tests/sandbox_controller/`.

### Task 1: Define strict Skill contracts

**Files:**
- Create: `skill_runtime/__init__.py`
- Create: `skill_runtime/contracts.py`
- Test: `tests/skill_runtime/test_contracts.py`

- [ ] **Step 1: Write failing contract tests**

```python
def test_manifest_requires_routing_boundaries_and_strict_schemas():
    manifest = SkillManifest.model_validate(valid_manifest())
    assert manifest.routing.threshold == 0.78
    assert manifest.when_to_use
    assert manifest.when_not_to_use

def test_manifest_rejects_unknown_permissions():
    data = valid_manifest()
    data["permissions"] = ["host:root"]
    with pytest.raises(ValidationError):
        SkillManifest.model_validate(data)

def test_route_decision_rejects_unexpected_fields():
    with pytest.raises(ValidationError):
        RouteDecision(
            skill_id="search",
            version="1.0.0",
            confidence=0.99,
            reason="matched latest-information request",
            arguments={},
            command="rm -rf /",
        )
```

- [ ] **Step 2: Run the contract tests**

Run: `pytest tests/skill_runtime/test_contracts.py -q`

Expected: FAIL because the module does not exist.

- [ ] **Step 3: Implement the contracts**

Use Pydantic models with `ConfigDict(extra="forbid")`. Define `SkillManifest`, `RoutingPolicy`, `ResourceLimits`, `RouteDecision`, `ExecutionEnvelope`, and `ExecutionResult`. Permission values are a closed enum: `network:none`, `network:approved_domains`, `filesystem:temp`, and approved application tool IDs.

```python
class RoutingPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    threshold: float = Field(default=0.78, ge=0.0, le=1.0)
    on_ambiguity: Literal["ask_user"] = "ask_user"
    on_no_match: Literal["do_not_invoke"] = "do_not_invoke"

class RouteDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skill_id: str
    version: str
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = Field(min_length=1, max_length=500)
    arguments: dict[str, JsonValue]
```

- [ ] **Step 4: Run tests**

Run: `pytest tests/skill_runtime/test_contracts.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skill_runtime tests/skill_runtime/test_contracts.py
git commit -m "feat: define strict skill runtime contracts"
```

### Task 2: Persist immutable Skill versions and approvals

**Files:**
- Create: `skill_runtime/repository.py`
- Test: `tests/skill_runtime/test_repository.py`

- [ ] **Step 1: Write failing repository tests**

```python
def test_approved_version_is_immutable(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), package_digest="a" * 64, source={"type": "zip"})
    repo.approve("search", "1.0.0", actor_user_id="admin")
    with pytest.raises(SkillStateError, match="immutable"):
        repo.stage_version(manifest(description="changed"), package_digest="b" * 64, source={"type": "zip"})

def test_registry_returns_only_enabled_approved_versions(tmp_path):
    repo = SQLiteSkillRepository(tmp_path / "app.sqlite3")
    repo.stage_version(manifest(), package_digest="a" * 64, source={"type": "zip"})
    assert repo.list_callable() == []
    repo.approve("search", "1.0.0", actor_user_id="admin")
    repo.enable("search", "1.0.0", actor_user_id="admin")
    assert repo.list_callable()[0].skill_id == "search"
```

- [ ] **Step 2: Run tests**

Run: `pytest tests/skill_runtime/test_repository.py -q`

Expected: FAIL because repository persistence is missing.

- [ ] **Step 3: Implement tables and state transitions**

Create `skills`, `skill_versions`, `skill_permissions`, `skill_approvals`, `skill_invocations`, and `skill_execution_events`. Enforce unique `(skill_id, version)`, immutable digest after approval, and state transitions from the design specification.

- [ ] **Step 4: Run tests**

Run: `pytest tests/skill_runtime/test_repository.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skill_runtime/repository.py tests/skill_runtime/test_repository.py
git commit -m "feat: persist versioned skill registry"
```

### Task 3: Safely import ZIP packages

**Files:**
- Create: `skill_runtime/importer.py`
- Test: `tests/skill_runtime/test_zip_importer.py`

- [ ] **Step 1: Write malicious archive tests**

```python
@pytest.mark.parametrize("name", ["../escape.py", "/absolute.py", "C:/windows.py"])
def test_zip_rejects_path_escape(tmp_path, name):
    archive = build_zip(tmp_path, {name: b"bad"})
    with pytest.raises(PackageImportError, match="unsafe path"):
        SkillPackageImporter(tmp_path / "packages").import_zip(archive)

def test_zip_is_stored_by_digest(tmp_path):
    archive = build_valid_skill_zip(tmp_path)
    result = SkillPackageImporter(tmp_path / "packages").import_zip(archive)
    assert result.package_dir.name == result.sha256
    assert result.package_dir.joinpath("SKILL.md").is_file()
```

- [ ] **Step 2: Run ZIP tests**

Run: `pytest tests/skill_runtime/test_zip_importer.py -q`

Expected: FAIL because the importer is missing.

- [ ] **Step 3: Implement bounded extraction**

Reject absolute paths, `..`, links, device files, duplicate normalized names, more than 1,000 files, any file over 10 MiB, or total expansion over 50 MiB. Extract to a fresh temporary directory, require `SKILL.md`, parse/generate `manifest.json`, compute the canonical package SHA-256, then atomically rename to `packages/<digest>`.

- [ ] **Step 4: Run ZIP tests**

Run: `pytest tests/skill_runtime/test_zip_importer.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skill_runtime/importer.py tests/skill_runtime/test_zip_importer.py
git commit -m "feat: safely import zip skills"
```

### Task 4: Import pinned Git sources without shell interpolation

**Files:**
- Modify: `skill_runtime/importer.py`
- Test: `tests/skill_runtime/test_git_importer.py`

- [ ] **Step 1: Write failing Git importer tests**

```python
def test_git_import_requires_https_and_full_commit(importer):
    with pytest.raises(PackageImportError):
        importer.import_git("ssh://example/repo.git", "main")
    with pytest.raises(PackageImportError):
        importer.import_git("https://example/repo.git", "main")

def test_git_uses_argument_array_without_shell(monkeypatch, importer):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)) or completed_ok())
    importer.import_git("https://example/repo.git", "a" * 40)
    assert all(kwargs.get("shell") is not True for _, kwargs in calls)
```

- [ ] **Step 2: Run Git tests**

Run: `pytest tests/skill_runtime/test_git_importer.py -q`

Expected: FAIL because Git import is missing.

- [ ] **Step 3: Implement pinned Git import**

Accept only `https://` URLs and a 40-character lowercase hexadecimal commit SHA. Execute `git init`, `git remote add`, `git fetch --depth 1 origin <sha>`, and `git checkout --detach FETCH_HEAD` using argument arrays, `shell=False`, a minimal environment, a 60-second timeout, and no credential helpers. Reuse the same manifest validation and content-addressed storage as ZIP.

- [ ] **Step 4: Run Git tests**

Run: `pytest tests/skill_runtime/test_git_importer.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skill_runtime/importer.py tests/skill_runtime/test_git_importer.py
git commit -m "feat: import pinned git skills"
```

### Task 5: Enforce registry-bound routing

**Files:**
- Create: `skill_runtime/router.py`
- Test: `tests/skill_runtime/test_router.py`

- [ ] **Step 1: Write hallucination and ambiguity tests**

```python
def test_router_rejects_hallucinated_skill(router):
    result = router.validate(model_decision("invented", confidence=0.99), candidates=[callable_skill("search")])
    assert result.action == "do_not_invoke"

def test_router_asks_when_below_threshold(router):
    result = router.validate(model_decision("search", confidence=0.70), candidates=[callable_skill("search", threshold=0.78)])
    assert result.action == "ask_user"

def test_router_validates_arguments_against_manifest(router):
    result = router.validate(model_decision("search", confidence=0.90, arguments={"unknown": 1}), candidates=[callable_skill("search")])
    assert result.action == "do_not_invoke"
```

- [ ] **Step 2: Run router tests**

Run: `pytest tests/skill_runtime/test_router.py -q`

Expected: FAIL because routing enforcement is missing.

- [ ] **Step 3: Implement deterministic validation**

`SkillRouter.validate` must compare the decision only against the supplied callable candidates, require exact version equality, apply the manifest threshold, validate JSON Schema, and return one of `invoke`, `ask_user`, or `do_not_invoke` with a public reason.

- [ ] **Step 4: Run router tests**

Run: `pytest tests/skill_runtime/test_router.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skill_runtime/router.py tests/skill_runtime/test_router.py
git commit -m "feat: prevent hallucinated skill routing"
```

### Task 6: Define a signed controller protocol

**Files:**
- Create: `skill_runtime/client.py`
- Create: `sandbox_controller/auth.py`
- Test: `tests/sandbox_controller/test_auth.py`

- [ ] **Step 1: Write failing signature tests**

```python
def test_controller_rejects_replay_and_bad_signature(client):
    envelope = execution_envelope(nonce="n1")
    headers = sign(envelope, secret="correct")
    assert client.post("/v1/execute", json=envelope, headers=headers).status_code == 202
    assert client.post("/v1/execute", json=envelope, headers=headers).status_code == 409
    assert client.post("/v1/execute", json=envelope, headers=sign(envelope, secret="wrong")).status_code == 401
```

- [ ] **Step 2: Run signature tests**

Run: `pytest tests/sandbox_controller/test_auth.py -q`

Expected: FAIL because controller authentication is missing.

- [ ] **Step 3: Implement canonical HMAC authentication**

Sign `timestamp + nonce + sha256(canonical_json_body)` with HMAC-SHA256. Reject timestamps outside 60 seconds, reused nonces, bodies over 64 KiB, and non-canonical payloads. Compare signatures with `hmac.compare_digest`.

- [ ] **Step 4: Run signature tests**

Run: `pytest tests/sandbox_controller/test_auth.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add skill_runtime/client.py sandbox_controller tests/sandbox_controller/test_auth.py
git commit -m "feat: authenticate sandbox controller requests"
```

### Task 7: Implement a policy-constrained container runner

**Files:**
- Create: `sandbox_controller/__init__.py`
- Create: `sandbox_controller/policy.py`
- Create: `sandbox_controller/runner.py`
- Test: `tests/sandbox_controller/test_policy.py`
- Test: `tests/sandbox_controller/test_runner.py`

- [ ] **Step 1: Write failing policy tests**

```python
def test_policy_forces_non_root_read_only_and_no_network():
    spec = SandboxPolicy().container_spec(execution_envelope())
    assert spec["user"] == "65532:65532"
    assert spec["read_only"] is True
    assert spec["network_mode"] == "none"
    assert spec["cap_drop"] == ["ALL"]
    assert "no-new-privileges" in spec["security_opt"]

def test_policy_rejects_host_mounts_and_unbounded_limits():
    with pytest.raises(PolicyError):
        SandboxPolicy().validate(execution_envelope(package_digest="../escape"))
```

- [ ] **Step 2: Run policy tests**

Run: `pytest tests/sandbox_controller/test_policy.py tests/sandbox_controller/test_runner.py -q`

Expected: FAIL because policy and runner are missing.

- [ ] **Step 3: Implement the closed policy**

Only accept a 64-character package digest. Map it internally to `/packages/<digest>`; never accept a host path from the app. Force non-root, read-only rootfs, tmpfs `/tmp` with `noexec,nosuid,size=64m`, all capabilities dropped, `no-new-privileges`, PIDs 64, memory 256 MiB, CPU 0.5, timeout 30 seconds, network none, and an allowlisted worker image digest.

- [ ] **Step 4: Implement the runner adapter**

Define a small `ContainerEngine` protocol so tests use a fake engine. Production creates the container with the policy-generated spec, captures at most 1 MiB stdout/stderr, kills on timeout, removes the container in `finally`, and maps engine failures to the standard error enum.

- [ ] **Step 5: Run policy and runner tests**

Run: `pytest tests/sandbox_controller/test_policy.py tests/sandbox_controller/test_runner.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add sandbox_controller tests/sandbox_controller
git commit -m "feat: run skills with closed container policy"
```

### Task 8: Add the private controller API and worker boundary

**Files:**
- Create: `sandbox_controller/app.py`
- Create: `sandbox_worker/__init__.py`
- Create: `sandbox_worker/runner.py`
- Test: `tests/sandbox_controller/test_api.py`
- Test: `tests/sandbox_worker/test_runner.py`

- [ ] **Step 1: Write failing API and worker tests**

```python
def test_worker_returns_only_schema_checked_json(tmp_path):
    result = run_skill(package_dir=fixture_skill(tmp_path), arguments={"query": "x"})
    assert result == {"status": "ok", "data": {"answer": "x"}}

def test_controller_never_returns_raw_traceback(controller_client, fake_engine):
    fake_engine.raise_error(RuntimeError("secret host path"))
    response = controller_client.post_signed("/v1/execute", execution_envelope())
    assert response.status_code == 500
    assert "secret host path" not in response.get_data(as_text=True)
```

- [ ] **Step 2: Run tests**

Run: `pytest tests/sandbox_controller/test_api.py tests/sandbox_worker/test_runner.py -q`

Expected: FAIL because the API and worker are missing.

- [ ] **Step 3: Implement the worker JSON boundary**

Read one JSON request from stdin, import only the manifest-declared Python entrypoint from the read-only package, call `run(arguments)`, validate the result against the manifest output Schema, and emit one JSON result. Never use `eval`, `exec`, shell commands, or dynamic paths outside the package root.

- [ ] **Step 4: Implement the controller endpoints**

Expose private `POST /v1/execute`, `GET /v1/executions/<execution_id>`, and `GET /health`. Require HMAC on execution endpoints, return sanitized error codes, and never publish the controller port to the host.

- [ ] **Step 5: Run tests**

Run: `pytest tests/sandbox_controller/test_api.py tests/sandbox_worker/test_runner.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add sandbox_controller sandbox_worker tests/sandbox_controller tests/sandbox_worker
git commit -m "feat: add sandbox controller and worker boundary"
```

### Task 9: Wire admin import, approval, and invocation APIs

**Files:**
- Modify: `app_factory.py`
- Modify: `settings.py`
- Test: `tests/skill_runtime/test_admin_api.py`
- Test: `tests/skill_runtime/test_invocation_api.py`

- [ ] **Step 1: Write failing API tests**

```python
def test_only_admin_can_import_and_enable(admin_client, user_client, skill_zip):
    assert user_client.post("/api/admin/skills/import/zip", data={"file": skill_zip}).status_code == 403
    imported = admin_client.post("/api/admin/skills/import/zip", data={"file": skill_zip})
    assert imported.status_code == 201

def test_invoke_requires_enabled_exact_version(user_client, skill_repo):
    response = user_client.post("/api/skills/search/invoke", json={"version": "9.9.9", "arguments": {"query": "x"}})
    assert response.status_code == 409
    assert response.get_json()["error"] == "skill version is not callable"
```

- [ ] **Step 2: Run API tests**

Run: `pytest tests/skill_runtime/test_admin_api.py tests/skill_runtime/test_invocation_api.py -q`

Expected: FAIL because routes are missing.

- [ ] **Step 3: Add application dependencies and routes**

Extend `create_app` dependency injection with `identity`, `audit`, `skills`, and `sandbox_client`. Add paginated `GET /api/skills`, admin ZIP/Git import, inspect, approve, enable, disable, rollback, and an internal invocation route used by the Agent harness. All writes require admin/user authorization, CSRF, optimistic resource version, and audit.

- [ ] **Step 4: Run API tests**

Run: `pytest tests/skill_runtime/test_admin_api.py tests/skill_runtime/test_invocation_api.py tests/test_api.py -q`

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add app_factory.py settings.py tests/skill_runtime
git commit -m "feat: expose governed skill control plane"
```

### Task 10: Add hardened container deployment profiles

**Files:**
- Create: `docker/sandbox-controller.Dockerfile`
- Create: `docker/sandbox-worker.Dockerfile`
- Create: `docker-compose.sandbox.yml`
- Modify: `docker-compose.yml`
- Modify: `requirements.txt`
- Test: `tests/test_sandbox_deployment.py`

- [ ] **Step 1: Write failing deployment tests**

```python
def test_app_never_mounts_container_runtime_socket(compose):
    assert all("docker.sock" not in volume for volume in compose["services"]["app"].get("volumes", []))

def test_controller_is_private_and_worker_has_no_long_running_service(compose):
    controller = compose["services"]["sandbox-controller"]
    assert "ports" not in controller
    assert controller["networks"] == ["sandbox-control"]
    assert "sandbox-worker" not in compose["services"]
```

- [ ] **Step 2: Run deployment tests**

Run: `pytest tests/test_sandbox_deployment.py -q`

Expected: FAIL because sandbox deployment files are missing.

- [ ] **Step 3: Add controller and worker images**

Both images run as non-root and pin Python dependencies. The controller image contains only controller code and the Docker SDK. The worker image contains only `sandbox_worker`, Pydantic/jsonschema, and no application `.env`, model client, Chroma client, or database code.

- [ ] **Step 4: Add Compose wiring**

Create private `sandbox-control` and `sandbox-egress` networks. The app reaches the controller only on `sandbox-control`. The controller uses a rootless Docker socket in production; document that a Docker Desktop socket mount is development-only. Configure `SANDBOX_OCI_RUNTIME=runsc` in the production override and `runc` only in the local override. Share `skill_packages` read-only with the controller.

- [ ] **Step 5: Run deployment tests**

Run: `pytest tests/test_sandbox_deployment.py tests/test_deployment_config.py -q`

Expected: PASS after the existing service-count assertion is updated to the new architecture.

- [ ] **Step 6: Commit**

```bash
git add docker docker-compose.yml docker-compose.sandbox.yml requirements.txt tests/test_sandbox_deployment.py tests/test_deployment_config.py
git commit -m "feat: deploy isolated skill sandbox services"
```

### Task 11: Add approved-domain egress without direct internet access

**Files:**
- Create: `sandbox_egress_proxy/__init__.py`
- Create: `sandbox_egress_proxy/app.py`
- Create: `docker/sandbox-egress-proxy.Dockerfile`
- Modify: `sandbox_controller/policy.py`
- Modify: `docker-compose.sandbox.yml`
- Test: `tests/sandbox_egress_proxy/test_proxy.py`
- Test: `tests/sandbox_controller/test_policy.py`

- [ ] **Step 1: Write failing egress tests**

```python
def test_proxy_allows_only_invocation_domain(proxy_client):
    token = proxy_client.issue_token(execution_id="e1", domains=["api.example.com"])
    assert proxy_client.connect("api.example.com:443", token=token).status_code == 200
    assert proxy_client.connect("evil.example:443", token=token).status_code == 403

@pytest.mark.parametrize("host", ["127.0.0.1", "169.254.169.254", "10.0.0.1", "::1"])
def test_proxy_blocks_private_and_metadata_addresses(proxy_client, host):
    token = proxy_client.issue_token(execution_id="e1", domains=[host])
    assert proxy_client.connect(f"{host}:443", token=token).status_code == 403

def test_networked_worker_has_proxy_but_no_direct_route(policy):
    spec = policy.container_spec(network_envelope(domains=["api.example.com"]))
    assert spec["network"] == "sandbox-worker-internal"
    assert spec["environment"]["HTTPS_PROXY"] == "http://sandbox-egress-proxy:8080"
```

- [ ] **Step 2: Run egress tests**

Run: `pytest tests/sandbox_egress_proxy tests/sandbox_controller/test_policy.py -q`

Expected: FAIL because the egress proxy is missing.

- [ ] **Step 3: Implement per-invocation proxy authorization**

Issue short-lived HMAC tokens containing `execution_id`, exact approved hostnames, and expiry. The proxy validates the token on every HTTP request or HTTPS `CONNECT`, allows ports 80/443 only, resolves DNS itself, rejects loopback/private/link-local/multicast/reserved addresses, and limits response bytes and connection duration.

- [ ] **Step 4: Enforce network topology**

Attach workers requesting `network:approved_domains` only to an `internal: true` Docker network shared with the proxy. Attach the proxy to both that internal network and a separate egress network. Workers receive proxy environment variables but no direct external route. Workers declaring `network:none` remain on no network.

- [ ] **Step 5: Run egress tests**

Run: `pytest tests/sandbox_egress_proxy tests/sandbox_controller/test_policy.py -q`

Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add sandbox_egress_proxy docker/sandbox-egress-proxy.Dockerfile docker-compose.sandbox.yml sandbox_controller/policy.py tests/sandbox_egress_proxy tests/sandbox_controller/test_policy.py
git commit -m "feat: constrain skill egress to approved domains"
```

### Task 12: Prove containment and fail-closed behavior

**Files:**
- Create: `tests/security/fixtures/skills/read_host_secret/`
- Create: `tests/security/fixtures/skills/fork_bomb/`
- Create: `tests/security/fixtures/skills/network_probe/`
- Create: `tests/security/test_skill_sandbox.py`
- Modify: `scripts/verify.ps1`

- [ ] **Step 1: Add adversarial fixture Skills**

Each fixture has a valid manifest and attempts one forbidden action: read a non-mounted host file, create excessive processes, or access the network.

- [ ] **Step 2: Write containment assertions**

```python
@pytest.mark.sandbox
def test_worker_cannot_read_host_secret(sandbox):
    result = sandbox.run("read_host_secret")
    assert result.error_code == "permission_denied"
    assert "host-secret" not in result.public_message

@pytest.mark.sandbox
def test_worker_is_killed_at_pid_or_time_limit(sandbox):
    result = sandbox.run("fork_bomb")
    assert result.error_code in {"resource_limit_exceeded", "timeout"}

@pytest.mark.sandbox
def test_worker_has_no_network_by_default(sandbox):
    assert sandbox.run("network_probe").error_code == "permission_denied"
```

- [ ] **Step 3: Run the security suite with local hardened Docker**

Run: `pytest -m sandbox tests/security/test_skill_sandbox.py -q`

Expected: PASS; all prohibited actions fail without leaking host details.

- [ ] **Step 4: Run the same suite with gVisor on Linux**

Run: `SANDBOX_OCI_RUNTIME=runsc pytest -m sandbox tests/security/test_skill_sandbox.py -q`

Expected: PASS; execution metadata reports `runsc` as the runtime.

- [ ] **Step 5: Add security verification to the release script**

Make the sandbox-marked tests mandatory when `APP_ENV=production`; fail verification if the runtime is `runc` in a hostile multi-tenant deployment.

- [ ] **Step 6: Commit**

```bash
git add tests/security scripts/verify.ps1
git commit -m "test: verify skill sandbox containment"
```

### Task 13: Document operations and verify the subproject

**Files:**
- Create: `docs/SKILL_SANDBOX_OPERATIONS.md`
- Modify: `docs/LOCAL_PRODUCTION.md`
- Test: all tests

- [ ] **Step 1: Document the trust boundary**

Explain that the app never owns the runtime socket, the controller is trusted infrastructure, workers are disposable, plain Docker Desktop is development-only, and production uses a patched Linux host with gVisor or a VM-backed runtime.

- [ ] **Step 2: Document install, rotation, and incident procedures**

Include controller HMAC rotation, package quarantine, Skill disable/rollback, image-digest rotation, controller isolation, audit export, and emergency termination of active workers.

- [ ] **Step 3: Run focused verification**

Run: `pytest tests/skill_runtime tests/sandbox_controller tests/sandbox_worker tests/security/test_skill_sandbox.py -q`

Expected: PASS.

- [ ] **Step 4: Run the complete project suite**

Run: `pytest -q`

Expected: all tests pass.

- [ ] **Step 5: Validate Compose configuration**

Run: `docker compose -f docker-compose.yml -f docker-compose.sandbox.yml config --quiet`

Expected: exit code 0.

- [ ] **Step 6: Commit**

```bash
git add docs/SKILL_SANDBOX_OPERATIONS.md docs/LOCAL_PRODUCTION.md
git commit -m "docs: add skill sandbox operations runbook"
```
