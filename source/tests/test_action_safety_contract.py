from __future__ import annotations

from wls.config import default_config
from wls.evaluator import Evaluator
from wls.policy import PolicyEngine
from wls.schemas import ActionResult, ActionSpec, RiskLevel
from wls.tools import ToolDefinition, ToolRegistry


def _result(*, success: bool = True, observed_side_effect: bool = False) -> ActionResult:
    return ActionResult(
        action_id="action-test",
        success=success,
        output={"ok": True},
        started_at="2026-01-01T00:00:00+00:00",
        observed_side_effect=observed_side_effect,
    )


def test_empty_acceptance_contract_cannot_be_accepted() -> None:
    action = ActionSpec(
        tool="noop",
        arguments={},
        purpose="Run a bounded no-op",
        expected_result="No external change",
        acceptance=[],
    )

    report = Evaluator().evaluate(action, _result())

    assert report["contract_valid"] is False
    assert report["accepted"] is False
    assert report["error"] == "missing or malformed acceptance criteria"


def test_idempotency_key_changes_when_acceptance_or_risk_changes() -> None:
    common = {
        "tool": "write_file",
        "arguments": {"path": "x.txt", "content": "x"},
        "purpose": "Write the test file",
        "expected_result": "The file is written",
    }
    first = ActionSpec(**common, risk=RiskLevel.REVERSIBLE_WRITE, acceptance=["output contains path"])
    stricter = ActionSpec(**common, risk=RiskLevel.REVERSIBLE_WRITE, acceptance=["output contains path", "output contains bytes"])
    higher_risk = ActionSpec(**common, risk=RiskLevel.HIGH, acceptance=["output contains path"])

    assert first.idempotency_key != stricter.idempotency_key
    assert first.idempotency_key != higher_risk.idempotency_key


def test_tool_failure_after_reversible_side_effect_is_marked_uncertain() -> None:
    registry = ToolRegistry(PolicyEngine(default_config()))
    registry.register(
        ToolDefinition(
            "test_reversible_failure",
            lambda _args: (_ for _ in ()).throw(OSError("failure after write")),
            "reversible",
        )
    )
    action = ActionSpec(
        tool="test_reversible_failure",
        arguments={},
        purpose="Exercise side-effect failure reporting",
        expected_result="The operation completes",
        acceptance=["output ok is true"],
    )

    result = registry.execute(action)

    assert result.success is False
    assert result.observed_side_effect is True
