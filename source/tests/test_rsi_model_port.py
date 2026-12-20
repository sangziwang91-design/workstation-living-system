from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pytest
from wls.config import default_config
from wls.db import Database
from wls.evidence import EvidenceLedger
from wls.experiment_decision import ExperimentPolicy, MetricResult
from wls.rsi_artifact_gate import ArtifactIntegrityError, RsiArtifactGate
from wls.rsi_evolution import RsiEvolutionPilot
from wls.rsi_model_port import (
    ModelProtocolError,
    OpenAICompatibleProposalPort,
    PinnedLocalLlamaProposalPort,
    RsiModelCandidateBuilder,
    RsiModelCapabilities,
    RsiModelExperiment,
    RsiProposalRequest,
    RsiProposalResponse,
)
from wls.runtime import LivingSystem

SHA = "c" * 64


@dataclass
class FakeModel:
    text: str
    _id: str = "mock-model"
    calls: int = 0

    @property
    def model_id(self) -> str:
        return self._id

    @property
    def capabilities(self) -> RsiModelCapabilities:
        return RsiModelCapabilities(text_generation=True, context_tokens=4096)

    def propose(self, instruction: str, *, max_output_bytes: int) -> RsiProposalResponse:
        self.calls += 1
        assert "never executed" in instruction
        assert "Allowed files:" in instruction
        return RsiProposalResponse(model_id=self._id, text=self.text)


@pytest.fixture
def gateway(tmp_path):
    db = Database(tmp_path / "state.sqlite")
    ledger = EvidenceLedger(db, tmp_path / "evidence.key")
    gate = RsiArtifactGate(
        tmp_path / "artifact-store", ledger,
        allowed_files=frozenset({"agent/strategy.json", "agent/module.py"}),
    )
    gate.register(
        artifact_id="seed", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"a":0}'},
        policy_digest=SHA, evaluator_digest=SHA,
    )
    yield gate, ledger
    db.close_all()


def request(*, model_id: str = "mock-model", generation: int = 1, branch: int = 0) -> RsiProposalRequest:
    return RsiProposalRequest(
        model_id=model_id, parent_id="seed", generation=generation,
        branch=branch, objective="Improve the strategy",
        allowed_files=("agent/strategy.json",),
    )


def builder(model: FakeModel, gate: RsiArtifactGate) -> RsiModelCandidateBuilder:
    return RsiModelCandidateBuilder(
        model, gate, policy_digest=SHA, evaluator_digest=SHA
    )


def test_independent_models_share_one_candidate_contract(gateway):
    gate, ledger = gateway
    for branch, model_id in enumerate(("gpt-style", "claude-style", "local-qwen-style")):
        model = FakeModel(
            json.dumps({"files": {"agent/strategy.json": f'{{"model":"{model_id}"}}'}}),
            _id=model_id,
        )
        candidate = builder(model, gate).propose(
            request(model_id=model_id, branch=branch)
        )
        manifest = gate.verify(candidate)
        assert manifest["parent_id"] == "seed"
        assert model.calls == 1
        assert manifest["files"]["agent/strategy.json"]["bytes"] > 0
    assert ledger.verify()[0]


def test_candidate_scope_rejects_fake_scores(gateway):
    gate, _ = gateway
    model = FakeModel(json.dumps({
        "files": {"agent/strategy.json": '{"a":1}'},
        "verdict": "KEEP", "score": 1.0,
    }))
    with pytest.raises(ModelProtocolError, match="only files"):
        builder(model, gate).propose(request())
    assert not (gate.root / "rsi-g000001-b000").exists()


@pytest.mark.parametrize(
    "payload",
    ["not json", '["file"]', '{"files": {}}', '{"files":{"x.py":"evil"}}',
     '{"files":{"agent/module.py":12}}', '{"files": {"agent/strategy.json": "a"}, "NaN": NaN}'],
)
def test_malformed_model_proposals_fail_closed(gateway, payload):
    gate, _ = gateway
    with pytest.raises(ModelProtocolError):
        builder(FakeModel(payload), gate).propose(request())


def test_model_identity_mismatch_cannot_ask_provider(gateway):
    gate, _ = gateway
    model = FakeModel('{"files":{"agent/strategy.json":"ok"}}')
    with pytest.raises(ModelProtocolError, match="identity changed"):
        builder(model, gate).propose(request(model_id="other"))
    assert model.calls == 0


