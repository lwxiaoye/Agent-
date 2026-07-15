"""HTTPS-only, origin-pinned vendor support adapter."""

from __future__ import annotations

import ipaddress
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from threading import RLock
from typing import Any
from urllib.parse import urlsplit

import requests
from pydantic import ValidationError

from connectors.base import (
    ConnectorError,
    ConnectorTimeout,
    DeviceSnapshot,
    HandoffReceipt,
    IdempotencyConflict,
    InvalidConnectorResponse,
    KnowledgeHit,
    NotFound,
    PermissionDenied,
    RepairDraft,
    RepairTicket,
    SupportScope,
    UncertainWrite,
    WarrantySnapshot,
)


class _DefiniteWriteRejected(ConnectorError):
    """Internal marker for a response proving the write was rejected."""


@dataclass(slots=True)
class _WriteState:
    lock: RLock = field(default_factory=RLock)
    digest: str | None = None
    status: str | None = None
    draft: RepairDraft | None = None
    ticket: RepairTicket | None = None


_MAX_JSON_DEPTH = 20
_MAX_JSON_NODES = 2_000
_MAX_JSON_STRING = 10_000
_MAX_JSON_INTEGER_DIGITS = 64
_MAX_TIMEOUT_SECONDS = 300.0


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-finite number")


def _bounded_json_int(value: str) -> int:
    digits = value.lstrip("-")
    if len(digits) > _MAX_JSON_INTEGER_DIGITS:
        raise ValueError("integer too large")
    return int(value)


def _bounded_json_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite number")
    return result


def _validate_json_shape(value: Any) -> None:
    nodes = 0
    stack = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        nodes += 1
        if nodes > _MAX_JSON_NODES or depth > _MAX_JSON_DEPTH:
            raise ValueError("JSON shape limit exceeded")
        if isinstance(current, str):
            if len(current) > _MAX_JSON_STRING:
                raise ValueError("JSON string too long")
        elif isinstance(current, dict):
            for key, item in current.items():
                if len(key) > _MAX_JSON_STRING:
                    raise ValueError("JSON key too long")
                stack.append((item, depth + 1))
        elif isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)


def _validate_transport_input(value: Any) -> None:
    """Reject values that cannot be safely encoded before requests sees them."""

    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            try:
                current.encode("utf-8", errors="strict")
            except UnicodeError:
                raise InvalidConnectorResponse("invalid connector input") from None
        elif type(current) in (int, float) or current is None:
            if isinstance(current, float) and not math.isfinite(current):
                raise InvalidConnectorResponse("invalid connector input") from None
        elif isinstance(current, dict):
            stack.extend(current.keys())
            stack.extend(current.values())
        elif isinstance(current, (list, tuple)):
            stack.extend(current)
        else:
            raise InvalidConnectorResponse("invalid connector input") from None


def _require_text_inputs(*values: Any) -> None:
    if any(type(value) is not str or not value for value in values):
        raise InvalidConnectorResponse("invalid connector input") from None
    for value in values:
        _validate_transport_input(value)


def _normalize_timeout(value: Any) -> float:
    if isinstance(value, bool) or type(value) not in (int, float):
        raise ValueError("invalid vendor transport limits") from None
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError):
        raise ValueError("invalid vendor transport limits") from None
    if (
        not math.isfinite(normalized)
        or normalized <= 0
        or normalized > _MAX_TIMEOUT_SECONDS
    ):
        raise ValueError("invalid vendor transport limits") from None
    return normalized


