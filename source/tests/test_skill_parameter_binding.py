from __future__ import annotations

from pathlib import Path
from typing import Any
import json

import pytest

from wls.config import default_config
from wls.runtime import LivingSystem
from wls.planner import PlanningProvider
from wls.schemas import ActionSpec, CandidateStatus, Plan, RiskLevel, SkillDefinition, new_id, utc_now


INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "directory": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4096,
        }
    },
    "required": ["directory"],
    "additionalProperties": False,
}


class FixedSkillProvider(PlanningProvider):
    """A deterministic test provider; it does not represent model learning."""

    def __init__(self, skill_id: str) -> None:
        self.skill_id = skill_id

    def create_plan(self, context: dict[str, Any]) -> dict[str, Any]:
        return {
            "rationale": "exercise canonical skill parameter binding",
            "actions": [
                {
                    "tool": "list_directory",
                    # Deliberately hostile values prove that the canonical
                    # skill definition, not provider-supplied args, wins.
                    "arguments": {"path": "/provider/override", "limit": 999999},
                    "purpose": "provider-supplied purpose must not override skill",
                    "expected_result": "bounded directory listing",
                    "risk": "IRREVERSIBLE",
                    "goal_id": None,
                    "skill_id": self.skill_id,
                    "acceptance": ["provider-supplied acceptance"],
                }
            ],
            "memory_ids": [],
            "world_fact_ids": [],
            "unknowns": [],
        }


def make_runtime(tmp_path: Path) -> LivingSystem:
    config = default_config(tmp_path / "home")
    config.sensors = []
    config.max_actions_per_cycle = 2
    config.sleep_after_idle_cycles = 100
    return LivingSystem(config)


def make_parameterized_skill(runtime: LivingSystem) -> dict[str, Any]:
    skill = SkillDefinition(
        name="inspect_parameterized_directory",
        description="List one explicitly supplied directory.",
        trigger_terms=["inspect", "directory", "listing"],
        steps=[
            {
                "tool": "list_directory",
                "arguments": {"limit": 20},
                "argument_bindings": {"path": "directory"},
                "purpose": "List the requested directory without modifying it.",
                "acceptance": ["output contains items"],
                "input_schema": INPUT_SCHEMA,
            }
        ],
        risk=RiskLevel.READ,
        status=CandidateStatus.APPROVED,
    )
    runtime.skills.validate_definition(skill)
    return skill.to_dict()


def plan_for_directory(runtime: LivingSystem, skill: dict[str, Any], directory: Path):
    runtime.planner.provider = FixedSkillProvider(str(skill["skill_id"]))
    context = {
        "goals": [
            {
                "goal_id": "goal_test",
                "task_spec": {"inputs": {"directory": str(directory)}},
            }
        ],
        "matching_skills": [skill],
        "budget": {"max_actions": 1},
        "paths": {"outbox": str(runtime.config.outbox_path), "sandbox": str(runtime.config.sandbox_path)},
    }
    return runtime.planner.plan(context)


def test_parameterized_skill_binds_distinct_unseen_directory_inputs(
    tmp_path: Path,
) -> None:
    runtime = make_runtime(tmp_path)
    try:
        skill = make_parameterized_skill(runtime)
        skill_id = str(skill["skill_id"])
        first = runtime.config.sandbox_path / "holdout_alpha"
        second = runtime.config.sandbox_path / "holdout_beta"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        (first / "alpha-only.txt").write_text("alpha", encoding="utf-8")
        (second / "beta-only.txt").write_text("beta", encoding="utf-8")

        first_plan = plan_for_directory(runtime, skill, first)
        second_plan = plan_for_directory(runtime, skill, second)

        first_action = first_plan.actions[0]
        second_action = second_plan.actions[0]
        assert first_action.arguments == {"limit": 20, "path": str(first)}
        assert second_action.arguments == {"limit": 20, "path": str(second)}
        assert first_action.risk == RiskLevel.READ
        assert second_action.risk == RiskLevel.READ
        assert first_action.purpose.startswith(f"[skill:{skill_id}]")
        assert first_action.acceptance == ["output contains items"]

        first_result = runtime.tools.execute(first_action)
        second_result = runtime.tools.execute(second_action)
        assert first_result.success is True
        assert second_result.success is True
        assert [item["name"] for item in first_result.output["items"]] == ["alpha-only.txt"]
        assert [item["name"] for item in second_result.output["items"]] == ["beta-only.txt"]
    finally:
        runtime.db.close_all()


@pytest.mark.parametrize(
    "inputs, message",
    [
        ({}, "missing required task_inputs"),
        ({"directory": 17}, "must be string"),
        ({"directory": "ok", "unexpected": "value"}, "unexpected task_inputs"),
        ({"directory": ""}, "violates string length constraints"),
    ],
)
def test_parameterized_skill_fails_closed_on_invalid_task_inputs(
    tmp_path: Path, inputs: dict[str, Any], message: str,
) -> None:
    runtime = make_runtime(tmp_path)
    try:
        skill = make_parameterized_skill(runtime)
        skill_id = str(skill["skill_id"])
        runtime.planner.provider = FixedSkillProvider(skill_id)
        context = {
            "goals": [{"goal_id": "goal_test", "task_spec": {"inputs": inputs}}],
            "matching_skills": [skill],
            "budget": {"max_actions": 1},
            "paths": {"outbox": str(runtime.config.outbox_path), "sandbox": str(runtime.config.sandbox_path)},
        }
        with pytest.raises(ValueError, match=message):
            runtime.planner.plan(context)
    finally:
        runtime.db.close_all()


