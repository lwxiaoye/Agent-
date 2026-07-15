import pytest

from harness.state_machine import CaseState, CaseStateMachine, InvalidTransition


def test_repair_flow_has_explicit_transitions():
    machine = CaseStateMachine()
    path = [
        CaseState.NEW,
        CaseState.COLLECTING_CONTEXT,
        CaseState.DIAGNOSING,
        CaseState.WARRANTY_LOOKUP,
        CaseState.REPAIR_PROPOSED,
        CaseState.AWAITING_APPROVAL,
        CaseState.REPAIR_SUBMITTING,
        CaseState.REPAIR_CREATED,
        CaseState.RESOLVED,
    ]

    for current, target in zip(path, path[1:]):
        assert machine.transition(current, target) is target


def test_model_cannot_skip_approval():
    with pytest.raises(InvalidTransition):
        CaseStateMachine().transition(
            CaseState.REPAIR_PROPOSED,
            CaseState.REPAIR_SUBMITTING,
        )


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (CaseState.DIAGNOSING, CaseState.ESCALATED),
        (CaseState.REPAIR_SUBMITTING, CaseState.FAILED),
    ],
)
def test_exception_paths_are_explicit(current, target):
    assert CaseStateMachine().transition(current, target) is target


@pytest.mark.parametrize(
    "terminal_state",
    [CaseState.RESOLVED, CaseState.ESCALATED, CaseState.FAILED],
)
def test_terminal_states_cannot_transition(terminal_state):
    with pytest.raises(InvalidTransition):
        CaseStateMachine().transition(terminal_state, CaseState.COLLECTING_CONTEXT)


def test_invalid_transition_reports_the_rejected_edge():
    with pytest.raises(
        InvalidTransition,
        match="repair_proposed.*repair_submitting",
    ):
        CaseStateMachine().transition(
            CaseState.REPAIR_PROPOSED,
            CaseState.REPAIR_SUBMITTING,
        )


def test_transition_mapping_cannot_be_rewritten_to_skip_approval():
    with pytest.raises(TypeError):
        CaseStateMachine._TRANSITIONS[CaseState.REPAIR_PROPOSED] = frozenset(
            {CaseState.REPAIR_SUBMITTING}
        )

    with pytest.raises(InvalidTransition):
        CaseStateMachine().transition(
            CaseState.REPAIR_PROPOSED,
            CaseState.REPAIR_SUBMITTING,
        )


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("new", CaseState.COLLECTING_CONTEXT),
        (CaseState.NEW, "collecting_context"),
        ("unknown", "also_unknown"),
        (None, CaseState.NEW),
    ],
)
def test_transition_rejects_non_case_state_inputs(current, target):
    with pytest.raises(InvalidTransition):
        CaseStateMachine().transition(current, target)


@pytest.mark.parametrize("source", [
    CaseState.NEW, CaseState.COLLECTING_CONTEXT, CaseState.DIAGNOSING,
    CaseState.WARRANTY_LOOKUP, CaseState.REPAIR_PROPOSED,
    CaseState.AWAITING_APPROVAL, CaseState.REPAIR_SUBMITTING, CaseState.FAILED,
])
def test_every_active_state_can_escape_to_human(source):
    assert CaseStateMachine().transition(source, CaseState.ESCALATED) is CaseState.ESCALATED
