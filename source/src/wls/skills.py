from __future__ import annotations

from collections import defaultdict
from typing import Any
import json

from .db import Database
from .evidence import EvidenceLedger
from .schemas import CandidateStatus, RiskLevel, SkillDefinition, digest_json, utc_now
from .text import tokens


_PARAMETERIZED_SKILL_TOOLS = frozenset({"list_directory"})
_INPUT_TYPES = frozenset({"string", "integer", "number", "boolean"})


def validate_skill_input_schema(schema: dict[str, Any]) -> None:
    """Validate the deliberately small, non-executable task-input schema subset."""
    if not isinstance(schema, dict) or set(schema) != {
        "type", "properties", "required", "additionalProperties"
    }:
        raise ValueError("input_schema must declare type, properties, required, and additionalProperties")
    if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        raise ValueError("input_schema must be a closed object schema")
    properties = schema.get("properties")
    required = schema.get("required")
    if not isinstance(properties, dict) or not properties:
        raise ValueError("input_schema properties must be a non-empty object")
    if (
        not isinstance(required, list)
        or not all(isinstance(item, str) for item in required)
        or len(required) != len(set(required))
    ):
        raise ValueError("input_schema required must be a unique list of strings")
    if not set(required).issubset(properties):
        raise ValueError("input_schema required references an undeclared property")
    for name, spec in properties.items():
        if not isinstance(name, str) or not name or not isinstance(spec, dict):
            raise ValueError("input_schema property names and definitions must be valid")
        allowed = {"type", "minLength", "maxLength", "minimum", "maximum", "enum"}
        if set(spec) - allowed or spec.get("type") not in _INPUT_TYPES:
            raise ValueError(f"unsupported input property definition: {name}")
        if "minLength" in spec and (spec["type"] != "string" or type(spec["minLength"]) is not int or spec["minLength"] < 0):
            raise ValueError(f"invalid minLength for input: {name}")
        if "maxLength" in spec and (spec["type"] != "string" or type(spec["maxLength"]) is not int or spec["maxLength"] < 1):
            raise ValueError(f"invalid maxLength for input: {name}")
        if "minimum" in spec and (spec["type"] not in {"integer", "number"} or type(spec["minimum"]) not in {int, float}):
            raise ValueError(f"invalid minimum for input: {name}")
        if "maximum" in spec and (spec["type"] not in {"integer", "number"} or type(spec["maximum"]) not in {int, float}):
            raise ValueError(f"invalid maximum for input: {name}")
        if "enum" in spec and (not isinstance(spec["enum"], list) or not spec["enum"]):
            raise ValueError(f"invalid enum for input: {name}")


def validate_task_inputs(schema: dict[str, Any], inputs: dict[str, Any]) -> None:
    validate_skill_input_schema(schema)
    if not isinstance(inputs, dict):
        raise ValueError("task_inputs must be an object")
    properties = schema["properties"]
    unknown = set(inputs) - set(properties)
    missing = set(schema["required"]) - set(inputs)
    if unknown:
        raise ValueError(f"unexpected task_inputs: {sorted(unknown)}")
    if missing:
        raise ValueError(f"missing required task_inputs: {sorted(missing)}")
    for name, value in inputs.items():
        spec = properties[name]
        kind = spec["type"]
        valid = (
            isinstance(value, str) if kind == "string" else
            type(value) is int if kind == "integer" else
            type(value) in {int, float} if kind == "number" else
            type(value) is bool
        )
        if not valid:
            raise ValueError(f"task_input {name} must be {kind}")
        if kind == "string":
            if len(value) < spec.get("minLength", 0) or len(value) > spec.get("maxLength", 1000000):
                raise ValueError(f"task_input {name} violates string length constraints")
        if kind in {"integer", "number"}:
            if "minimum" in spec and value < spec["minimum"]:
                raise ValueError(f"task_input {name} is below minimum")
            if "maximum" in spec and value > spec["maximum"]:
                raise ValueError(f"task_input {name} exceeds maximum")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError(f"task_input {name} is not an allowed value")


