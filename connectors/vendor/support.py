"""HTTPS-only vendor support adapter with a fixed outbound request surface."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

import requests
from pydantic import ValidationError

from connectors.base import (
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
    UncertainWrite,
    WarrantySnapshot,
)


def _strict_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


class VendorSupportConnector:
    _HOST_PATTERN = re.compile(
        r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
    )
    _PATHS = {
        "validate_device": "/v1/devices/validate",
        "get_warranty_status": "/v1/warranties",
        "draft_repair_ticket": "/v1/repair-drafts",
        "create_repair_ticket": "/v1/repair-tickets",
        "get_repair_ticket": "/v1/repair-tickets",
        "search_knowledge": "/v1/knowledge",
        "request_human_handoff": "/v1/handoffs",
    }

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        session: requests.Session | None = None,
        allowed_host: str | None = None,
        allowed_port: int = 443,
        connect_timeout: float = 2.0,
        read_timeout: float = 5.0,
        max_response_bytes: int = 1_000_000,
    ) -> None:
        try:
            parsed = urlsplit(base_url)
            hostname = parsed.hostname
            parsed_port = parsed.port
        except (TypeError, ValueError):
            raise ValueError("invalid vendor base URL") from None
        expected_host = allowed_host or hostname
        valid = (
            parsed.scheme == "https"
            and bool(hostname)
            and hostname == expected_host
            and hostname.isascii()
            and bool(self._HOST_PATTERN.fullmatch(hostname))
            and all(not label.startswith("xn--") for label in hostname.split("."))
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
            and parsed.path in ("", "/")
            and (parsed_port or 443) == allowed_port
            and isinstance(allowed_port, int)
            and 1 <= allowed_port <= 65535
        )
        if not valid:
            raise ValueError("invalid vendor base URL")
        if not isinstance(token, str) or not token or any(c in token for c in "\r\n"):
            raise ValueError("invalid vendor credential")
        if connect_timeout <= 0 or read_timeout <= 0 or max_response_bytes <= 0:
            raise ValueError("invalid vendor transport limits")
        self._base_url = f"https://{hostname}" + (f":{allowed_port}" if allowed_port != 443 else "")
        self._origin = ("https", hostname, allowed_port)
        self._token = token
        self._session = session if session is not None else requests.Session()
        self._timeout = (float(connect_timeout), float(read_timeout))
        self._max_response_bytes = max_response_bytes

    def _request(
        self,
        method: str,
        operation: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        write: bool = False,
    ) -> Any:
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self._token}"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        response = None
        try:
            response = self._session.request(
                method=method,
                url=self._base_url + self._PATHS[operation],
                params=params,
                json=payload,
                headers=headers,
                timeout=self._timeout,
                allow_redirects=False,
                verify=True,
            )
            try:
                parsed_url = urlsplit(response.url)
                response_origin = (
                    parsed_url.scheme,
                    parsed_url.hostname,
                    parsed_url.port or 443,
                )
            except (TypeError, ValueError):
                raise InvalidConnectorResponse("vendor response origin mismatch") from None
            if 300 <= response.status_code < 400:
                raise InvalidConnectorResponse("vendor redirect rejected")
            if response_origin != self._origin:
                raise InvalidConnectorResponse("vendor response origin mismatch")
            if response.status_code in (401, 403):
                raise PermissionDenied("connector permission denied")
            if response.status_code == 404:
                raise NotFound("resource not found")
            if response.status_code == 409 and write:
                raise IdempotencyConflict("idempotency key payload conflict")
            if response.status_code >= 500:
                if write:
                    raise UncertainWrite("write outcome is uncertain")
                raise InvalidConnectorResponse("vendor service error")
            if response.status_code >= 400:
                raise InvalidConnectorResponse("vendor request rejected")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                raise InvalidConnectorResponse("vendor response is not JSON")
            content = response.content
            if len(content) > self._max_response_bytes:
                raise InvalidConnectorResponse("vendor response too large")
            try:
                return json.loads(
                    content.decode("utf-8"),
                    object_pairs_hook=_strict_json_object,
                    parse_constant=_reject_json_constant,
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                raise InvalidConnectorResponse("vendor returned invalid JSON") from exc
        except requests.Timeout as exc:
            if write:
                raise UncertainWrite("write outcome is uncertain") from exc
            raise ConnectorTimeout("connector timed out") from exc
        except requests.RequestException as exc:
            if write:
                raise UncertainWrite("write outcome is uncertain") from exc
            raise InvalidConnectorResponse("vendor transport failure") from exc
        finally:
            if response is not None:
                response.close()

    @staticmethod
    def _model(model_type, payload):
        try:
            # JSON mode permits RFC3339 timestamps while retaining strict scalar
            # types, enum validation, frozen output, and extra-field rejection.
            return model_type.model_validate_json(
                json.dumps(payload, separators=(",", ":"))
            )
        except (ValidationError, TypeError, ValueError) as exc:
            raise InvalidConnectorResponse("vendor response failed schema validation") from exc

    def validate_device(self, *, serial_number: str, customer_ref: str) -> DeviceSnapshot:
        payload = self._request(
            "POST",
            "validate_device",
            payload={"serial_number": serial_number, "customer_ref": customer_ref},
        )
        return self._model(DeviceSnapshot, payload)

    def get_warranty_status(self, *, device_ref: str) -> WarrantySnapshot:
        payload = self._request("GET", "get_warranty_status", params={"device_ref": device_ref})
        return self._model(WarrantySnapshot, payload)

    def draft_repair_ticket(self, *, device_ref: str, issue_code: str) -> RepairDraft:
        payload = self._request(
            "POST", "draft_repair_ticket", payload={"device_ref": device_ref, "issue_code": issue_code}
        )
        return self._model(RepairDraft, payload)

    def create_repair_ticket(self, *, draft: RepairDraft, idempotency_key: str) -> RepairTicket:
        payload = self._request(
            "POST",
            "create_repair_ticket",
            payload={"draft": draft.model_dump(mode="json")},
            idempotency_key=idempotency_key,
            write=True,
        )
        return self._model(RepairTicket, payload)

    def get_repair_ticket(self, *, ticket_id: str) -> RepairTicket:
        payload = self._request("GET", "get_repair_ticket", params={"ticket_id": ticket_id})
        return self._model(RepairTicket, payload)

    def search_knowledge(self, *, query: str, limit: int = 5) -> tuple[KnowledgeHit, ...]:
        payload = self._request("GET", "search_knowledge", params={"query": query, "limit": limit})
        if not isinstance(payload, list):
            raise InvalidConnectorResponse("vendor response failed schema validation")
        return tuple(self._model(KnowledgeHit, item) for item in payload)

    def request_human_handoff(self, *, reason_code: str, summary: str) -> HandoffReceipt:
        payload = self._request(
            "POST", "request_human_handoff", payload={"reason_code": reason_code, "summary": summary}
        )
        return self._model(HandoffReceipt, payload)