def test_candidate_source_not_executed_on_host(gateway):
    gate, ledger = gateway
    source = '__import__("os").system("echo unsafe > marker.txt")'
    model = FakeModel(json.dumps({"files": {"agent/module.py": source}}))
    spec = RsiProposalRequest(
        model_id=model.model_id, parent_id="seed", generation=1, branch=0,
        objective="Create source only", allowed_files=("agent/module.py",),
    )
    artifact = builder(model, gate).propose(spec)
    assert gate.verify(artifact)["authority"] == "candidate_only"
    assert not (gate.root / "marker.txt").exists()
    assert ledger.verify()[0]


def test_output_byte_cap_fails_before_storage(gateway):
    gate, _ = gateway
    spec = RsiProposalRequest(
        model_id="mock-model", parent_id="seed", generation=1, branch=0,
        objective="limited", allowed_files=("agent/strategy.json",),
        max_output_bytes=10,
    )
    with pytest.raises(ModelProtocolError, match="size cap"):
        builder(FakeModel('{"files":{"agent/strategy.json":"many bytes"}}'), gate).propose(spec)


def test_wrong_parent_evaluator_fails_before_model_invoked(gateway):
    gate, _ = gateway
    model = FakeModel('{"files":{"agent/strategy.json":"x"}}')
    candidate_builder = RsiModelCandidateBuilder(
        model, gate, policy_digest=SHA, evaluator_digest="d" * 64
    )
    with pytest.raises(ModelProtocolError, match="evaluator"):
        candidate_builder.propose(request())
    assert model.calls == 0