def bind_skill_step_arguments(
    step: dict[str, Any],
    input_schema: dict[str, Any],
    task_inputs: dict[str, Any],
) -> dict[str, Any]:
    """Bind declared top-level argument slots; never interpolate arbitrary text."""
    arguments = step.get("arguments", {})
    bindings = step.get("argument_bindings", {})
    if not isinstance(arguments, dict) or not isinstance(bindings, dict):
        raise ValueError("skill arguments and argument_bindings must be objects")
    if not input_schema:
        if bindings or task_inputs:
            raise ValueError("task inputs supplied to a skill without an input schema")
        return dict(arguments)
    validate_task_inputs(input_schema, task_inputs)
    if not bindings:
        raise ValueError("parameterized skill step requires argument_bindings")
    properties = input_schema["properties"]
    if not all(
        isinstance(argument_name, str) and argument_name
        and isinstance(input_name, str) and input_name in properties
        for argument_name, input_name in bindings.items()
    ):
        raise ValueError("argument_bindings contains an undeclared input or invalid argument")
    if set(bindings.values()) != set(properties):
        raise ValueError("argument_bindings must consume every declared input exactly once")
    if len(set(bindings.values())) != len(bindings):
        raise ValueError("argument_bindings cannot bind one input more than once")
    resolved = dict(arguments)
    for argument_name, input_name in bindings.items():
        if (
            not isinstance(argument_name, str) or not argument_name
            or not isinstance(input_name, str) or input_name not in properties
        ):
            raise ValueError("argument_bindings contains an undeclared input or invalid argument")
        resolved[argument_name] = task_inputs[input_name]
    return resolved


