import tempfile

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