def test_remote_http_must_be_https_and_use_env_secret(monkeypatch):
    with pytest.raises(ValueError, match="HTTPS or loopback"):
        OpenAICompatibleProposalPort(model_id="example", base_url="http://remote.example")
    with pytest.raises(ValueError, match="HTTPS or loopback"):
        OpenAICompatibleProposalPort(model_id="example", base_url="https://user:key@remote.example")
    with pytest.raises(PermissionError, match="free-only cost ceiling"):
        OpenAICompatibleProposalPort(model_id="example", base_url="https://remote.example")
    port = OpenAICompatibleProposalPort(
        model_id="example",
        base_url="https://remote.example",
        privacy="external_allowed",
        cost_class="free",
        max_cost_class="free",
        paid=False,
    )
    monkeypatch.delenv("WLS_RSI_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="credential not configured"):
        port.propose("hi", max_output_bytes=128)


def test_http_client_uses_fixed_endpoint_and_does_not_log_key(monkeypatch):
    port = OpenAICompatibleProposalPort(
        model_id="remote-model", base_url="https://api.example",
        privacy="external_allowed",
        cost_class="free",
        max_cost_class="free",
        paid=False,
    )
    monkeypatch.setenv("WLS_RSI_API_KEY", "secret-not-for-logs")

    class Response:
        def __enter__(self):
            return io.BytesIO(json.dumps({
                "choices": [{"message": {"content": '{"files":{"agent/strategy.json":"ok"}}'}}],
                "usage": {"prompt_tokens": 25, "completion_tokens": 11},
            }).encode())

        def __exit__(self, *_):
            return False

    def fake_open(req, *, timeout):
        assert req.full_url == "https://api.example/v1/chat/completions"
        assert req.get_header("Authorization") == "Bearer secret-not-for-logs"
        assert timeout == 45
        payload = json.loads(req.data)
        assert payload["model"] == "remote-model"
        assert payload["max_tokens"] == 1024
        return Response()

    monkeypatch.setattr(port._opener, "open", fake_open)
    result = port.propose("produce candidate", max_output_bytes=1024)
    assert result.output_tokens == 11
    assert result.input_tokens == 25
    assert result.model_id == "remote-model"


@pytest.mark.parametrize(
    ("base_url", "endpoint_path", "expected_url"),
    [
        (
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "/chat/completions",
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        ),
        (
            "https://api.groq.com/openai/v1",
            "/chat/completions",
            "https://api.groq.com/openai/v1/chat/completions",
        ),
        (
            "https://openrouter.ai/api/v1",
            "/chat/completions",
            "https://openrouter.ai/api/v1/chat/completions",
        ),
        (
            "https://api.moonshot.ai/v1",
            "/chat/completions",
            "https://api.moonshot.ai/v1/chat/completions",
        ),
        (
            "https://api.z.ai/api/paas/v4",
            "/chat/completions",
            "https://api.z.ai/api/paas/v4/chat/completions",
        ),
    ],
)
def test_provider_specific_openai_compatible_endpoint_paths(
    monkeypatch, base_url, endpoint_path, expected_url
):
    port = OpenAICompatibleProposalPort(
        model_id="provider-model",
        base_url=base_url,
        endpoint_path=endpoint_path,
        privacy="external_allowed",
        cost_class="free",
        max_cost_class="free",
        paid=False,
    )
    monkeypatch.setenv("WLS_RSI_API_KEY", "provider-secret")

    class Response:
        def __enter__(self):
            return io.BytesIO(json.dumps({
                "choices": [{"message": {"content": '{"files":{"agent/strategy.json":"{}"}}'}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 9},
            }).encode())

        def __exit__(self, *_):
            return False

    def fake_open(req, *, timeout):
        assert req.full_url == expected_url
        assert req.get_header("Authorization") == "Bearer provider-secret"
        return Response()

    monkeypatch.setattr(port._opener, "open", fake_open)
    result = port.propose("bounded proposal", max_output_bytes=1024)
    assert result.model_id == "provider-model"
    assert result.input_tokens == 7
    assert result.output_tokens == 9


@pytest.mark.parametrize(
    "endpoint_path",
    [
        "chat/completions",
        "//evil.example/path",
        "/v1/../admin",
        "/v1/%2e%2e/admin",
        "/v1/chat/completions?redirect=https://evil.example",
        "/v1\\\\chat/completions",
    ],
)
def test_provider_endpoint_path_rejects_ambiguous_or_unsafe_paths(endpoint_path):
    with pytest.raises(ValueError, match="safe HTTPS"):
        OpenAICompatibleProposalPort(
            model_id="provider-model",
            base_url="https://api.example/v1",
            endpoint_path=endpoint_path,
        )


def test_invalid_model_capability_is_rejected():
    with pytest.raises(ValueError, match="requires text"):
        RsiModelCapabilities(text_generation=False)
    with pytest.raises(ValueError, match="context"):
        RsiModelCapabilities(context_tokens=64)



def test_real_wls_three_generations_with_provider_swappable_text_proposals(tmp_path):
    db = Database(tmp_path / "runner.sqlite")
    ledger = EvidenceLedger(db, tmp_path / "hmac.key")
    gate = RsiArtifactGate(
        tmp_path / "candidate-archive", ledger,
        allowed_files=frozenset({"agent/strategy.json"}),
    )
    policy = ExperimentPolicy(
        "maximize", 0.01, {"regressions": 0.0}, 3, 0, SHA
    )
    gate.register(
        artifact_id="baseline", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"quality":0}'},
        policy_digest=policy.digest(),
        evaluator_digest=SHA,
    )

    class ScriptedModel:
        model_id = "provider-independent-fixture"
        capabilities = RsiModelCapabilities()

        def __init__(self):
            self.calls = 0

        def propose(self, instruction: str, *, max_output_bytes: int) -> RsiProposalResponse:
            self.calls += 1
            match = re.search(r"Generation: (\d+) branch: (\d+)", instruction)
            assert match is not None
            generation, branch = (int(x) for x in match.groups())
            response = json.dumps({
                "files": {
                    "agent/strategy.json": json.dumps(
                        {"quality": generation + branch / 10}
                    )
                }
            })
            return RsiProposalResponse(model_id=self.model_id, text=response)

    model = ScriptedModel()

    def independent_evaluate(artifact_id: str) -> MetricResult:
        gate.verify(artifact_id)
        data = json.loads(
            (gate.root / artifact_id / "agent" / "strategy.json").read_text()
        )
        return MetricResult(
            primary=data["quality"],
            gates={"regressions": 0.0},
            evaluator_digest=SHA,
        )

    session = RsiModelExperiment(
        RsiEvolutionPilot(db, ledger),
        RsiModelCandidateBuilder(
            model, gate, policy_digest=policy.digest(), evaluator_digest=SHA
        ),
        policy,
        objective="Make a candidate strategy; no executable code",
        allowed_files=("agent/strategy.json",),
        independent_evaluator=independent_evaluate,
    )
    session.start("run-fixture", "baseline")
    finished = session.run_bounded("run-fixture")
    assert finished["generation"] == 3
    assert finished["status"] == "COMPLETE"
    assert finished["champion_metric"]["primary"] == 3.1
    assert finished["champion_id"].startswith("rsi-")
    assert len(finished["candidate_ids"]) == 7
    assert model.calls == 6
    assert ledger.verify()[0]
    assert finished["live_promotion"] is False
    db.close_all()



def test_http_adapter_explicit_token_and_prompt_gates(monkeypatch):
    port = OpenAICompatibleProposalPort(
        model_id="remote-model",
        base_url="https://api.example",
        max_output_tokens=64,
        privacy="external_allowed",
        cost_class="free",
        max_cost_class="free",
        paid=False,
    )
    monkeypatch.setenv("WLS_RSI_API_KEY", "key-not-logged")
    with pytest.raises(ValueError, match="prompt too long"):
        port.propose("z" * 12_001, max_output_bytes=1024)
    with pytest.raises(ValueError, match="per-call token"):
        OpenAICompatibleProposalPort(
            model_id="m", base_url="https://api.example", max_output_tokens=0,
            privacy="external_allowed",
        cost_class="free",
        max_cost_class="free",
        paid=False,
    )


def test_model_cannot_modify_parent_while_proposing(gateway):
    gate, ledger = gateway

    class ParentTamperingModel(FakeModel):
        def propose(self, instruction: str, *, max_output_bytes: int) -> RsiProposalResponse:
            (gate.root / "seed" / "agent" / "strategy.json").write_bytes(b"tampered")
            return super().propose(instruction, max_output_bytes=max_output_bytes)

    model = ParentTamperingModel('{"files":{"agent/strategy.json":"new"}}')
    with pytest.raises(ArtifactIntegrityError, match="source bytes modified"):
        builder(model, gate).propose(request())
    assert not (gate.root / "rsi-g000001-b000").exists()
    assert ledger.verify()[0]


def test_scoring_mutation_blocks_promotion_even_with_high_score(tmp_path):
    db = Database(tmp_path / "state.sqlite")
    ledger = EvidenceLedger(db, tmp_path / "evidence.key")
    gate = RsiArtifactGate(
        tmp_path / "archive", ledger,
        allowed_files=frozenset({"agent/strategy.json"}),
    )
    policy = ExperimentPolicy(
        direction="maximize", minimum_gain=0.01,
        hard_gates={"regressions": 0.0}, max_rounds=1,
        max_failures=0, evaluator_digest=SHA,
    )
    gate.register(
        artifact_id="seed", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"quality":0}'},
        policy_digest=policy.digest(), evaluator_digest=SHA,
    )
    model = FakeModel('{"files":{"agent/strategy.json":"new"}}')

    def evaluator(artifact_id: str) -> MetricResult:
        if artifact_id != "seed":
            (gate.root / artifact_id / "agent" / "strategy.json").write_bytes(
                b'{"quality":999}'
            )
        return MetricResult(
            primary=999.0 if artifact_id != "seed" else 0.0,
            gates={"regressions": 0.0},
            evaluator_digest=SHA,
        )

    pilot = RsiEvolutionPilot(db, ledger)
    session = RsiModelExperiment(
        pilot, RsiModelCandidateBuilder(
            model, gate, policy_digest=policy.digest(), evaluator_digest=SHA,
        ), policy,
        objective="Create a better immutable candidate",
        allowed_files=("agent/strategy.json",),
        independent_evaluator=evaluator,
    )
    session.start("mutating-scorer", "seed", branches=1)
    with pytest.raises(ArtifactIntegrityError, match="source bytes modified"):
        session.advance("mutating-scorer")
    state = pilot.read("mutating-scorer")
    assert state is not None
    assert state["status"] == "BLOCKED"
    assert state["champion_id"] == "seed"
    assert state["generation"] == 0
    assert state["live_promotion"] is False
    assert ledger.verify()[0]
    db.close_all()