class SkillLibrary:
    """Versioned declarative skills. Skills cannot contain arbitrary Python code."""

    def __init__(self, db: Database, ledger: EvidenceLedger):
        self.db = db
        self.ledger = ledger

    def add(self, skill: SkillDefinition) -> str:
        self.validate_definition(skill)
        with self.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO skills(
                    skill_id,name,version,definition_json,status,success_rate,use_count,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    skill.skill_id,
                    skill.name,
                    skill.version,
                    json.dumps(skill.to_dict(), ensure_ascii=False, sort_keys=True),
                    skill.status.value,
                    skill.success_rate,
                    skill.use_count,
                    skill.created_at,
                    utc_now(),
                ),
            )
            self.ledger.append(
                "skill_created",
                {
                    "skill_id": skill.skill_id,
                    "name": skill.name,
                    "version": skill.version,
                    "status": skill.status.value,
                },
                connection,
            )
        return skill.skill_id

    def validate_definition(self, skill: SkillDefinition) -> None:
        if not skill.steps:
            raise ValueError("skill requires at least one step")
        if len(skill.steps) > 20:
            raise ValueError("skill exceeds 20 steps")
        parameterized_steps = [
            step for step in skill.steps
            if isinstance(step, dict) and step.get("input_schema")
        ]
        if parameterized_steps:
            if len(skill.steps) != 1 or len(parameterized_steps) != 1:
                raise ValueError("parameterized skills are restricted to one approved read-only step")
            validate_skill_input_schema(parameterized_steps[0]["input_schema"])
            if skill.risk != RiskLevel.READ:
                raise ValueError("parameterized skills must remain READ risk")
            if parameterized_steps[0].get("tool") not in _PARAMETERIZED_SKILL_TOOLS:
                raise ValueError("parameterized skills are restricted to one approved read-only tool")
        for index, step in enumerate(skill.steps):
            if not isinstance(step, dict) or not isinstance(step.get("tool"), str):
                raise ValueError(f"invalid skill step {index}")
            if not isinstance(step.get("arguments", {}), dict):
                raise ValueError(f"invalid skill arguments {index}")
            if step["tool"] in {"delete_file", "publish_external"}:
                raise ValueError(
                    "irreversible tools cannot be embedded in learned skills"
                )
            bindings = step.get("argument_bindings", {})
            if not isinstance(bindings, dict):
                raise ValueError("argument_bindings must be an object")
            input_schema = step.get("input_schema", {})
            if input_schema:
                if not bindings:
                    raise ValueError("parameterized skill steps require argument_bindings")
                if not all(
                    isinstance(argument_name, str) and argument_name
                    and isinstance(input_name, str)
                    for argument_name, input_name in bindings.items()
                ):
                    raise ValueError("argument_bindings must map string argument names to string input names")
                if set(bindings.values()) != set(input_schema["properties"]):
                    raise ValueError("argument_bindings must cover every declared input")
                if step["tool"] == "list_directory":
                    if set(bindings) != {"path"} or set(step.get("arguments", {})) - {"limit"}:
                        raise ValueError("list_directory parameter binding may only supply path and bounded limit")
                    limit = step.get("arguments", {}).get("limit", 200)
                    if type(limit) is not int or not 1 <= limit <= 1000:
                        raise ValueError("parameterized list_directory limit must be between 1 and 1000")
            elif bindings:
                raise ValueError("argument_bindings require a step input_schema")

    def active(self) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            "SELECT * FROM skills WHERE status IN (?,?) ORDER BY name,version DESC",
            (CandidateStatus.APPROVED.value, CandidateStatus.PROMOTED.value),
        )
        return [json.loads(row["definition_json"]) for row in rows]

    def match(self, text: str, limit: int = 5) -> list[dict[str, Any]]:
        tokens = self._tokens(text)
        scored = []
        for skill in self.active():
            trigger = set(skill.get("trigger_terms", []))
            overlap = len(tokens & trigger) / max(1, len(trigger))
            score = 0.7 * overlap + 0.3 * float(skill.get("success_rate", 0.0))
            if score > 0:
                scored.append((score, skill))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [{**skill, "match_score": score} for score, skill in scored[:limit]]

    def transition(
        self,
        skill_id: str,
        target: CandidateStatus,
        evidence: dict[str, Any],
        human_approved: bool = False,
    ) -> None:
        row = self.db.query_one("SELECT * FROM skills WHERE skill_id=?", (skill_id,))
        if row is None:
            raise KeyError(skill_id)
        current = CandidateStatus(row["status"])
        allowed = {
            CandidateStatus.PROPOSED: {
                CandidateStatus.SANDBOXED,
                CandidateStatus.REJECTED,
            },
            CandidateStatus.SANDBOXED: {
                CandidateStatus.VALIDATED,
                CandidateStatus.REJECTED,
            },
            CandidateStatus.VALIDATED: {
                CandidateStatus.APPROVED,
                CandidateStatus.REJECTED,
            },
            CandidateStatus.APPROVED: {
                CandidateStatus.PROMOTED,
                CandidateStatus.REJECTED,
            },
            CandidateStatus.PROMOTED: {CandidateStatus.ROLLED_BACK},
        }
        if target not in allowed.get(current, set()):
            raise ValueError(
                f"invalid skill transition: {current.value}->{target.value}"
            )
        if (
            target
            in {
                CandidateStatus.APPROVED,
                CandidateStatus.PROMOTED,
                CandidateStatus.ROLLED_BACK,
            }
            and not human_approved
        ):
            raise PermissionError(f"{target.value} requires human approval")
        self._verify_machine_transition(skill_id, target, evidence)
        definition = json.loads(row["definition_json"])
        definition["status"] = target.value
        definition.setdefault("transition_evidence", []).append(
            {"target": target.value, "evidence": evidence, "at": utc_now()}
        )
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE skills SET status=?,definition_json=?,updated_at=? WHERE skill_id=?",
                (
                    target.value,
                    json.dumps(definition, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                    skill_id,
                ),
            )
            self.ledger.append(
                "skill_transition",
                {
                    "skill_id": skill_id,
                    "from": current.value,
                    "to": target.value,
                    "evidence": evidence,
                },
                connection,
            )


    def _verify_machine_transition(
        self, skill_id: str, target: CandidateStatus, evidence: dict[str, Any]
    ) -> None:
        if target not in {CandidateStatus.SANDBOXED, CandidateStatus.VALIDATED}:
            return
        experiment_id = str(evidence.get("experiment_id", ""))
        if not experiment_id:
            raise ValueError(f"{target.value} requires a persisted skill experiment")
        row = self.db.query_one(
            "SELECT * FROM skill_experiments WHERE experiment_id=? AND skill_id=?",
            (experiment_id, skill_id),
        )
        if row is None:
            raise ValueError("skill experiment evidence does not exist")
        if target == CandidateStatus.SANDBOXED:
            manifest = json.loads(row["manifest_json"])
            if evidence.get("manifest_sha256") != digest_json(manifest):
                raise ValueError("skill manifest digest mismatch")
            if row["status"] != "RUNNING":
                raise ValueError("skill sandbox requires a running experiment")
            return
        if row["status"] != "PASSED" or not row["result_json"]:
            raise ValueError("skill validation requires a passed experiment")
        result = json.loads(row["result_json"])
        if evidence.get("result_sha256") != digest_json(result):
            raise ValueError("skill result digest mismatch")
        if not result.get("passed") or int(result.get("regressions", 1)) != 0:
            raise ValueError("skill experiment did not pass without regressions")
        if int(result.get("passed_cases", 0)) < int(result.get("candidate_cases", 1)):
            raise ValueError("not all skill cases passed")

    def record_use(self, skill_id: str, success: bool) -> None:
        row = self.db.query_one("SELECT * FROM skills WHERE skill_id=?", (skill_id,))
        if row is None:
            raise KeyError(skill_id)
        definition = json.loads(row["definition_json"])
        old_count = int(row["use_count"])
        old_rate = float(row["success_rate"])
        new_count = old_count + 1
        new_rate = (old_rate * old_count + int(success)) / new_count
        definition["use_count"] = new_count
        definition["success_rate"] = new_rate
        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE skills SET definition_json=?,success_rate=?,use_count=?,updated_at=? WHERE skill_id=?",
                (
                    json.dumps(definition, ensure_ascii=False, sort_keys=True),
                    new_rate,
                    new_count,
                    utc_now(),
                    skill_id,
                ),
            )
            self.ledger.append(
                "skill_outcome",
                {"skill_id": skill_id, "success": success, "success_rate": new_rate},
                connection,
            )

    @staticmethod
    def _infer_directory_parameter_step(
        groups: list[list[Any]], minimum_repeats: int
    ) -> list[dict[str, Any]] | None:
        """Infer only a path slot from repeated, single-step READ directory actions."""
        if len(groups) < minimum_repeats or any(len(group) != 1 for group in groups):
            return None
        rows = [group[0] for group in groups]
        if any(
            str(row["tool"]) != "list_directory" or str(row["risk"]) != RiskLevel.READ.value
            for row in rows
        ):
            return None
        purposes = {str(row["purpose"]).strip() for row in rows}
        if len(purposes) != 1 or not next(iter(purposes), ""):
            return None
        try:
            argument_sets = [json.loads(row["arguments_json"]) for row in rows]
        except (TypeError, json.JSONDecodeError):
            return None
        if any(not isinstance(arguments, dict) or "path" not in arguments for arguments in argument_sets):
            return None
        if any(set(arguments) != set(argument_sets[0]) for arguments in argument_sets):
            return None
        paths = [arguments.get("path") for arguments in argument_sets]
        if (
            not all(isinstance(path, str) and path.strip() for path in paths)
            or len(set(paths)) < minimum_repeats
        ):
            return None
        common = {
            key: value for key, value in argument_sets[0].items() if key != "path"
        }
        if any(
            digest_json({key: value for key, value in arguments.items() if key != "path"})
            != digest_json(common)
            for arguments in argument_sets[1:]
        ):
            return None
        if set(common) - {"limit"}:
            return None
        limit = common.get("limit", 200)
        if type(limit) is not int or not 1 <= limit <= 1000:
            return None
        return [
            {
                "tool": "list_directory",
                "arguments": common,
                "argument_bindings": {"path": "directory"},
                "input_schema": {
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
                },
                "purpose": next(iter(purposes)),
            }
        ]

    def propose_from_action_sequences(self, minimum_repeats: int = 3) -> list[str]:
        rows = self.db.query_all(
            """
            SELECT plan_id,tool,arguments_json,purpose,risk,status,action_id
            FROM actions WHERE status='SUCCEEDED' ORDER BY plan_id,rowid
            """
        )
        plans: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            plans[str(row["plan_id"])].append(row)
        signatures: dict[str, list[list[Any]]] = defaultdict(list)
        for actions in plans.values():
            signature = "|".join(str(row["tool"]) for row in actions)
            signatures[signature].append(actions)
        created: list[str] = []
        existing_names = {
            str(row["name"]) for row in self.db.query_all("SELECT name FROM skills")
        }
        for signature, groups in signatures.items():
            if len(groups) < minimum_repeats:
                continue
            first = groups[0]
            steps = self._infer_directory_parameter_step(groups, minimum_repeats)
            parameterized = bool(steps and steps[0].get("input_schema"))
            name = "learned_" + "_then_".join(signature.split("|"))[:80]
            if parameterized:
                name += "_by_directory"
            if name in existing_names:
                continue
            if steps is None:
                steps = [
                    {
                        "tool": row["tool"],
                        "arguments": json.loads(row["arguments_json"]),
                        "purpose": row["purpose"],
                    }
                    for row in first
                ]
            triggers = sorted(
                self._tokens(" ".join(str(row["purpose"]) for row in first))
            )[:20]
            source_ids = [str(row["action_id"]) for group in groups for row in group]
            skill = SkillDefinition(
                name=name,
                description=(
                    f"Induced one directory input from {len(groups)} distinct successful "
                    "read-only instances."
                    if parameterized
                    else f"Learned from {len(groups)} repeated successful action sequences."
                ),
                trigger_terms=triggers,
                steps=steps,
                risk=RiskLevel.READ
                if parameterized or all(row["risk"] == "READ" for row in first)
                else RiskLevel.REVERSIBLE_WRITE,
                status=CandidateStatus.PROPOSED,
                source_episode_ids=source_ids,
            )
            created.append(self.add(skill))
        return created

    @staticmethod
    def _tokens(text: str) -> set[str]:
        return tokens(text)
