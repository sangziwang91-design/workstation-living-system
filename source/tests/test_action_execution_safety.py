from __future__ import annotations

from wls.config import default_config
from wls.policy import PolicyEngine
from wls.schemas import ActionSpec, RiskLevel
from wls.tools import ToolDefinition, ToolRegistry
from wls.runtime import LivingSystem
from wls.architecture_validation import _insert_waiting_write_action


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


def test_plugin_side_effect_class_sets_policy_risk_floor() -> None:
    policy = PolicyEngine(default_config())
    registry = ToolRegistry(policy)
    registry.register(
        ToolDefinition("plugin_publish", lambda _args: {"ok": True}, "irreversible")
    )
    action = ActionSpec(
        tool="plugin_publish",
        arguments={},
        purpose="Publish through a plugin",
        expected_result="Publication receipt",
        acceptance=["output ok is true"],
    )

    assert policy.classify(action) is RiskLevel.IRREVERSIBLE


def test_unknown_plugin_side_effect_class_is_rejected() -> None:
    registry = ToolRegistry(PolicyEngine(default_config()))

    try:
        registry.register(
            ToolDefinition("plugin_unknown_effect", lambda _args: {}, "maybe")
        )
    except ValueError as exc:
        assert "unknown side-effect class" in str(exc)
    else:
        raise AssertionError("unknown side-effect class was accepted")


def test_approval_consumption_and_running_claim_are_atomic(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    action = _insert_waiting_write_action(
        runtime, runtime.config.sandbox_path / "atomic-approval.txt", "payload"
    )
    approval_id = runtime.approvals.issue(
        action.action_id, True, 5, "test atomic execution claim"
    )

    assert runtime.approvals.validate_and_consume(
        action, approval_id, claim_action=True
    ) is True
    row = runtime.db.query_one(
        "SELECT status,approval_id FROM actions WHERE action_id=?",
        (action.action_id,),
    )
    approval = runtime.db.query_one(
        "SELECT consumed_at FROM approvals WHERE approval_id=?",
        (approval_id,),
    )
    assert row["status"] == "RUNNING"
    assert row["approval_id"] == approval_id
    assert approval["consumed_at"] is not None
    assert runtime.approvals.validate_and_consume(
        action, approval_id, claim_action=True
    ) is False


def test_unknown_side_effect_retry_requires_explicit_reconciliation_evidence(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    action = _insert_waiting_write_action(
        runtime, runtime.config.sandbox_path / "unknown-effect.txt", "payload"
    )
    runtime.db.execute(
        "UPDATE actions SET status='UNKNOWN_SIDE_EFFECT' WHERE action_id=?",
        (action.action_id,),
    )

    try:
        runtime.resolve_unknown_action(action.action_id, "RETRY_SAFE", {})
    except ValueError as exc:
        assert "no_side_effect_verified" in str(exc)
    else:
        raise AssertionError("empty retry evidence was accepted")

    evidence = {
        "no_side_effect_verified": True,
        "verification_method": "remote_state_check",
        "evidence_ref": "reconciliation://owner-check/001",
        "verified_by": "owner",
    }
    runtime.resolve_unknown_action(action.action_id, "RETRY_SAFE", evidence)

    row = runtime.db.query_one(
        "SELECT status,error,approval_id,started_at,result_json FROM actions WHERE action_id=?",
        (action.action_id,),
    )
    assert row["status"] == "PLANNED"
    assert row["approval_id"] is None
    assert row["started_at"] is None
    assert row["result_json"] is None
    assert "no_side_effect_verified" in row["error"]
