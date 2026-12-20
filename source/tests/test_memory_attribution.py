from __future__ import annotations

from wls.memory_attribution import MemoryAttributionStore


def test_unresolved_and_blocked_actions_do_not_become_negative_feedback() -> None:
    assert MemoryAttributionStore._task_success_from_outcomes([
        {"action_id": "a1", "status": "UNKNOWN_SIDE_EFFECT", "success": False},
    ]) is None
    assert MemoryAttributionStore._task_success_from_outcomes([
        {"action_id": "a1", "status": "WAITING_APPROVAL", "success": False},
        {"action_id": "a2", "status": "BLOCKED_BY_PREVIOUS_ACTION", "success": False},
    ]) is None
    assert MemoryAttributionStore._task_success_from_outcomes([
        {"action_id": "a1", "status": "REJECTED", "success": False},
    ]) is None


def test_known_failure_and_fully_succeeded_plan_are_classified() -> None:
    assert MemoryAttributionStore._task_success_from_outcomes([
        {"action_id": "a1", "status": "FAILED", "success": False},
    ]) is False
    assert MemoryAttributionStore._task_success_from_outcomes([
        {"action_id": "a1", "status": "SUCCEEDED", "success": True},
        {"action_id": "a2", "status": "SUCCEEDED", "success": True},
    ]) is True


def test_refuted_prediction_can_weaken_memory_when_task_outcome_is_unknown() -> None:
    assert MemoryAttributionStore._memory_outcome_from_task_and_predictions(
        None, ["REFUTED"]
    ) is False
    assert MemoryAttributionStore._memory_outcome_from_task_and_predictions(
        None, ["SUPPORTED"]
    ) is None


def test_downstream_blocked_by_known_failure_preserves_negative_feedback() -> None:
    assert MemoryAttributionStore._task_success_from_outcomes([
        {"action_id": "a1", "status": "FAILED", "success": False},
        {
            "action_id": "a2",
            "status": "BLOCKED_BY_PREVIOUS_ACTION",
            "success": False,
            "blocked_by_action_id": "a1",
        },
    ]) is False