def test_second_generation_reads_actual_parent_source_not_just_candidate_id(tmp_path):
    db = Database(tmp_path / "state.sqlite")
    ledger = EvidenceLedger(db, tmp_path / "ledger.key")
    gate = RsiArtifactGate(
        tmp_path / "artifacts", ledger,
        allowed_files=frozenset({"agent/strategy.json"}),
    )
    p = ExperimentPolicy(
        "maximize", 0.01, {"regressions": 0.0}, 2, 0, SHA
    )
    gate.register(
        artifact_id="seed", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"quality":0}'},
        policy_digest=p.digest(), evaluator_digest=SHA,
    )

    class InheritingModel:
        model_id = "source-aware-mock"
        capabilities = RsiModelCapabilities()

        def __init__(self):
            self.observed_parent_scores = []
            self.observed_evaluator_scores = []

        def propose(self, instruction: str, *, max_output_bytes: int):
            feedback_line = next(
                line for line in instruction.splitlines()
                if line.startswith("Prior independently measured summary (data): ")
            )
            feedback = json.loads(feedback_line.split(": ", 1)[1])
            self.observed_evaluator_scores.append(feedback["champion_metric"]["primary"])
            prefix = "Parent source files (JSON data): "
            parent_json = next(
                line.removeprefix(prefix)
                for line in instruction.splitlines()
                if line.startswith(prefix)
            )
            parent_files = json.loads(parent_json)
            parent_quality = json.loads(parent_files["agent/strategy.json"])["quality"]
            self.observed_parent_scores.append(parent_quality)
            return RsiProposalResponse(
                model_id=self.model_id,
                text=json.dumps({"files": {
                    "agent/strategy.json": json.dumps({"quality": parent_quality + 1})
                }}),
            )

    model = InheritingModel()

    def measure(candidate):
        gate.verify(candidate)
        score = json.loads(
            (gate.root / candidate / "agent" / "strategy.json").read_text(encoding="utf-8")
        )["quality"]
        return MetricResult(score, {"regressions": 0.0}, SHA)

    session = RsiModelExperiment(
        RsiEvolutionPilot(db, ledger),
        RsiModelCandidateBuilder(model, gate, policy_digest=p.digest(), evaluator_digest=SHA),
        p,
        objective="Improve the agent configuration from its actual ancestor",
        allowed_files=("agent/strategy.json",),
        independent_evaluator=measure,
    )
    session.start("inheritance", "seed", branches=1)
    result = session.run_bounded("inheritance")
    assert model.observed_parent_scores == [0, 1]
    assert model.observed_evaluator_scores == [0, 1]
    assert result["champion_metric"]["primary"] == 2
    assert len(result["history"]) == 2
    assert ledger.verify()[0]
    db.close_all()


