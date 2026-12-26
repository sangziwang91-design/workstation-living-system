from __future__ import annotations

import pytest

from wls.config import default_config
from wls.planner import OpenAICompatibleProvider, Planner
from wls.schemas import RiskLevel


class _StaticProvider:
    def __init__(self, payload: dict):
        self.payload = payload

    def create_plan(self, context: dict) -> dict:
        return self.payload


def _valid_payload() -> dict:
    return {
        "rationale": "A bounded read-only action is supported by the supplied evidence.",
        "actions": [
            {
                "tool": "list_directory",
                "arguments": {"path": "."},
                "purpose": "Inspect the explicitly scoped directory.",
                "expected_result": "A bounded directory listing is returned.",
                "risk": "READ",
                "goal_id": None,
                "skill_id": None,
                "acceptance": ["output contains items"],
            }
        ],
        "memory_ids": [],
        "world_fact_ids": [],
        "unknowns": [],
    }


def _planner(payload: dict) -> Planner:
    planner = Planner.__new__(Planner)
    planner.provider = _StaticProvider(payload)
    return planner


def _valid_context() -> dict:
    return {
        "available_tools": ["list_directory"],
        "memories": [],
        "world_facts": [],
        "goals": [],
        "matching_skills": [],
    }


def test_planner_rejects_unknown_risk_instead_of_downgrading_to_read() -> None:
    payload = _valid_payload()
    payload["actions"][0]["risk"] = "UNRECOGNIZED"

    with pytest.raises(ValueError, match="unknown action risk"):
        _planner(payload).plan(_valid_context())


def test_planner_rejects_missing_risk_instead_of_defaulting_to_read() -> None:
    payload = _valid_payload()
    del payload["actions"][0]["risk"]

    with pytest.raises(ValueError, match="missing required action keys"):
        _planner(payload).plan(_valid_context())


def test_planner_requires_observable_acceptance_criteria() -> None:
    payload = _valid_payload()
    payload["actions"][0]["acceptance"] = []

    with pytest.raises(ValueError, match="non-empty acceptance"):
        _planner(payload).plan(_valid_context())


def test_planner_accepts_only_explicit_risk_and_complete_action_contract() -> None:
    plan = _planner(_valid_payload()).plan(_valid_context())

    assert len(plan.actions) == 1
    assert plan.actions[0].risk is RiskLevel.READ
    assert plan.actions[0].acceptance == ["output contains items"]


def test_openai_compatible_planner_supports_provider_specific_endpoint_paths() -> None:
    provider = OpenAICompatibleProvider(
        {
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "endpoint_path": "/chat/completions",
            "model": "free-model",
        }
    )

    assert provider.endpoint_url == (
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )


@pytest.mark.parametrize(
    "endpoint_path",
    [
        "chat/completions",
        "//evil.example/chat/completions",
        "/v1/../admin",
        "/v1//chat/completions",
        "/v1/chat/completions?key=secret",
        "/v1/chat/%2e%2e/admin",
    ],
)
def test_openai_compatible_planner_rejects_unsafe_endpoint_paths(endpoint_path: str) -> None:
    with pytest.raises(ValueError, match="safe absolute API path"):
        OpenAICompatibleProvider(
            {
                "base_url": "https://api.example.com/v1",
                "endpoint_path": endpoint_path,
                "model": "test-model",
            }
        )


def test_openai_compatible_planner_keeps_default_endpoint_path() -> None:
    provider = OpenAICompatibleProvider(
        {"base_url": "https://api.example.com/v1", "model": "test-model"}
    )

    assert provider.endpoint_url == "https://api.example.com/v1/chat/completions"


def test_remote_planner_blocks_owner_specific_context_without_explicit_opt_in() -> None:
    provider = OpenAICompatibleProvider(
        {
            "base_url": "https://api.example.com/v1",
            "endpoint_path": "/chat/completions",
            "model": "free-model",
            "api_key_env": "WLS_TEST_MISSING_API_KEY",
        }
    )

    with pytest.raises(PermissionError, match="private WLS context"):
        provider.create_plan(
            {
                "cycle_id": "cycle-test",
                "goals": [{"title": "private owner goal"}],
                "available_tools": ["list_directory"],
            }
        )


def test_remote_planner_blocks_unlabelled_owner_memory_without_explicit_opt_in() -> None:
    provider = OpenAICompatibleProvider(
        {
            "base_url": "https://api.example.com/v1",
            "model": "free-model",
        }
    )

    with pytest.raises(PermissionError, match="private WLS context"):
        provider.create_plan(
            {
                "cycle_id": "cycle-test",
                "memories": [
                    {
                        "memory_type": "project_note",
                        "content": {"summary": "private project detail"},
                    }
                ],
            }
        )


def test_remote_planner_requires_explicit_free_only_disclosure_policy() -> None:
    provider = OpenAICompatibleProvider(
        {
            "base_url": "https://api.example.com/v1",
            "model": "free-model",
            "api_key_env": "WLS_TEST_MISSING_API_KEY",
        }
    )

    with pytest.raises(PermissionError, match="free-only cost ceiling"):
        provider.create_plan({"cycle_id": "cycle-test"})


def test_remote_planner_rejects_unclassified_context_fields() -> None:
    provider = OpenAICompatibleProvider(
        {
            "base_url": "https://api.example.com/v1",
            "model": "free-model",
            "api_key_env": "WLS_TEST_MISSING_API_KEY",
        }
    )

    with pytest.raises(PermissionError, match="unclassified WLS context"):
        provider.create_plan(
            {"cycle_id": "cycle-test", "new_future_context_field": {"owner_note": "private"}}
        )


def test_remote_planner_rejects_unsafe_base_url_path() -> None:
    with pytest.raises(ValueError, match="unsafe provider base_url"):
        OpenAICompatibleProvider(
            {
                "base_url": "https://api.example.com/v1/../admin",
                "model": "free-model",
            }
        )


def test_remote_planner_rejects_non_dedicated_api_key_environment_variable() -> None:
    with pytest.raises(ValueError, match="dedicated"):
        OpenAICompatibleProvider(
            {
                "base_url": "https://api.example.com/v1",
                "model": "free-model",
                "api_key_env": "GITHUB_TOKEN",
            }
        )


def test_planner_rejects_unavailable_tools() -> None:
    payload = _valid_payload()
    payload["actions"][0]["tool"] = "delete_file"

    with pytest.raises(ValueError, match="unavailable tool"):
        _planner(payload).plan(_valid_context())


def test_planner_rejects_fabricated_memory_and_world_fact_references() -> None:
    payload = _valid_payload()
    payload["memory_ids"] = ["memory-not-in-context"]

    with pytest.raises(ValueError, match="unavailable memory IDs"):
        _planner(payload).plan(_valid_context())

    payload = _valid_payload()
    payload["world_fact_ids"] = ["fact-not-in-context"]

    with pytest.raises(ValueError, match="unavailable world fact IDs"):
        _planner(payload).plan(_valid_context())
