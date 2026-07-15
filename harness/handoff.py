"""Deterministic, model-free human handoff and safe operator summaries."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from connectors.base import SupportScope
from harness.state_machine import CaseState, CaseStateMachine, InvalidTransition
from harness.store import CaseStore, VersionConflict, thaw_json

_SECRET = re.compile(r"(?i)(token|password|secret|api[_-]?key)\s*[:=]\s*\S+")


class StateChainCorrupt(RuntimeError):
    """Persisted state events do not form the declared state machine path."""


def derive_case_state(store: CaseStore, case_id: str, tenant_id: str) -> CaseState:
    store.get_case(case_id, tenant_id=tenant_id)
    state = CaseState.NEW
    machine = CaseStateMachine()
    for event in store.list_events(case_id, tenant_id=tenant_id):
        if event.event_type != "case_state_changed":
            continue
        data = thaw_json(event.payload)
        try:
            if type(data) is not dict or set(data) not in (
                {"from_state", "to_state"}, {"from_state", "to_state", "reason"}
            ):
                raise ValueError
            if any(type(data[key]) is not str or not data[key] for key in data):
                raise ValueError
            if "reason" in data and len(data["reason"]) > 160:
                raise ValueError
            source, target = CaseState(data["from_state"]), CaseState(data["to_state"])
            if source is not state:
                raise ValueError
            state = machine.transition(state, target)
        except Exception:
            raise StateChainCorrupt("case state history is invalid") from None
    return state


def append_transition(store: CaseStore, *, case_id: str, tenant_id: str,
                      source: CaseState, target: CaseState, reason: str,
                      expected_version: int | None = None) -> Any:
    CaseStateMachine().transition(source, target)
    version = (store.get_case(case_id, tenant_id=tenant_id).version
               if expected_version is None else expected_version)
    return store.append_event(case_id, expected_version=version,
        event_type="case_state_changed", tenant_id=tenant_id,
        payload={"from_state": source.value, "to_state": target.value, "reason": reason})


@dataclass(frozen=True, slots=True)
class HandoffSummary:
    case_id: str
    state: CaseState
    issue_summary: str
    completed_diagnostics: tuple[str, ...]
    connector_snapshots: tuple[str, ...]
    rejected_actions: tuple[str, ...]
    recommended_next_step: str
    reason: str
    safety: bool

    def to_json(self) -> str:
        return json.dumps({
            "case_id": self.case_id, "state": self.state.value,
            "issue_summary": self.issue_summary,
            "completed_diagnostics": list(self.completed_diagnostics),
            "connector_snapshots": list(self.connector_snapshots),
            "rejected_actions": list(self.rejected_actions),
            "recommended_next_step": self.recommended_next_step,
            "reason": self.reason, "safety": self.safety,
        }, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class HandoffResult:
    case_id: str
    state: CaseState
    delivered: bool
    summary: HandoffSummary


class HandoffService:
    def __init__(self, *, store: CaseStore, connector: Any):
        self.store, self.connector = store, connector

    def build_summary(self, *, case_id: str, tenant_id: str, reason: str,
                      safety: bool) -> HandoffSummary:
        state = derive_case_state(self.store, case_id, tenant_id)
        messages, rejected = [], []
        for event in self.store.list_events(case_id, tenant_id=tenant_id):
            data = thaw_json(event.payload)
            if event.event_type == "customer_message" and isinstance(data.get("message"), str):
                messages.append(_SECRET.sub("[redacted]", data["message"])[:300])
            elif event.event_type == "decision_rejected" and isinstance(data.get("code"), str):
                rejected.append(data["code"][:80])
        diagnostics, snapshots = [], []
        for run in self.store.list_tool_runs(case_id, tenant_id=tenant_id):
            if run.status != "succeeded" or run.result is None:
                continue
            diagnostics.append(run.tool_name)
            snapshots.append(f"{run.tool_name}:{run.tool_run_id}")
        return HandoffSummary(case_id, state, messages[-1] if messages else "No issue summary supplied",
            tuple(sorted(set(diagnostics))), tuple(sorted(snapshots)), tuple(rejected[-8:]),
            "Operator review within the current authorized case scope", reason[:80], safety)

    def request(self, *, case_id: str, tenant_id: str, reason: str,
                safety: bool = False) -> HandoffResult:
        case = self.store.get_case(case_id, tenant_id=tenant_id)
        state = derive_case_state(self.store, case_id, tenant_id)
        if state is CaseState.ESCALATED:
            return HandoffResult(case_id, state, False,
                self.build_summary(case_id=case_id, tenant_id=tenant_id, reason=reason, safety=safety))
        try:
            append_transition(self.store, case_id=case_id, tenant_id=tenant_id,
                source=state, target=CaseState.ESCALATED, reason=reason,
                expected_version=case.version)
        except VersionConflict:
            if derive_case_state(self.store, case_id, tenant_id) is not CaseState.ESCALATED:
                raise
            return HandoffResult(case_id, CaseState.ESCALATED, False,
                self.build_summary(case_id=case_id, tenant_id=tenant_id, reason=reason, safety=safety))
        summary = self.build_summary(case_id=case_id, tenant_id=tenant_id, reason=reason, safety=safety)
        delivered = True
        try:
            connector_summary=summary.to_json()
            if len(connector_summary) > 500:
                connector_summary=json.dumps({"case_id":case_id,"state":"escalated",
                    "reason":reason[:80],"safety":safety,"issue_summary":summary.issue_summary[:120]},
                    sort_keys=True,separators=(",",":"),ensure_ascii=False)
            self.connector.request_human_handoff(scope=SupportScope(
                tenant_id=tenant_id, customer_ref=case.customer_ref),
                reason_code="SAFETY" if safety else "UNRESOLVED", summary=connector_summary)
            event_type = "handoff_delivered"
        except Exception:
            delivered, event_type = False, "handoff_delivery_failed"
        current = self.store.get_case(case_id, tenant_id=tenant_id)
        self.store.append_event(case_id, expected_version=current.version, event_type=event_type,
            payload={"reason": reason[:80]}, tenant_id=tenant_id)
        return HandoffResult(case_id, CaseState.ESCALATED, delivered, summary)