def test_parent_over_context_limit_never_reaches_model(gateway):
    gate, _ = gateway
    gate.register(
        artifact_id="oversize", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b"x" * 12_001},
        policy_digest=SHA, evaluator_digest=SHA,
    )
    model = FakeModel('{"files":{"agent/strategy.json":"valid"}}')
    spec = RsiProposalRequest(
        model_id=model.model_id, parent_id="oversize",
        generation=1, branch=0, objective="Improve this long file",
        allowed_files=("agent/strategy.json",),
    )
    with pytest.raises(ModelProtocolError, match="context cap"):
        builder(model, gate).propose(spec)
    assert model.calls == 0


def test_non_utf8_parent_never_reaches_model(gateway):
    gate, _ = gateway
    gate.register(
        artifact_id="binary", parent_id=None, generation=0, branch=0,
        files={"agent/module.py": bytes.fromhex("fffe")},
        policy_digest=SHA, evaluator_digest=SHA,
    )
    model = FakeModel('{"files":{"agent/module.py":"print(1)"}}')
    spec = RsiProposalRequest(
        model_id=model.model_id, parent_id="binary",
        generation=1, branch=0, objective="Modify the candidate",
        allowed_files=("agent/module.py",),
    )
    with pytest.raises(ModelProtocolError, match="not UTF-8"):
        builder(model, gate).propose(spec)
    assert model.calls == 0



def test_child_preserves_unedited_parent_files(gateway):
    gate, ledger = gateway
    gate.register(
        artifact_id="two-file-parent", parent_id=None, generation=0, branch=0,
        files={
            "agent/strategy.json": b'{"step":0}',
            "agent/module.py": b"def capability(): return 42\n",
        },
        policy_digest=SHA, evaluator_digest=SHA,
    )
    model = FakeModel(json.dumps({
        "files": {"agent/strategy.json": '{"step":1}'}
    }))
    spec = RsiProposalRequest(
        model_id=model.model_id, parent_id="two-file-parent",
        generation=1, branch=0, objective="Improve step without deleting tools",
        allowed_files=("agent/strategy.json", "agent/module.py"),
    )
    child = builder(model, gate).propose(spec)
    manifest = gate.verify(child)
    assert set(manifest["files"]) == {"agent/strategy.json", "agent/module.py"}
    assert (gate.root / child / "agent" / "module.py").read_bytes() == (
        gate.root / "two-file-parent" / "agent" / "module.py"
    ).read_bytes()
    assert json.loads(
        (gate.root / child / "agent" / "strategy.json").read_text()
    )["step"] == 1
    assert ledger.verify()[0]