def record_successful_directory_episode(
    runtime: LivingSystem, directory: Path
) -> None:
    cycle_id = new_id("cycle")
    runtime.db.execute(
        "INSERT INTO cycles(cycle_id,started_at,status) VALUES (?,?,?)",
        (cycle_id, utc_now(), "RUNNING"),
    )
    action = ActionSpec(
        tool="list_directory",
        arguments={"path": str(directory), "limit": 20},
        purpose="inspect a sample directory",
        expected_result="bounded directory listing",
        risk=RiskLevel.READ,
        acceptance=["output contains items"],
    )
    plan = Plan(rationale="record a successful directory inspection", actions=[action])
    runtime._persist_plan_and_ack_events(cycle_id, plan, [])
    outcomes = runtime._execute_plan(plan)
    assert len(outcomes) == 1
    assert outcomes[0]["success"] is True


def test_sleep_skill_induction_extracts_directory_parameter_from_distinct_episodes(
    tmp_path: Path,
) -> None:
    runtime = make_runtime(tmp_path)
    try:
        training_directories = [
            runtime.config.sandbox_path / f"training_{index}"
            for index in range(3)
        ]
        for index, directory in enumerate(training_directories):
            directory.mkdir(parents=True)
            (directory / f"training-{index}.txt").write_text(
                f"training {index}", encoding="utf-8"
            )
            record_successful_directory_episode(runtime, directory)

        skill_ids = runtime.skills.propose_from_action_sequences(minimum_repeats=3)
        assert len(skill_ids) == 1
        row = runtime.db.query_one(
            "SELECT status,definition_json FROM skills WHERE skill_id=?",
            (skill_ids[0],),
        )
        assert row is not None
        assert row["status"] == CandidateStatus.PROPOSED.value
        candidate = json.loads(row["definition_json"])
        step = candidate["steps"][0]
        assert candidate["description"].startswith("Induced one directory input")
        assert step["tool"] == "list_directory"
        assert step["arguments"] == {"limit": 20}
        assert step["argument_bindings"] == {"path": "directory"}
        assert step["input_schema"] == INPUT_SCHEMA
        assert skill_ids[0] not in {
            skill["skill_id"] for skill in runtime.skills.active()
        }

        # Exercise the induced candidate after a separate approval gate. This
        # test passes an approved in-memory view to Planner; it does not alter
        # the persisted PROPOSED status or bypass the production transition API.
        holdout = runtime.config.sandbox_path / "holdout_unseen"
        holdout.mkdir(parents=True)
        (holdout / "holdout-only.txt").write_text("holdout", encoding="utf-8")
        approved_view = {**candidate, "status": CandidateStatus.APPROVED.value}
        learned_plan = plan_for_directory(runtime, approved_view, holdout)
        learned_result = runtime.tools.execute(learned_plan.actions[0])
        assert learned_result.success is True
        learned_names = {item["name"] for item in learned_result.output["items"]}
        assert learned_names == {"holdout-only.txt"}

        # Frozen baseline: the original repeated-action implementation keeps
        # the first training path as a constant and cannot target the holdout.
        baseline_id = "skill_frozen_directory_baseline"
        baseline = {
            "skill_id": baseline_id,
            "status": CandidateStatus.APPROVED.value,
            "risk": RiskLevel.READ.value,
            "steps": [
                {
                    "tool": "list_directory",
                    "arguments": {"path": str(training_directories[0]), "limit": 20},
                    "purpose": "inspect a sample directory",
                }
            ],
        }
        runtime.planner.provider = FixedSkillProvider(baseline_id)
        baseline_plan = runtime.planner.plan(
            {
                "goals": [{"goal_id": "baseline_goal", "task_spec": {}}],
                "matching_skills": [baseline],
                "budget": {"max_actions": 1},
                "paths": {
                    "outbox": str(runtime.config.outbox_path),
                    "sandbox": str(runtime.config.sandbox_path),
                },
            }
        )
        baseline_result = runtime.tools.execute(baseline_plan.actions[0])
        assert baseline_result.success is True
        baseline_names = {item["name"] for item in baseline_result.output["items"]}
        assert "holdout-only.txt" not in baseline_names
        assert learned_names == {"holdout-only.txt"}
        assert baseline_names == {"training-0.txt"}
    finally:
        runtime.db.close_all()


def test_parameterized_skill_cannot_escape_the_wls_sandbox(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    try:
        skill = make_parameterized_skill(runtime)
        skill_id = str(skill["skill_id"])
        outside = tmp_path / "outside"
        outside.mkdir()
        runtime.planner.provider = FixedSkillProvider(skill_id)
        context = {
            "goals": [
                {"goal_id": "goal_test", "task_spec": {"inputs": {"directory": str(outside)}}}
            ],
            "matching_skills": [skill],
            "budget": {"max_actions": 1},
            "paths": {
                "outbox": str(runtime.config.outbox_path),
                "sandbox": str(runtime.config.sandbox_path),
            },
        }
        with pytest.raises(PermissionError, match="inside the WLS sandbox"):
            runtime.planner.plan(context)
    finally:
        runtime.db.close_all()


def test_parameterized_skill_rejects_non_read_only_tools(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    try:
        invalid = SkillDefinition(
            name="unsafe_parameterized_skill",
            description="Must be rejected.",
            trigger_terms=["unsafe"],
            steps=[
                {
                    "tool": "write_file",
                    "arguments": {"content": "x"},
                    "argument_bindings": {"path": "directory"},
                    "input_schema": INPUT_SCHEMA,
                }
            ],
            risk=RiskLevel.READ,
            status=CandidateStatus.PROPOSED,
        )
        with pytest.raises(ValueError, match="approved read-only tool"):
            runtime.skills.validate_definition(invalid)
    finally:
        runtime.db.close_all()
