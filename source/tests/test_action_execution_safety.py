from __future__ import annotations

from wls.architecture_validation import _insert_waiting_write_action
from wls.config import default_config
from wls.policy import PolicyEngine
from wls.runtime import LivingSystem
from wls.schemas import ActionSpec, Plan, RiskLevel, SkillDefinition
from wls.tools import ToolDefinition, ToolRegistry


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


def test_plan_actions_and_recovery_preserve_order_after_approval_gate(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    target = runtime.config.sandbox_path / "ordered.txt"
    first = ActionSpec(
        tool="write_file",
        arguments={"path": str(target), "content": "ordered"},
        purpose="Write the prerequisite file",
        expected_result="The prerequisite file exists",
        risk=RiskLevel.REVERSIBLE_WRITE,
        acceptance=["output contains path"],
    )
    second = ActionSpec(
        tool="read_file",
        arguments={"path": str(target)},
        purpose="Read the prerequisite file",
        expected_result="The prerequisite file content is returned",
        risk=RiskLevel.READ,
        acceptance=["output contains content"],
    )
    plan = Plan(
        rationale="The second action depends on the first action's file output",
        actions=[first, second],
    )
    runtime._persist_plan_and_ack_events("ordered-cycle", plan, [])

    outcomes = runtime._execute_plan(plan)
    assert outcomes[0]["status"] == "WAITING_APPROVAL"
    assert outcomes[1]["status"] == "BLOCKED_BY_PREVIOUS_ACTION"
    assert runtime.db.query_one(
        "SELECT status FROM actions WHERE action_id=?", (second.action_id,)
    )["status"] == "PLANNED"

    recovery = runtime._resume_durable_actions()
    assert any(
        item.get("action_id") == second.action_id
        and item["status"] == "BLOCKED_BY_PREVIOUS_ACTION"
        for item in recovery
    )
    assert runtime.db.query_one(
        "SELECT status FROM actions WHERE action_id=?", (second.action_id,)
    )["status"] == "PLANNED"

    runtime.approvals.issue(first.action_id, True, 30, "approve prerequisite write")
    resumed = runtime.resume_action(first.action_id)
    assert resumed["success"] is True
    assert runtime.db.query_one(
        "SELECT status FROM actions WHERE action_id=?", (first.action_id,)
    )["status"] == "SUCCEEDED"

    recovery = runtime._resume_durable_actions()
    assert any(item.get("action_id") == second.action_id and item["success"] for item in recovery)
    assert runtime.db.query_one(
        "SELECT status FROM actions WHERE action_id=?", (second.action_id,)
    )["status"] == "SUCCEEDED"


def test_run_command_cwd_is_bound_to_high_risk_owner_approval(tmp_path) -> None:
    config = default_config(tmp_path / "home")
    config.tool_policy["allowed_commands"] = ["python"]
    policy = PolicyEngine(config)
    action = ActionSpec(
        tool="run_command",
        arguments={"command": ["python", "-c", "pass"], "cwd": str(tmp_path)},
        purpose="Run a bounded command",
        expected_result="Command exits successfully",
        risk=RiskLevel.HIGH,
        acceptance=["output returncode is zero"],
    )

    policy.validate_arguments(action)
    decision = policy.decide(action)
    approved = policy.decide(action, approval_valid=True)

    assert decision.allowed is False
    assert decision.requires_approval is True
    assert approved.allowed is True


def test_write_file_hard_byte_cap_cannot_be_overridden_by_model_argument(tmp_path) -> None:
    config = default_config(tmp_path / "home")
    registry = ToolRegistry(PolicyEngine(config))
    target = config.sandbox_path / "bounded-output.txt"
    action = ActionSpec(
        tool="write_file",
        arguments={
            "path": str(target),
            "content": "x" * (10 * 1024 * 1024 + 1),
            "max_bytes": 2**31,
        },
        purpose="Write a bounded output",
        expected_result="The file is written",
        risk=RiskLevel.REVERSIBLE_WRITE,
        acceptance=["output contains path"],
    )

    result = registry.execute(action)

    assert result.success is False
    assert "content exceeds max_bytes" in str(result.error)
    assert not target.exists()


def test_http_get_blocks_private_literal_ips_and_unapproved_ports(tmp_path) -> None:
    config = default_config(tmp_path / "home")
    config.tool_policy["allowed_hosts"] = ["127.0.0.1", "example.com"]
    registry = ToolRegistry(PolicyEngine(config))
    private_ip = ActionSpec(
        tool="http_get",
        arguments={"url": "http://127.0.0.1/metadata", "host": "127.0.0.1"},
        purpose="Inspect a remote endpoint",
        expected_result="Endpoint response",
        risk=RiskLevel.READ,
        acceptance=["output status is 200"],
    )
    unusual_port = ActionSpec(
        tool="http_get",
        arguments={"url": "https://example.com:8443/status", "host": "example.com"},
        purpose="Inspect a remote endpoint",
        expected_result="Endpoint response",
        risk=RiskLevel.READ,
        acceptance=["output status is 200"],
    )

    private_result = registry.execute(private_ip)
    port_result = registry.execute(unusual_port)

    assert private_result.success is False
    assert "non-global IP" in str(private_result.error)
    assert port_result.success is False
    assert "port is not allowlisted" in str(port_result.error)


def test_approval_ttl_and_reason_are_bounded(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    action = _insert_waiting_write_action(
        runtime, runtime.config.sandbox_path / "approval-bounds.txt", "payload"
    )

    for ttl in (0, 61, True):
        try:
            runtime.approvals.issue(action.action_id, True, ttl, "owner reason")
        except ValueError as exc:
            assert "TTL" in str(exc)
        else:
            raise AssertionError(f"invalid TTL was accepted: {ttl!r}")
    try:
        runtime.approvals.issue(action.action_id, True, 10, "")
    except ValueError as exc:
        assert "reason" in str(exc)
    else:
        raise AssertionError("empty approval rationale was accepted")

    approval_id = runtime.approvals.issue(
        action.action_id, True, 10, "owner confirms exact action"
    )
    assert approval_id


def test_skill_outcome_is_recorded_once_after_approved_action_succeeds(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    skill = SkillDefinition(
        name="Approval-gated file writer",
        description="Writes one file after explicit owner approval",
        trigger_terms=["write approved file"],
        steps=[{"tool": "write_file", "purpose": "write file"}],
        risk=RiskLevel.REVERSIBLE_WRITE,
    )
    runtime.skills.add(skill)
    action = ActionSpec(
        tool="write_file",
        arguments={
            "path": str(runtime.config.sandbox_path / "skill-gated.txt"),
            "content": "pending approval",
        },
        purpose="Write a gated skill artifact",
        expected_result="The artifact exists",
        risk=RiskLevel.REVERSIBLE_WRITE,
        skill_id=skill.skill_id,
        acceptance=["output contains path"],
    )
    plan = Plan(
        rationale="The skill outcome is not known until approval and execution",
        actions=[action],
    )
    runtime._persist_plan_and_ack_events("skill-gated-cycle", plan, [])

    outcomes = runtime._execute_plan(plan)
    assert outcomes[0]["status"] == "WAITING_APPROVAL"
    assert runtime.db.query_one(
        "SELECT COUNT(*) AS n FROM skill_plan_outcomes WHERE plan_id=? AND skill_id=?",
        (plan.plan_id, skill.skill_id),
    )["n"] == 0

    runtime.approvals.issue(action.action_id, True, 10, "approve skill action")
    resumed = runtime.resume_action(action.action_id)
    assert resumed["success"] is True
    runtime._record_plan_skill_outcomes(plan.plan_id)

    outcome_row = runtime.db.query_one(
        "SELECT success FROM skill_plan_outcomes WHERE plan_id=? AND skill_id=?",
        (plan.plan_id, skill.skill_id),
    )
    skill_row = runtime.db.query_one(
        "SELECT use_count,success_rate FROM skills WHERE skill_id=?",
        (skill.skill_id,),
    )
    assert outcome_row["success"] == 1
    assert skill_row["use_count"] == 1
    assert skill_row["success_rate"] == 1.0


def test_durable_recovery_reconciles_plan_after_final_action_commit(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    target = runtime.config.sandbox_path / "reconcile.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("reconcile", encoding="utf-8")
    action = ActionSpec(
        tool="read_file",
        arguments={"path": str(target)},
        purpose="Read reconciliation fixture",
        expected_result="File content is returned",
        risk=RiskLevel.READ,
        acceptance=["output contains content"],
    )
    plan = Plan(rationale="One read action", actions=[action])
    runtime._persist_plan_and_ack_events("reconcile-cycle", plan, [])
    outcomes = runtime._execute_plan(plan)
    assert outcomes[0]["status"] == "SUCCEEDED"

    runtime.db.execute(
        "UPDATE plans SET status='IN_PROGRESS' WHERE plan_id=?", (plan.plan_id,)
    )
    runtime._resume_durable_actions()

    assert runtime.db.query_one(
        "SELECT status FROM plans WHERE plan_id=?", (plan.plan_id,)
    )["status"] == "COMPLETED"


def test_known_failed_skill_step_counts_once_while_downstream_is_blocked(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    skill = SkillDefinition(
        name="Sequential test skill",
        description="Has a first step and a dependent second step",
        trigger_terms=["sequential test"],
        steps=[
            {"tool": "read_file", "purpose": "read prerequisite"},
            {"tool": "write_file", "purpose": "write dependent output"},
        ],
        risk=RiskLevel.REVERSIBLE_WRITE,
    )
    runtime.skills.add(skill)
    first = ActionSpec(
        tool="read_file",
        arguments={"path": str(runtime.config.sandbox_path / "missing.txt")},
        purpose="Read missing prerequisite",
        expected_result="File content is returned",
        risk=RiskLevel.READ,
        skill_id=skill.skill_id,
        acceptance=["output contains content"],
    )
    second = ActionSpec(
        tool="write_file",
        arguments={
            "path": str(runtime.config.sandbox_path / "dependent.txt"),
            "content": "dependent",
        },
        purpose="Write dependent output",
        expected_result="File is written",
        risk=RiskLevel.REVERSIBLE_WRITE,
        skill_id=skill.skill_id,
        acceptance=["output contains path"],
    )
    plan = Plan(rationale="Second step depends on first", actions=[first, second])
    runtime._persist_plan_and_ack_events("skill-failure-cycle", plan, [])
    runtime.db.execute(
        "UPDATE actions SET status='FAILED' WHERE action_id=?", (first.action_id,)
    )

    runtime._record_plan_skill_outcomes(plan.plan_id)
    runtime._record_plan_skill_outcomes(plan.plan_id)

    skill_row = runtime.db.query_one(
        "SELECT use_count,success_rate FROM skills WHERE skill_id=?", (skill.skill_id,)
    )
    outcome_row = runtime.db.query_one(
        "SELECT success FROM skill_plan_outcomes WHERE plan_id=? AND skill_id=?",
        (plan.plan_id, skill.skill_id),
    )
    assert outcome_row["success"] == 0
    assert skill_row["use_count"] == 1
    assert skill_row["success_rate"] == 0.0


def test_living_system_tool_registry_rejects_direct_execution_without_runtime_capability(tmp_path) -> None:
    runtime = LivingSystem(default_config(tmp_path / "home"))
    target = runtime.config.sandbox_path / "direct-bypass.txt"
    action = ActionSpec(
        tool="write_file",
        arguments={"path": str(target), "content": "must not execute"},
        purpose="Attempt direct tool execution",
        expected_result="File is written",
        risk=RiskLevel.REVERSIBLE_WRITE,
        acceptance=["output contains path"],
    )

    result = runtime.tools.execute(action)

    assert result.success is False
    assert result.observed_side_effect is False
    assert "runtime execution capability required" in str(result.error)
    assert not target.exists()