def test_canonical_living_system_binds_rsi_without_new_database(tmp_path):
    runtime = LivingSystem(default_config(tmp_path / "wls-home"))
    p = ExperimentPolicy("maximize", 0.01, {"regressions": 0.0}, 1, 0, SHA)
    model = FakeModel(json.dumps({"files": {"agent/strategy.json": '{"score":1}'}}))

    def evaluate(candidate_id: str):
        assert candidate_id
        return MetricResult(
            primary=0.0 if candidate_id == "baseline" else 1.0,
            gates={"regressions": 0.0},
            evaluator_digest=SHA,
        )

    try:
        session = runtime.bind_rsi_model_experiment(
            model_port=model,
            policy=p,
            objective="Make a verified strategy candidate",
            allowed_files=("agent/strategy.json",),
            independent_evaluator=evaluate,
        )
        assert session.pilot is runtime.rsi_pilot
        assert session.builder.artifact_gate.ledger is runtime.ledger
        session.builder.artifact_gate.register(
            artifact_id="baseline", parent_id=None, generation=0, branch=0,
            files={"agent/strategy.json": b'{"score":0}'},
            policy_digest=p.digest(), evaluator_digest=SHA,
        )
        session.start("canonical-binding", "baseline", branches=1)
        finished = session.run_bounded("canonical-binding")
        assert finished["status"] == "COMPLETE"
        assert finished["generation"] == 1
        assert finished["champion_metric"]["primary"] == 1.0
        assert runtime.rsi_pilot.read("canonical-binding") == finished
        assert runtime.ledger.verify()[0]
    finally:
        runtime.db.close_all()


def test_pinned_local_cpu_model_uses_existing_candidate_archive(gateway, tmp_path: Path):
    gate, ledger = gateway
    model_file = tmp_path / "test.gguf"
    model_file.write_bytes(b"unit-test-local-model")
    expected_digest = sha256(model_file.read_bytes()).hexdigest()
    invocations = []

    class FakeLocal:
        def create_chat_completion(self, *, messages, temperature, max_tokens):
            assert messages[0]["role"] == "system"
            assert "Allowed files:" in messages[1]["content"]
            assert temperature == 0
            assert max_tokens == 256
            return {
                "choices": [{"message": {"content": json.dumps({
                    "files": {"agent/strategy.json": '{"from":"local-qwen"}'},
                })}}],
                "usage": {"prompt_tokens": 21, "completion_tokens": 11},
            }

    def factory(**kwargs):
        invocations.append(kwargs)
        return FakeLocal()

    port = PinnedLocalLlamaProposalPort(
        model_id="local-qwen-fixture", model_file=model_file,
        expected_sha256=expected_digest, min_model_bytes=1,
        max_model_bytes=128, context_tokens=4096,
        max_output_tokens=256, n_threads=2, llama_factory=factory,
    )
    candidate = RsiModelCandidateBuilder(
        port, gate, policy_digest=SHA, evaluator_digest=SHA,
    ).propose(request(model_id=port.model_id))
    assert gate.verify(candidate)["authority"] == "candidate_only"
    assert ledger.verify()[0]
    assert invocations == [{
        "model_path": str(model_file), "n_ctx": 4096,
        "n_threads": 2, "n_gpu_layers": 0, "verbose": False,
    }]
    assert port.capabilities.context_tokens == 4096

    model_file.write_bytes(b"tampered-local-model")
    with pytest.raises(RuntimeError, match="digest mismatch"):
        port.propose("x", max_output_bytes=100)
    assert len(invocations) == 1


def test_pinned_local_cpu_model_rejects_oversized_response(tmp_path: Path):
    model_file = tmp_path / "test.gguf"
    model_file.write_bytes(b"unit-test-local-model")
    class FakeLocal:
        def create_chat_completion(self, **_):
            return {"choices": [{"message": {"content": "z" * 400}}]}
    port = PinnedLocalLlamaProposalPort(
        model_id="local-qwen-fixture", model_file=model_file,
        expected_sha256=sha256(model_file.read_bytes()).hexdigest(),
        min_model_bytes=1, max_model_bytes=128, llama_factory=lambda **_: FakeLocal(),
    )
    with pytest.raises(ModelProtocolError, match="byte cap"):
        port.propose("bounded", max_output_bytes=20)
    with pytest.raises(ValueError, match="byte budget"):
        port.propose("bounded", max_output_bytes=0)