class VendorSupportConnector:
    _PATHS = {
        "validate_device": "/v1/devices/validate",
        "get_warranty_status": "/v1/warranties",
        "draft_repair_ticket": "/v1/repair-drafts",
        "create_repair_ticket": "/v1/repair-tickets",
        "get_repair_ticket": "/v1/repair-tickets",
        "get_repair_ticket_by_idempotency_key": "/v1/repair-tickets/idempotency-lookup",
        "search_knowledge": "/v1/knowledge",
        "request_human_handoff": "/v1/handoffs",
    }
    _HOST_PATTERN = re.compile(
        r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
    )

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        allowed_host: str | None = None,
        allowed_port: int = 443,
        session: requests.Session | None = None,
        connect_timeout: float = 2.0,
        read_timeout: float = 5.0,
        max_response_bytes: int = 1_000_000,
    ) -> None:
        if allowed_host is None:
            raise ValueError("an independent allowed host pin is required")
        if not self._valid_pinned_host(allowed_host):
            raise ValueError("invalid allowed host pin")
        try:
            parsed = urlsplit(base_url)
            hostname = parsed.hostname
            parsed_port = parsed.port
        except (TypeError, ValueError):
            raise ValueError("invalid vendor base URL") from None
        valid = (
            parsed.scheme == "https"
            and hostname == allowed_host
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and parsed.path in ("", "/")
            and isinstance(allowed_port, int)
            and not isinstance(allowed_port, bool)
            and 1 <= allowed_port <= 65535
            and (parsed_port or 443) == allowed_port
        )
        if not valid:
            raise ValueError("invalid vendor base URL")
        if not isinstance(token, str) or not token or any(c in token for c in "\r\n"):
            raise ValueError("invalid vendor credential")
        try:
            token.encode("utf-8", errors="strict")
        except UnicodeError:
            raise ValueError("invalid vendor credential") from None
        normalized_connect_timeout = _normalize_timeout(connect_timeout)
        normalized_read_timeout = _normalize_timeout(read_timeout)
        if (
            not isinstance(max_response_bytes, int)
            or isinstance(max_response_bytes, bool)
            or max_response_bytes <= 0
        ):
            raise ValueError("invalid vendor transport limits")
        self._base_url = f"https://{allowed_host}" + (
            f":{allowed_port}" if allowed_port != 443 else ""
        )
        self._token = token
        self._session = session if session is not None else requests.Session()
        self._timeout = (normalized_connect_timeout, normalized_read_timeout)
        self._max_response_bytes = max_response_bytes
        self._lock = RLock()
        self._device_owners: dict[str, tuple[str, str]] = {}
        self._ticket_owners: dict[str, tuple[str, str]] = {}
        self._drafts_by_ref: dict[str, RepairDraft] = {}
        self._draft_owners: dict[str, tuple[str, str]] = {}
        # MVP retention is deliberately process-lifetime: evicting terminal keys
        # would break the idempotency guarantee. Production can bound this with a
        # durable store and retention policy keyed to the vendor's own TTL.
        self._write_entries: dict[tuple[str, str, str], _WriteState] = {}

    def _write_state(self, scoped_key: tuple[str, str, str]) -> _WriteState:
        # Never wait on a per-key lock while holding this global map lock.
        with self._lock:
            state = self._write_entries.get(scoped_key)
            if state is None:
                state = _WriteState()
                self._write_entries[scoped_key] = state
            return state

    @classmethod
    def _valid_pinned_host(cls, host: str) -> bool:
        if (
            not isinstance(host, str)
            or host != host.lower()
            or not host.isascii()
            or host.endswith(".")
            or host == "localhost"
            or host.endswith(".local")
            or host.isdigit()
            or all(
                re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", label)
                for label in host.split(".")
            )
            or not cls._HOST_PATTERN.fullmatch(host)
            or any(label.startswith("xn--") for label in host.split("."))
        ):
            return False
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return True
        return False

    @staticmethod
    def _scope_key(scope: SupportScope) -> tuple[str, str]:
        if not isinstance(scope, SupportScope):
            raise ValueError("invalid support scope")
        return scope.tenant_id, scope.customer_ref

    def _assert_owner(
        self, owners: dict[str, tuple[str, str]], reference: str, scope: SupportScope
    ) -> None:
        owner = owners.get(reference)
        if owner is not None and owner != self._scope_key(scope):
            raise NotFound("resource not found")

    @staticmethod
    def _expected_url(method: str, url: str, params: dict[str, Any] | None) -> str:
        try:
            return requests.Request(method=method, url=url, params=params).prepare().url
        except Exception:
            raise InvalidConnectorResponse("vendor request URL invalid") from None

    def _request(
        self,
        method: str,
        operation: str,
        *,
        scope: SupportScope,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        write: bool = False,
    ) -> Any:
        _validate_transport_input(params)
        _validate_transport_input(payload)
        _validate_transport_input(idempotency_key)
        scope_key = self._scope_key(scope)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
            "X-Tenant-Id": scope_key[0],
            "X-Customer-Ref": scope_key[1],
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        url = self._base_url + self._PATHS[operation]
        expected_url = self._expected_url(method, url, params)
        response = None
        try:
            response = self._session.request(
                method=method,
                url=url,
                params=params,
                json=payload,
                headers=headers,
                timeout=self._timeout,
                allow_redirects=False,
                verify=True,
                stream=True,
            )
            if 300 <= response.status_code < 400:
                raise InvalidConnectorResponse("vendor redirect rejected") from None
            if response.url != expected_url:
                raise InvalidConnectorResponse("vendor response URL mismatch") from None
            if response.status_code in (401, 403):
                raise PermissionDenied("connector permission denied") from None
            if response.status_code == 404:
                raise NotFound("resource not found") from None
            if response.status_code == 409 and write:
                raise IdempotencyConflict("idempotency key payload conflict") from None
            if response.status_code >= 500:
                if write:
                    raise UncertainWrite("write outcome is uncertain") from None
                raise InvalidConnectorResponse("vendor service error") from None
            if response.status_code >= 400:
                if write:
                    raise _DefiniteWriteRejected("vendor write rejected") from None
                raise InvalidConnectorResponse("vendor request rejected") from None
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise InvalidConnectorResponse("vendor response is not JSON") from None
            declared = response.headers.get("Content-Length")
            if declared is not None:
                if not declared.isascii() or not declared.isdigit():
                    raise InvalidConnectorResponse("invalid response length") from None
                if int(declared) > self._max_response_bytes:
                    raise InvalidConnectorResponse("vendor response too large") from None
            chunks: list[bytes] = []
            received = 0
            for chunk in response.iter_content(chunk_size=min(65_536, self._max_response_bytes + 1)):
                if not isinstance(chunk, bytes):
                    raise InvalidConnectorResponse("invalid response chunk") from None
                received += len(chunk)
                if received > self._max_response_bytes:
                    raise InvalidConnectorResponse("vendor response too large") from None
                chunks.append(chunk)
            try:
                value = json.loads(
                    b"".join(chunks).decode("utf-8"),
                    object_pairs_hook=_strict_json_object,
                    parse_constant=_reject_json_constant,
                    parse_int=_bounded_json_int,
                    parse_float=_bounded_json_float,
                )
                _validate_json_shape(value)
                return value
            except (UnicodeError, json.JSONDecodeError, ValueError, RecursionError):
                raise InvalidConnectorResponse("vendor returned invalid JSON") from None
        except requests.Timeout:
            if write:
                raise UncertainWrite("write outcome is uncertain") from None
            raise ConnectorTimeout("connector timed out") from None
        except requests.RequestException:
            if write:
                raise UncertainWrite("write outcome is uncertain") from None
            raise InvalidConnectorResponse("vendor transport failure") from None
        except ConnectorError:
            raise
        except Exception:
            raise InvalidConnectorResponse("vendor response processing failed") from None
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass

    @staticmethod
    def _model(model_type, payload):
        try:
            return model_type.model_validate_json(
                json.dumps(payload, separators=(",", ":"), allow_nan=False)
            )
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise InvalidConnectorResponse(
                "vendor response failed schema validation"
            ) from None

    def validate_device(self, *, scope: SupportScope, serial_number: str) -> DeviceSnapshot:
        _require_text_inputs(serial_number)
        device = self._model(
            DeviceSnapshot,
            self._request(
                "POST",
                "validate_device",
                scope=scope,
                payload={"serial_number": serial_number},
            ),
        )
        if device.serial_number != serial_number:
            raise InvalidConnectorResponse("vendor response reference mismatch") from None
        with self._lock:
            owner = self._device_owners.get(device.device_ref)
            if owner is not None and owner != self._scope_key(scope):
                raise NotFound("device not found") from None
            self._device_owners[device.device_ref] = self._scope_key(scope)
        return device

    def get_warranty_status(self, *, scope: SupportScope, device_ref: str) -> WarrantySnapshot:
        _require_text_inputs(device_ref)
        with self._lock:
            self._assert_owner(self._device_owners, device_ref, scope)
        result = self._model(
            WarrantySnapshot,
            self._request("GET", "get_warranty_status", scope=scope, params={"device_ref": device_ref}),
        )
        if result.device_ref != device_ref:
            raise InvalidConnectorResponse("vendor response reference mismatch") from None
        with self._lock:
            self._device_owners[device_ref] = self._scope_key(scope)
        return result

    def draft_repair_ticket(self, *, scope: SupportScope, device_ref: str, issue_code: str) -> RepairDraft:
        _require_text_inputs(device_ref, issue_code)
        with self._lock:
            self._assert_owner(self._device_owners, device_ref, scope)
        result = self._model(
            RepairDraft,
            self._request("POST", "draft_repair_ticket", scope=scope, payload={"device_ref": device_ref, "issue_code": issue_code}),
        )
        if result.device_ref != device_ref or result.issue_code != issue_code:
            raise InvalidConnectorResponse("vendor response reference mismatch") from None
        with self._lock:
            self._device_owners[device_ref] = self._scope_key(scope)
            owner = self._draft_owners.get(result.draft_ref)
            if owner is not None and owner != self._scope_key(scope):
                raise NotFound("repair draft not found") from None
            existing = self._drafts_by_ref.get(result.draft_ref)
            if existing is not None and existing != result:
                raise InvalidConnectorResponse("repair draft reference conflict") from None
            self._drafts_by_ref[result.draft_ref] = result
            self._draft_owners[result.draft_ref] = self._scope_key(scope)
        return result

    def create_repair_ticket(self, *, scope: SupportScope, draft_ref: str, idempotency_key: str) -> RepairTicket:
        _require_text_inputs(draft_ref, idempotency_key)
        scope_key = self._scope_key(scope)
        scoped_key = (*scope_key, idempotency_key)
        with self._lock:
            draft = self._drafts_by_ref.get(draft_ref)
            if draft is None or self._draft_owners.get(draft_ref) != scope_key:
                raise NotFound("repair draft not found") from None
            self._assert_owner(self._device_owners, draft.device_ref, scope)
        canonical = json.dumps(
            draft.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        state = self._write_state(scoped_key)
        with state.lock:
            if state.status == "succeeded" and state.ticket is not None:
                if state.digest is None or state.draft is None:
                    if (
                        state.ticket.draft_ref != draft.draft_ref
                        or state.ticket.device_ref != draft.device_ref
                        or state.ticket.issue_code != draft.issue_code
                    ):
                        raise IdempotencyConflict(
                            "idempotency key payload conflict"
                        ) from None
                    state.digest = digest
                    state.draft = draft
                elif state.digest != digest:
                    raise IdempotencyConflict(
                        "idempotency key payload conflict"
                    ) from None
                return state.ticket.model_copy(deep=True)
            if state.digest is not None and state.digest != digest:
                raise IdempotencyConflict("idempotency key payload conflict") from None
            if state.status in {"inflight", "uncertain"}:
                raise UncertainWrite("write outcome is uncertain; lookup required") from None
            state.digest = digest
            state.draft = draft
            state.status = "inflight"
            try:
                result = self._model(
                    RepairTicket,
                    self._request(
                        "POST", "create_repair_ticket", scope=scope,
                        payload={"draft_ref": draft_ref},
                        idempotency_key=idempotency_key, write=True,
                    ),
                )
                if (
                    result.draft_ref != draft.draft_ref
                    or result.device_ref != draft.device_ref
                    or result.issue_code != draft.issue_code
                ):
                    raise InvalidConnectorResponse("vendor response reference mismatch") from None
            except _DefiniteWriteRejected:
                state.status = "absent"
                raise InvalidConnectorResponse("vendor write rejected") from None
            except (PermissionDenied, IdempotencyConflict, NotFound):
                state.status = "absent"
                raise
            except ConnectorError:
                state.status = "uncertain"
                raise UncertainWrite("write outcome is uncertain; lookup required") from None
            with self._lock:
                ticket_owner = self._ticket_owners.get(result.ticket_id)
                if ticket_owner is not None and ticket_owner != scope_key:
                    state.status = "uncertain"
                    raise UncertainWrite("ticket identity conflict") from None
                self._device_owners[draft.device_ref] = scope_key
                self._ticket_owners[result.ticket_id] = scope_key
            if state.ticket is not None and state.ticket != result:
                state.status = "uncertain"
                raise UncertainWrite("idempotency result conflict") from None
            state.ticket = result
            state.status = "succeeded"
            return result.model_copy(deep=True)

    def get_repair_ticket_by_idempotency_key(
        self, *, scope: SupportScope, idempotency_key: str
    ) -> RepairTicket | None:
        _require_text_inputs(idempotency_key)
        scope_key = self._scope_key(scope)
        scoped_key = (*scope_key, idempotency_key)
        state = self._write_state(scoped_key)
        with state.lock:
            try:
                payload = self._request(
                    "POST",
                    "get_repair_ticket_by_idempotency_key",
                    scope=scope,
                    payload={"idempotency_key": idempotency_key},
                    write=True,
                )
                if not isinstance(payload, dict) or type(payload.get("found")) is not bool:
                    raise InvalidConnectorResponse("vendor response failed schema validation") from None
                if payload["found"] is False:
                    if set(payload) != {"found"}:
                        raise InvalidConnectorResponse("vendor response failed schema validation") from None
                    if state.ticket is not None:
                        raise InvalidConnectorResponse("vendor response reference mismatch") from None
                    state.status = "absent"
                    return None
                if set(payload) != {"found", "ticket"}:
                    raise InvalidConnectorResponse("vendor response failed schema validation") from None
                ticket = self._model(RepairTicket, payload["ticket"])
                if state.draft is not None and (
                    ticket.draft_ref != state.draft.draft_ref
                    or ticket.device_ref != state.draft.device_ref
                    or ticket.issue_code != state.draft.issue_code
                ):
                    raise InvalidConnectorResponse("vendor response reference mismatch") from None
                if state.ticket is not None and ticket != state.ticket:
                    raise InvalidConnectorResponse("vendor response reference mismatch") from None
                with self._lock:
                    owner = self._ticket_owners.get(ticket.ticket_id)
                    if owner is not None and owner != scope_key:
                        raise NotFound("repair ticket not found") from None
                    self._ticket_owners[ticket.ticket_id] = scope_key
                state.ticket = ticket
                state.status = "succeeded"
                return ticket.model_copy(deep=True)
            except ConnectorError:
                if state.status != "succeeded":
                    state.status = "uncertain"
                raise UncertainWrite("idempotency lookup outcome is uncertain") from None

    def get_repair_ticket(self, *, scope: SupportScope, ticket_id: str) -> RepairTicket:
        _require_text_inputs(ticket_id)
        with self._lock:
            self._assert_owner(self._ticket_owners, ticket_id, scope)
        result = self._model(
            RepairTicket,
            self._request("GET", "get_repair_ticket", scope=scope, params={"ticket_id": ticket_id}),
        )
        if result.ticket_id != ticket_id:
            raise InvalidConnectorResponse("vendor response reference mismatch") from None
        with self._lock:
            self._ticket_owners[ticket_id] = self._scope_key(scope)
        return result

    def search_knowledge(self, *, scope: SupportScope, query: str, limit: int = 5) -> tuple[KnowledgeHit, ...]:
        _require_text_inputs(query)
        if type(limit) is not int or not 1 <= limit <= 20:
            raise InvalidConnectorResponse("invalid connector input") from None
        payload = self._request("GET", "search_knowledge", scope=scope, params={"query": query, "limit": limit})
        if not isinstance(payload, list):
            raise InvalidConnectorResponse("vendor response failed schema validation") from None
        if len(payload) > limit:
            raise InvalidConnectorResponse("vendor response reference mismatch") from None
        return tuple(self._model(KnowledgeHit, item) for item in payload)

    def request_human_handoff(self, *, scope: SupportScope, reason_code: str, summary: str) -> HandoffReceipt:
        _require_text_inputs(reason_code, summary)
        result = self._model(
            HandoffReceipt,
            self._request("POST", "request_human_handoff", scope=scope, payload={"reason_code": reason_code, "summary": summary}),
        )
        if result.reason_code != reason_code:
            raise InvalidConnectorResponse("vendor response reference mismatch") from None
        return result
