import tempfile
from pathlib import Path

import pytest

from app.runtime_v2 import (
    RuntimeHistoryOps,
    RuntimeUiProjection,
    RuntimeV2LogCompactionError,
    RuntimeV2LogCompactionService,
)


def test_offline_log_compaction_preserves_model_and_ui_projection():
    with tempfile.TemporaryDirectory() as tmp:
        ops = RuntimeHistoryOps(tmp)
        ops.commit_user_turn("s1", "u", operation_id="u1")
        ops.commit_assistant_final("s1", "a", operation_id="a1")
        for _ in range(40):
            ops.replace_model_history(
                "s1",
                [{"type": "user", "content": "u"}, {"type": "assistant", "content": "a"}],
                reason="legacy_finish",
            )
        before_model = [row["payload"]["content"] for row in ops.snapshots.read("s1")["model_messages"]]
        before_ui = RuntimeUiProjection(tmp).read_ui_events("s1")

        result = RuntimeV2LogCompactionService(tmp).compact("s1", keep_backup=False)

        after = RuntimeHistoryOps(tmp).snapshots.read_consistent(
            "s1", RuntimeHistoryOps(tmp).event_log, RuntimeHistoryOps(tmp).projector
        )
        assert result["compacted"] is True
        assert result["events_after"] == 1
        assert result["bytes_after"] < result["bytes_before"]
        assert [row["payload"]["content"] for row in after["model_messages"]] == before_model
        assert RuntimeUiProjection(tmp).read_ui_events("s1") == before_ui
        RuntimeHistoryOps(tmp).commit_user_turn("s1", "next", operation_id="u2")
        assert [event["content"] for event in RuntimeUiProjection(tmp).read_ui_events("s1")] == [
            "u", "a", "next"
        ]


def test_log_compaction_rejects_active_session():
    with tempfile.TemporaryDirectory() as tmp:
        ops = RuntimeHistoryOps(tmp)
        ops._append_and_snapshot("s1", "run_started", {}, run_id="r1")
        with pytest.raises(RuntimeV2LogCompactionError, match="active run"):
            RuntimeV2LogCompactionService(tmp).compact("s1", keep_backup=False)


def test_prune_checks_each_child_journal_even_with_stale_idle_snapshot(tmp_path):
    RuntimeHistoryOps(tmp_path).commit_user_turn("root", "test", operation_id="turn")
    children = tmp_path / "root/subagents"
    ops = RuntimeHistoryOps(children)
    for sid in ("live", "idle"):
        ops.commit_user_turn(sid, "test", operation_id=sid)
        assert ops.snapshots.wait_for_checkpoint(sid)
        (children / sid / "metadata.json").write_text('{"status":"finished","archived":true}')
        (children / sid / "snapshots/execution_recovery.chk").write_bytes(b"protected")
    ops.event_log.append("live", "run_started", {}, run_id="active")
    before = (children / "live/events.jsonl").read_bytes()
    result = RuntimeV2LogCompactionService(tmp_path).prune_derived("root")
    assert (children / "live/snapshots/execution_recovery.chk").read_bytes() == b"protected"
    assert (children / "live/events.jsonl").read_bytes() == before
    assert result["pruned"] == ["subagents/idle/snapshots/execution_recovery.chk"]


@pytest.mark.parametrize("reason", ["unreadable", "fence", "corrupt_events"])
def test_prune_requires_known_idle_state(tmp_path, monkeypatch, reason):
    ops = RuntimeHistoryOps(tmp_path)
    ops.commit_user_turn("s1", "test", operation_id="turn")
    assert ops.snapshots.wait_for_checkpoint("s1")
    chk = tmp_path / "s1/snapshots/execution_recovery.chk"
    chk.write_bytes(b"recover")
    service = RuntimeV2LogCompactionService(tmp_path)
    if reason == "unreadable":
        def fail(*args):
            raise OSError("I/O error")
        monkeypatch.setattr(service.snapshots, "read", fail)
    elif reason == "fence":
        (tmp_path / "s1/active_run_fence.json").write_text("unknown")
    else:
        (tmp_path / "s1/events.jsonl").write_text("broken")
    assert service.prune_derived("s1")["pruned"] == []
    assert chk.read_bytes() == b"recover"


def _compactable_log(service, sid):
    service.event_log.append(sid, "user_turn_committed", {"content": "question"})
    service.event_log.append_batch(sid, [{"type": "run_heartbeat", "payload": {"pad": "x" * 4096}}
                                         for _ in range(12)])
    return service.event_log.event_path(sid)


def test_prior_recovery_generation_is_never_overwritten(tmp_path):
    service = RuntimeV2LogCompactionService(tmp_path)
    path = _compactable_log(service, "s")
    before = path.read_bytes()
    prior = path.with_name("events.precompact.13.jsonl.bak")
    prior.write_bytes(b"previous generation")
    result = service.compact("s")
    assert result["compacted"]
    assert prior.read_bytes() == b"previous generation"
    assert Path(result["backup"]).read_bytes() == before


def test_recheck_new_and_compacted_branch_before_source_maintenance(tmp_path):
    service = RuntimeV2LogCompactionService(tmp_path)
    path = _compactable_log(service, "source")
    before = path.read_bytes()
    assert not service._is_referenced_by_branch("source")
    service.event_log.append("child", "history_branch_created", {"source_session_id": "source"})
    with pytest.raises(RuntimeV2LogCompactionError, match="branch"):
        service.compact("source")
    _compactable_log(service, "child")
    assert service.compact("child")["compacted"]
    with pytest.raises(RuntimeV2LogCompactionError, match="branch"):
        RuntimeV2LogCompactionService(tmp_path).compact("source")
    assert path.read_bytes() == before


def test_unknown_tool_outcome_protects_log_and_checkpoint(tmp_path):
    service = RuntimeV2LogCompactionService(tmp_path)
    path = _compactable_log(service, "s")
    service.event_log.append("s", "execution_recorded", {
        "execution_id": "call", "kind": "tool", "tool": "write_file", "executed": True, "status": "unknown"})
    facts = service.projector.project(service.event_log.read_all("s"))
    service.snapshots.write("s", facts)
    chk = path.parent / "snapshots/execution_recovery.chk"
    chk.write_bytes(b"unknown")
    assert service.prune_derived("s")["pruned"] == []
    assert chk.read_bytes() == b"unknown"
    with pytest.raises(RuntimeV2LogCompactionError, match="execution"):
        service.compact("s")