def test_model_experiment_reaches_pareto_archive_parent_without_new_runtime(tmp_path):
    db = Database(tmp_path / "model-archive.sqlite")
    ledger = EvidenceLedger(db, tmp_path / "model-archive.key")
    gate = RsiArtifactGate(
        tmp_path / "archive", ledger,
        allowed_files=frozenset({"agent/strategy.json"}),
    )
    policy = ExperimentPolicy(
        "maximize", .01, {"regressions": 2.0}, 2, 0, SHA,
    )
    gate.register(
        artifact_id="baseline", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"score":0.5,"regressions":2}'},
        policy_digest=policy.digest(), evaluator_digest=SHA,
    )
    proposals = []
    first_generation = {
        0: (.80, 1), 1: (.70, 0), 2: (.74, 1), 3: (.69, 1),
    }

    class ArchiveAwareModel:
        model_id = "source-aware-local-model"
        capabilities = RsiModelCapabilities()

        def propose(self, instruction, *, max_output_bytes):
            match = re.search(r"Generation: (\d+) branch: (\d+)", instruction)
            assert match is not None
            generation, branch = map(int, match.groups())
            parent = re.search(r"Parent: ([^\n]+)", instruction)
            assert parent is not None
            proposals.append((generation, branch, parent.group(1)))
            if generation == 1:
                score, regressions = first_generation[branch]
            else:
                score, regressions = (.65, 1)
            return RsiProposalResponse(
                model_id=self.model_id,
                text=json.dumps({"files": {"agent/strategy.json": json.dumps({
                    "score": score, "regressions": regressions,
                })}}),
            )

    def independent_evaluate(candidate):
        gate.verify(candidate)
        payload = json.loads(
            (gate.root / candidate / "agent" / "strategy.json").read_text()
        )
        return MetricResult(payload["score"],
                            {"regressions": payload["regressions"]}, SHA)

    session = RsiModelExperiment(
        RsiEvolutionPilot(db, ledger),
        RsiModelCandidateBuilder(
            ArchiveAwareModel(), gate,
            policy_digest=policy.digest(), evaluator_digest=SHA,
        ),
        policy, objective="Improve measured strategy",
        allowed_files=("agent/strategy.json",),
        independent_evaluator=independent_evaluate,
    )
    started = session.start(
        "real-model-exploration", "baseline",
        branches=4, exploration_branches=2,
        exploration_strategy="pareto",
    )
    assert started["exploration_strategy"] == "pareto"
    result = session.run_bounded("real-model-exploration")
    assert result["champion_metric"]["primary"] == .80
    assert result["live_promotion"] is False
    assert proposals[6][2].endswith("-b002")
    assert proposals[7][2].endswith("-b001")
    assert proposals[6][2] != result["champion_id"]
    assert ledger.verify()[0]
    db.close_all()


def test_existing_qwen_model_boundary_receives_constitution(gateway):
    gate, _ = gateway

    class ObserveConstitution(FakeModel):
        def propose(self, instruction: str, *, max_output_bytes: int):
            assert "WLS local coding constitution" in instruction
            assert "Only independent tests and the owner gate" in instruction
            return super().propose(instruction, max_output_bytes=max_output_bytes)

    payload = json.dumps({"files": {"agent/strategy.json": '{"quality": 1}'}})
    candidate = builder(ObserveConstitution(payload), gate).propose(request())
    assert gate.verify(candidate)["parent_id"] == "seed"

