"""WLS canonical graph authority refuses unverified AgentBridge handoff claims."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from wls.agentic_mailbox import AgenticFileMailbox, ResultEnvelope
from wls.config import default_config
from wls.runtime import LivingSystem
from wls.schemas import TaskNodeStatus


def exported_node(tmp_path: Path):
    runtime = LivingSystem(default_config(tmp_path / "home"))
    receipt = runtime.agentic.admit_and_compile(
        "Inspect repository docs",
        acceptance=["inspection result is recorded"],
        evidence_required=["agentic_task_graph_compiled"],
    )
    graph_id = receipt["graph"]["graph_id"]
    lease = runtime.agentic.acquire_ready_leases(
        graph_id, worker_id="readonly-inspector"
    )[0]
    mailbox_root = tmp_path / "mailbox"
    exported = runtime.agentic.export_node_task_envelope(
        graph_id,
        lease.node_id,
        lease_id=lease.lease_id,
        mailbox_root=mailbox_root,
        recipient="agentbridge",
    )
    task = AgenticFileMailbox(mailbox_root).read_task(exported["message_id"])
    return runtime, task, mailbox_root


def candidate(task, *, message_id="ab-test", status="SUCCEEDED", **kwargs):
    payload = {
        "agentbridge_task_id": "WLS-TEST",
        "agentbridge_run_id": "RUN-REAL",
        "agentbridge_attempt_id": "ATT-REAL",
        "agentbridge_state": "COMPLETED",
        "verified_checks": [
            {"check_id": "WLS_FILE_1", "status": "PASS", "verifier_id": "file"}
        ],
        "checked_scope": "agentbridge_declared_acceptance_only",
        "lease_fencing_token": task.payload["lease_fencing_token"],
    }
    payload.update(kwargs.pop("payload", {}))
    return ResultEnvelope.create(
        message_id=message_id,
        in_reply_to=kwargs.pop("in_reply_to", task.message_id),
        graph_id=kwargs.pop("graph_id", task.graph_id),
        node_id=kwargs.pop("node_id", task.node_id),
        lease_id=kwargs.pop("lease_id", task.lease_id),
        sender="SZ-AgentBridge",
        recipient=kwargs.pop("recipient", "LivingSystem.AgenticHarness"),
        status=status,
        payload=payload,
    )


def test_wls_accepts_bound_verifiable_bridge_receipt(tmp_path):
    runtime, task, root = exported_node(tmp_path)
    result = candidate(task)
    mailbox = AgenticFileMailbox(root)
    mailbox.write_result(result)
    receipt = runtime.agentic.import_node_result_envelope(
        mailbox_root=root,
        message_id=result.message_id,
        acceptance_checks=[{
            "check_id": "bridge_verification_receipt",
            "type": "json_required_keys",
            "config": {"keys": ["verified_checks", "agentbridge_run_id"]},
        }],
    )
    assert receipt["receipt_type"] == "AGENTIC_RESULT_ENVELOPE_IMPORTED"
    assert receipt["completion"]["acceptance_report"]["passed"] is True
    assert runtime.agentic.load_graph(task.graph_id).nodes[task.node_id].status is (
        TaskNodeStatus.SUCCEEDED
    )


@pytest.mark.parametrize(("mutation", "reason"), [
    ({"in_reply_to": "msg-does-not-exist"}, "bridge_unknown_original_task"),
    ({"recipient": "other"}, "bridge_wrong_recipient"),
    ({"graph_id": "different-graph"}, "bridge_original_task_mismatch"),
    ({"payload": {"lease_fencing_token": None}}, "bridge_missing_or_invalid_fencing_token"),
    ({"payload": {"agentbridge_state": "READY"}}, "bridge_missing_verified_completion"),
    ({"payload": {"verified_checks": []}}, "bridge_missing_verified_completion"),
    ({"payload": {"verified_checks": [{"status": "FAIL"}]}}, "bridge_missing_verified_completion"),
    ({"payload": {"agentbridge_attempt_id": None}}, "bridge_missing_verified_completion"),
])
def test_wls_quarantines_unbound_or_forged_bridge_success(
    tmp_path, mutation, reason,
):
    runtime, task, root = exported_node(tmp_path)
    result = candidate(task, **mutation)
    mailbox = AgenticFileMailbox(root)
    mailbox.write_result(result)
    receipt = runtime.agentic.import_node_result_envelope(
        mailbox_root=root,
        message_id=result.message_id,
    )
    assert receipt["receipt_type"] == "AGENTIC_RESULT_ENVELOPE_QUARANTINED"
    assert receipt["reason"] == reason
    assert receipt["completion_attempted"] is False
    assert not (root / "results" / f"{result.message_id}.json").exists()
    assert (root / "rejected" / f"{result.message_id}.json").exists()
    assert runtime.agentic.load_graph(task.graph_id).nodes[task.node_id].status is (
        TaskNodeStatus.LEASED
    )


def test_wls_imports_failed_bridge_execution_as_failure_not_success(tmp_path):
    runtime, task, root = exported_node(tmp_path)
    result = candidate(
        task, status="FAILED", payload={
            "agentbridge_state": "RECOVERY_REQUIRED",
            "verified_checks": [],
            "error": "real worker failed",
        }
    )
    mailbox = AgenticFileMailbox(root)
    mailbox.write_result(result)
    receipt = runtime.agentic.import_node_result_envelope(
        mailbox_root=root,
        message_id=result.message_id,
    )
    assert receipt["receipt_type"] == "AGENTIC_RESULT_ENVELOPE_IMPORTED"
    assert runtime.agentic.load_graph(task.graph_id).nodes[task.node_id].status is (
        TaskNodeStatus.FAILED
    )


def test_mailbox_exact_task_retry_preserves_original_and_rejects_collision(tmp_path):
    """A transport retry is not a second execution or a message-id conflict."""
    from wls.agentic_mailbox import TaskEnvelope

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    task = TaskEnvelope.create(
        message_id="task-retry", graph_id="graph-1", node_id="node-1",
        lease_id="lease-1", sender="LivingSystem.AgenticHarness",
        recipient="agentbridge", payload={"instruction": "inspect"},
    )
    first = mailbox.write_task(task)
    original_bytes = first.read_bytes()
    assert mailbox.write_task(task) == first
    assert first.read_bytes() == original_bytes
    assert mailbox.read_task("task-retry") == task
    assert not first.with_suffix(".json.tmp").exists()

    changed = TaskEnvelope.create(
        message_id="task-retry", graph_id="graph-1", node_id="node-1",
        lease_id="lease-1", sender="LivingSystem.AgenticHarness",
        recipient="agentbridge", payload={"instruction": "delete"},
    )
    with pytest.raises(FileExistsError, match="message_id collision"):
        mailbox.write_task(changed)
    assert first.read_bytes() == original_bytes


def test_mailbox_exact_result_retry_preserves_original_and_rejects_collision(tmp_path):
    """Exactly once in transit, while WLS still owns completion authority."""
    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    result = ResultEnvelope.create(
        message_id="result-retry", in_reply_to="task-retry",
        graph_id="graph-1", node_id="node-1", lease_id="lease-1",
        sender="SZ-AgentBridge", recipient="LivingSystem.AgenticHarness",
        status="SUCCEEDED", payload={"verified_checks": [{"status": "PASS"}]},
    )
    first = mailbox.write_result(result)
    original_bytes = first.read_bytes()
    assert mailbox.write_result(result) == first
    assert first.read_bytes() == original_bytes
    assert mailbox.read_result("result-retry") == result

    changed = ResultEnvelope.create(
        message_id="result-retry", in_reply_to="task-retry",
        graph_id="graph-1", node_id="node-1", lease_id="lease-1",
        sender="SZ-AgentBridge", recipient="LivingSystem.AgenticHarness",
        status="FAILED", payload={"error": "unknown"},
    )
    with pytest.raises(FileExistsError, match="message_id collision"):
        mailbox.write_result(changed)
    assert first.read_bytes() == original_bytes


def test_mailbox_task_write_does_not_follow_predictable_temp_symlink(
    tmp_path: Path,
) -> None:
    from wls.agentic_mailbox import TaskEnvelope

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    target = mailbox.root / "tasks" / "safe-task.json"
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    predictable = target.with_suffix(".json.tmp")
    try:
        predictable.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")

    task = TaskEnvelope.create(
        message_id="safe-task",
        graph_id="graph",
        node_id="node",
        lease_id="lease",
        sender="LivingSystem.AgenticHarness",
        recipient="agentbridge",
        payload={"instruction": "inspect"},
    )
    mailbox.write_task(task)
    assert outside.read_text(encoding="utf-8") == "untouched"
    assert predictable.is_symlink()
    assert mailbox.read_task("safe-task") == task


def test_mailbox_chunk_write_does_not_follow_predictable_temp_symlink(
    tmp_path: Path,
) -> None:
    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    target = mailbox.root / "artifact_chunks" / "artifact" / "00000000.chunk"
    target.parent.mkdir(parents=True)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"untouched")
    predictable = target.with_suffix(".chunk.tmp")
    try:
        predictable.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")

    mailbox.write_artifact_chunk("artifact", 0, b"chunk-data")
    assert outside.read_bytes() == b"untouched"
    assert predictable.is_symlink()
    assert target.read_bytes() == b"chunk-data"


def test_finalize_artifact_replaces_symlink_targets_without_following_them(
    tmp_path: Path,
) -> None:
    import hashlib

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    data = b"finalized-artifact"
    mailbox.write_artifact_chunk("artifact", 0, data)
    artifact = mailbox.root / "artifacts" / "artifact.bin"
    predictable = artifact.with_suffix(".bin.tmp")
    manifest = artifact.with_suffix(".manifest.json")
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    try:
        predictable.symlink_to(outside)
        manifest.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")

    result = mailbox.finalize_artifact(
        "artifact",
        chunk_count=1,
        expected_sha256=hashlib.sha256(data).hexdigest(),
    )
    assert outside.read_text(encoding="utf-8") == "untouched"
    assert predictable.is_symlink()
    assert artifact.read_bytes() == data
    assert manifest.is_file() and not manifest.is_symlink()
    assert result["sha256"] == hashlib.sha256(data).hexdigest()


def test_concurrent_message_id_writers_never_overwrite_each_other(tmp_path: Path) -> None:
    from wls.agentic_mailbox import TaskEnvelope

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    barrier = Barrier(2)

    def write(instruction: str) -> str:
        task = TaskEnvelope.create(
            message_id="concurrent-task",
            graph_id="graph",
            node_id="node",
            lease_id="lease",
            sender="LivingSystem.AgenticHarness",
            recipient="agentbridge",
            payload={"instruction": instruction},
        )
        barrier.wait()
        try:
            mailbox.write_task(task)
            return "written"
        except FileExistsError:
            return "collision"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, ("inspect", "delete")))

    assert sorted(outcomes) == ["collision", "written"]
    saved = mailbox.read_task("concurrent-task")
    assert saved.payload["instruction"] in {"inspect", "delete"}


def test_concurrent_artifact_chunk_writers_never_overwrite_each_other(
    tmp_path: Path,
) -> None:
    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    barrier = Barrier(2)

    def write(data: bytes) -> str:
        barrier.wait()
        try:
            mailbox.write_artifact_chunk("concurrent-artifact", 0, data)
            return "written"
        except FileExistsError:
            return "collision"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(write, (b"first", b"second")))

    assert sorted(outcomes) == ["collision", "written"]
    saved = (
        mailbox.root / "artifact_chunks" / "concurrent-artifact" / "00000000.chunk"
    ).read_bytes()
    assert saved in {b"first", b"second"}


def test_finalize_artifact_does_not_replace_an_existing_conflicting_artifact(
    tmp_path: Path,
) -> None:
    import hashlib

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    data = b"original"
    mailbox.write_artifact_chunk("immutable-artifact", 0, data)
    first = mailbox.finalize_artifact(
        "immutable-artifact",
        chunk_count=1,
        expected_sha256=hashlib.sha256(data).hexdigest(),
    )
    artifact = Path(first["path"])
    artifact.write_bytes(b"externally changed")
    with pytest.raises(FileExistsError, match="collision"):
        mailbox.finalize_artifact(
            "immutable-artifact",
            chunk_count=1,
            expected_sha256=hashlib.sha256(data).hexdigest(),
        )
    assert artifact.read_bytes() == b"externally changed"



def test_mailbox_rejects_message_symlink_even_when_target_stays_inside_root(
    tmp_path: Path,
) -> None:
    from wls.agentic_mailbox import TaskEnvelope

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    task = TaskEnvelope.create(
        message_id="original", graph_id="graph", node_id="node",
        lease_id="lease", sender="LivingSystem.AgenticHarness",
        recipient="agentbridge", payload={"instruction": "inspect"},
    )
    original = mailbox.write_task(task)
    alias = mailbox.root / "tasks" / "alias.json"
    try:
        alias.symlink_to(original)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(ValueError, match="cannot be a symlink"):
        mailbox.read_task("alias")


def test_finalize_artifact_rejects_symlinked_chunk(tmp_path: Path) -> None:
    import hashlib

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    chunk_dir = mailbox.root / "artifact_chunks" / "linked-artifact"
    chunk_dir.mkdir(parents=True)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"external data")
    chunk = chunk_dir / "00000000.chunk"
    try:
        chunk.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(ValueError, match="symlinked artifact chunk"):
        mailbox.finalize_artifact(
            "linked-artifact",
            chunk_count=1,
            expected_sha256=hashlib.sha256(b"external data").hexdigest(),
        )
    assert not (mailbox.root / "artifacts" / "linked-artifact.bin").exists()


def test_mailbox_disposition_does_not_overwrite_existing_processed_entry(
    tmp_path: Path,
) -> None:
    from wls.agentic_mailbox import TaskEnvelope

    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    task = TaskEnvelope.create(
        message_id="disposition-task", graph_id="graph", node_id="node",
        lease_id="lease", sender="LivingSystem.AgenticHarness",
        recipient="agentbridge", payload={"instruction": "inspect"},
    )
    source = mailbox.write_task(task)
    target = mailbox.root / "processed" / "disposition-task.json"
    target.write_text("preserve existing disposition", encoding="utf-8")
    with pytest.raises(FileExistsError, match="disposition collision"):
        mailbox.mark_processed("disposition-task")
    assert source.is_file()
    assert target.read_text(encoding="utf-8") == "preserve existing disposition"



def test_write_artifact_chunk_rejects_existing_symlink_even_when_bytes_match(
    tmp_path: Path,
) -> None:
    mailbox = AgenticFileMailbox(tmp_path / "mailbox")
    chunk_dir = mailbox.root / "artifact_chunks" / "linked-chunk"
    chunk_dir.mkdir(parents=True)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"same-data")
    chunk = chunk_dir / "00000000.chunk"
    try:
        chunk.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are unavailable")
    with pytest.raises(ValueError, match="cannot be a symlink"):
        mailbox.write_artifact_chunk("linked-chunk", 0, b"same-data")
    assert chunk.is_symlink()
    assert outside.read_bytes() == b"same-data"
