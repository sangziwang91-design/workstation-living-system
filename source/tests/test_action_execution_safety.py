from __future__ import annotations

from wls.config import default_config
from wls.policy import PolicyEngine
from wls.schemas import ActionSpec, RiskLevel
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
