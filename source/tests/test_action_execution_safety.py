from __future__ import annotations

from wls.config import default_config
from wls.policy import PolicyEngine
from wls.schemas import ActionSpec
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