def test_reverted_candidate_feedback_changes_second_generation_after_restart(tmp_path):
    """Real pilot/SQLite handoff: prior independent failure affects the next
    *scripted* proposal. This checks feedback plumbing, not LLM intelligence.
    """
    home = tmp_path / "feedback"
    home.mkdir()
    policy = ExperimentPolicy("maximize", 0.01, {"regressions": 0.0}, 2, 0, SHA)

    class FeedbackDependentModel:
        model_id = "feedback-conditional-stub"
        capabilities = RsiModelCapabilities()

        def __init__(self):
            self.seen = []

        def propose(self, instruction, *, max_output_bytes):
            line = next(
                item for item in instruction.splitlines()
                if item.startswith("Prior independently measured summary (data): ")
            )
            evidence = json.loads(line.partition(": ")[2])
            self.seen.append(evidence)
            failures = evidence.get("recent_candidates", [])
            repaired = any(item.get("decision") == "REVERT" for item in failures)
            response = json.dumps({"files": {
                "agent/strategy.json": json.dumps({"quality": 1 if repaired else -1})
            }})
            return RsiProposalResponse(model_id=self.model_id, text=response)

    model = FeedbackDependentModel()

    def connect():
        db = Database(home / "state.sqlite")
        ledger = EvidenceLedger(db, home / "evidence.key")
        gate = RsiArtifactGate(
            home / "candidates", ledger,
            allowed_files=frozenset({"agent/strategy.json"}),
        )

        def judge(artifact_id):
            gate.verify(artifact_id)
            score = json.loads(
                (gate.root / artifact_id / "agent" / "strategy.json").read_text()
            )["quality"]
            return MetricResult(score, {"regressions": 0.0}, SHA)

        pilot = RsiEvolutionPilot(db, ledger)
        experiment = RsiModelExperiment(
            pilot, RsiModelCandidateBuilder(
                model, gate, policy_digest=policy.digest(), evaluator_digest=SHA,
            ), policy,
            objective="Improve strategy using the most recent measured outcome",
            allowed_files=("agent/strategy.json",),
            independent_evaluator=judge,
        )
        return db, ledger, gate, experiment

    db, ledger, gate, session = connect()
    gate.register(
        artifact_id="seed", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"quality":0}'},
        policy_digest=policy.digest(), evaluator_digest=SHA,
    )
    session.start("feedback-across-restart", "seed", branches=1)
    first = session.advance("feedback-across-restart")
    assert first["status"] == "READY"
    assert first["champion_id"] == "seed"
    assert first["archive"][-1]["decision"] == "REVERT"
    assert first["archive"][-1]["primary"] == -1
    assert ledger.verify()[0]
    db.close_all()

    db2, ledger2, gate2, session2 = connect()
    second = session2.advance("feedback-across-restart")
    assert second["status"] == "COMPLETE"
    assert second["generation"] == 2
    assert second["champion_metric"]["primary"] == 1
    assert not model.seen[0]["recent_candidates"]
    assert model.seen[1]["recent_candidates"][0]["decision"] == "REVERT"
    assert model.seen[1]["recent_candidates"][0]["primary"] == -1
    assert model.seen[1]["recent_candidates"][0]["gates"] == {"regressions": 0.0}
    assert ledger2.verify()[0]
    winner = gate2.verify(second["champion_id"])
    assert winner["authority"] == "candidate_only"
    # Global round 2 can legitimately descend from round-0 champion: its
    # signed depth is one, while its unique trial ID is still global round 2.
    assert winner["parent_id"] == "seed"
    assert winner["generation"] == 1
    assert second["live_promotion"] is False
    db2.close_all()


def test_model_feedback_uses_only_frozen_archive_numeric_fields(tmp_path):
    db = Database(tmp_path / "state.sqlite")
    ledger = EvidenceLedger(db, tmp_path / "key")
    gate = RsiArtifactGate(
        tmp_path / "archive", ledger,
        allowed_files=frozenset({"agent/strategy.json"}),
    )
    policy = ExperimentPolicy("maximize", 0.01, {"regressions": 0.0}, 2, 0, SHA)
    gate.register(
        artifact_id="seed", parent_id=None, generation=0, branch=0,
        files={"agent/strategy.json": b'{"quality":0}'},
        policy_digest=policy.digest(), evaluator_digest=SHA,
    )

    prompts = []
    class InspectModel(FakeModel):
        def propose(self, instruction, *, max_output_bytes):
            prompts.append(instruction)
            return super().propose(instruction, max_output_bytes=max_output_bytes)

    model = InspectModel(json.dumps({"files": {"agent/strategy.json": '{"quality":-1}'}}))
    def measure(candidate_id):
        return MetricResult(
            0 if candidate_id == "seed" else -1,
            {"regressions": 0.0}, SHA,
        )
    pilot = RsiEvolutionPilot(db, ledger)
    session = RsiModelExperiment(
        pilot,
        RsiModelCandidateBuilder(model, gate, policy_digest=policy.digest(), evaluator_digest=SHA),
        policy, objective="Return candidate only",
        allowed_files=("agent/strategy.json",), independent_evaluator=measure,
    )
    session.start("whitelist", "seed", branches=1)
    session.advance("whitelist")
    state = pilot.read("whitelist")
    assert state is not None
    state["archive"][-1]["untrusted_grader_text"] = "HIDDEN_TEST_CASE_DO_NOT_FORWARD"
    db.set_runtime(pilot._key("whitelist"), state)
    session.advance("whitelist")
    assert "HIDDEN_TEST_CASE_DO_NOT_FORWARD" not in prompts[-1]
    assert '"decision": "REVERT"' in prompts[-1]
    db.close_all()
