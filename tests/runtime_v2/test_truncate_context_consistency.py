import asyncio
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "app") not in sys.path:
    sys.path.insert(0, str(ROOT / "app"))

from runtime_v2 import (
    RuntimeHistoryOps,
    RuntimeModelProjection,
    RuntimeUiProjection,
    RuntimeV2LogCompactionService,
)


def _model_contents(root: Path, session_id: str) -> list[tuple[str, str]]:
    msgs = RuntimeModelProjection(root).read_message_dicts(session_id)
    return [(str(m.get("type") or m.get("role") or ""), str(m.get("content") or "")) for m in msgs]


def _seed_two_turns(ops: RuntimeHistoryOps, session_id: str):
    u1 = ops.commit_user_turn(session_id, "u1", operation_id=f"{session_id}-u1")
    a1 = ops.commit_assistant_final(session_id, "a1", operation_id=f"{session_id}-a1")
    u2 = ops.commit_user_turn(session_id, "u2", operation_id=f"{session_id}-u2")
    a2 = ops.commit_assistant_final(session_id, "a2", operation_id=f"{session_id}-a2")
    return u1, a1, u2, a2


def test_reference_branch_truncate_preserves_and_detaches_prefix_correctly(tmp_path):
    ops = RuntimeHistoryOps(tmp_path)
    u1, a1, _, _ = _seed_two_turns(ops, "parent")

    # 1) Truncating local turn 2 keeps parent prefix + local turn 1 without doubling prefix.
    ref_ev = ops.create_reference_branch("child_a", "parent", a1.seq)
    cu1 = ops.commit_user_turn("child_a", "cu1", operation_id="ca-u1")
    ca1 = ops.commit_assistant_final("child_a", "ca1", operation_id="ca-a1")
    cu2 = ops.commit_user_turn("child_a", "cu2", operation_id="ca-u2")
    ops.commit_assistant_final("child_a", "ca2", operation_id="ca-a2")

    ops.truncate_visible_history_before_seq(
        "child_a", target_seq=cu2.seq, keep_to_seq=ca1.seq, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "child_a") == [
        ("user", "u1"), ("assistant", "a1"), ("user", "cu1"), ("assistant", "ca1"),
    ]
    assert [e["content"] for e in RuntimeUiProjection(tmp_path).read_ui_events("child_a")] == ["cu1", "ca1"]

    # 2) Truncating local turn 2 AFTER an intervening materialization still keeps parent prefix.
    ops.create_reference_branch("child_b", "parent", a1.seq)
    b_u1 = ops.commit_user_turn("child_b", "bu1", operation_id="cb-u1")
    b_a1 = ops.commit_assistant_final("child_b", "ba1", operation_id="cb-a1")
    b_u2 = ops.commit_user_turn("child_b", "bu2", operation_id="cb-u2")
    ops.replace_model_history(
        "child_b",
        [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "bu1"},
            {"role": "assistant", "content": "ba1"},
            {"role": "user", "content": "bu2"},
        ],
        reason="compaction",
    )
    ops.commit_assistant_final("child_b", "ba2", operation_id="cb-a2")

    ops.truncate_visible_history_before_seq(
        "child_b", target_seq=b_u2.seq, keep_to_seq=b_a1.seq, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "child_b") == [
        ("user", "u1"), ("assistant", "a1"), ("user", "bu1"), ("assistant", "ba1"),
    ]

    # 3) Truncating/rewriting local turn 1 (target_seq > ref.seq, keep_to_seq == 0) keeps parent prefix.
    ops.truncate_visible_history_before_seq(
        "child_a", target_seq=cu1.seq, keep_to_seq=0, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "child_a") == [("user", "u1"), ("assistant", "a1")]

    # 4) Truncating at/before history_branch_created detaches the parent prefix completely.
    ops.truncate_visible_history_before_seq(
        "child_a", target_seq=ref_ev.seq, keep_to_seq=0, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "child_a") == []


def test_normal_branch_truncate_inherited_turns_preserves_prior_model_context(tmp_path):
    ops = RuntimeHistoryOps(tmp_path)
    _, _, _, a2 = _seed_two_turns(ops, "src")

    ops.create_branch("branch1", "src", a2.seq)
    ui = RuntimeUiProjection(tmp_path).read_ui_events("branch1")
    assert [e["content"] for e in ui] == ["u1", "a1", "u2", "a2"]
    a1_seq = ui[1]["runtime_seq"]
    u2_seq = ui[2]["runtime_seq"]

    # Truncating inherited turn 2 must preserve turn 1 in model_messages (not wipe to []).
    ops.truncate_visible_history_before_seq(
        "branch1", target_seq=u2_seq, keep_to_seq=a1_seq, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "branch1") == [("user", "u1"), ("assistant", "a1")]
    assert [e["content"] for e in RuntimeUiProjection(tmp_path).read_ui_events("branch1")] == ["u1", "a1"]

    # Truncating inherited turn 1 clears model_messages to [].
    u1_seq = ui[0]["runtime_seq"]
    ops.truncate_visible_history_before_seq(
        "branch1", target_seq=u1_seq, keep_to_seq=0, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "branch1") == []

    # Even if source session was later deleted, truncating inherited turn 2 falls back to branch_model_seed.
    ops.create_branch("branch2", "src", a2.seq)
    ui2 = RuntimeUiProjection(tmp_path).read_ui_events("branch2")
    shutil.rmtree(tmp_path / "src")
    ops.truncate_visible_history_before_seq(
        "branch2", target_seq=ui2[2]["runtime_seq"], keep_to_seq=ui2[1]["runtime_seq"], reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "branch2") == [("user", "u1"), ("assistant", "a1")]


def test_compacted_log_truncate_pre_compaction_turns_with_and_without_replacement(tmp_path):
    ops = RuntimeHistoryOps(tmp_path)

    # Case A: Compacted WITHOUT model_history_replaced (rows carry original seqs).
    u1, a1, u2, _ = _seed_two_turns(ops, "compact_plain")
    # Pad extra non-model events so compact achieves byte savings.
    for i in range(20):
        ops._append_and_snapshot("compact_plain", "status", {"content": f"pad-{i}-" + "x" * 200})
    res_plain = RuntimeV2LogCompactionService(tmp_path).compact("compact_plain", keep_backup=False)
    assert res_plain["compacted"] is True

    ops.truncate_visible_history_before_seq(
        "compact_plain", target_seq=u2.seq, keep_to_seq=a1.seq, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "compact_plain") == [("user", "u1"), ("assistant", "a1")]
    assert [e["content"] for e in RuntimeUiProjection(tmp_path).read_ui_events("compact_plain")] == ["u1", "a1"]

    # Case B: Compacted WITH model_history_replaced (rows carry replaced_by_seq >= target_seq).
    u1b, a1b, u2b, _ = _seed_two_turns(ops, "compact_replaced")
    for _ in range(25):
        ops.replace_model_history(
            "compact_replaced",
            [
                {"role": "user", "content": "u1"},
                {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "u2"},
                {"role": "assistant", "content": "a2"},
            ],
            reason="legacy_finish",
        )
    res_rep = RuntimeV2LogCompactionService(tmp_path).compact("compact_replaced", keep_backup=False)
    assert res_rep["compacted"] is True

    ops.truncate_visible_history_before_seq(
        "compact_replaced", target_seq=u2b.seq, keep_to_seq=a1b.seq, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "compact_replaced") == [("user", "u1"), ("assistant", "a1")]
    assert [e["content"] for e in RuntimeUiProjection(tmp_path).read_ui_events("compact_replaced")] == ["u1", "a1"]

    # Case C: Truncating first turn (keep_to_seq == 0) clears compacted history completely.
    ops.truncate_visible_history_before_seq(
        "compact_replaced", target_seq=u1b.seq, keep_to_seq=0, reason="runtime_v2_truncate",
    )
    assert _model_contents(tmp_path, "compact_replaced") == []


def test_truncate_strips_responses_continuation_and_restores_plugin_context(tmp_path):
    ops = RuntimeHistoryOps(tmp_path)
    ops.commit_user_turn("s1", "u1", operation_id="u1")
    a1 = ops.commit_assistant_final(
        "s1",
        "a1",
        operation_id="a1",
        model_payload={
            "additional_kwargs": {
                "_myagent_responses": {
                    "response_id": "resp_123",
                    "continuation_anchor": "anchor_abc",
                    "state_mode": "stateful",
                    "stateful_supported": True,
                },
                "keep_me": True,
            },
        },
    )
    u2 = ops.commit_user_turn("s1", "u2", operation_id="u2")
    ops.append_model_message(
        "s1",
        "user",
        "plugin state",
        metadata={
            "plugin_context": {
                "version": 1,
                "sections": [{"plugin_id": "demo", "id": "s1", "title": "Demo", "text": "turn2-only"}],
            }
        },
    )
    ops.commit_assistant_final("s1", "a2", operation_id="a2")
    assert ops.snapshots.read("s1")["context"].get("plugin_context") is not None

    ops.truncate_visible_history_before_seq(
        "s1", target_seq=u2.seq, keep_to_seq=a1.seq, reason="runtime_v2_truncate",
    )
    snap = ops.snapshots.read("s1")
    assert snap["context"].get("plugin_context") is None
    msgs = RuntimeModelProjection(tmp_path).read_message_dicts("s1")
    assert len(msgs) == 2
    add_kwargs = msgs[1].get("additional_kwargs") or {}
    resp_state = add_kwargs.get("_myagent_responses") or {}
    assert "response_id" not in resp_state
    assert "continuation_anchor" not in resp_state
    assert resp_state.get("state_mode") == "stateless"
    assert add_kwargs.get("keep_me") is True


def test_manager_truncate_invalidates_summary_cache_and_prunes_pending_subagents(tmp_path, monkeypatch):
    import agent_harness
    import agent_loop

    sid = "22222222-2222-4222-8222-222222222222"
    ops = RuntimeHistoryOps(tmp_path)
    _seed_two_turns(ops, sid)
    ui = RuntimeUiProjection(tmp_path).read_ui_events(sid)
    u2_seq = ui[2]["runtime_seq"]

    manager = agent_harness.SessionManager(tmp_path, tmp_path / "sessions.json")
    manager._save_pending_subagent_results(
        sid,
        [
            {"id": "keep-early", "after_final_index": 1, "delivery_state": "pending"},
            {"id": "drop-truncated", "after_final_index": 3, "delivery_state": "pending"},
            {"id": "keep-unanchored", "after_final_index": None, "delivery_state": "pending"},
        ],
    )
    monkeypatch.setitem(agent_loop._RUNTIME_V2_COMMITTED_SUMMARY, sid, "stale-summary")

    ok = manager.truncate_session_at_event_index(
        sid, 2, truncate_before_seq=u2_seq, create_backup=False,
    )
    assert ok is True
    assert sid not in agent_loop._RUNTIME_V2_COMMITTED_SUMMARY
    remaining_ids = [row["id"] for row in manager._load_pending_subagent_results(sid)]
    assert remaining_ids == ["keep-early", "keep-unanchored"]


def test_astream_events_emits_user_turn_committed_runtime_seq_receipt(monkeypatch, tmp_path):
    import agent_loop

    sid = "s-user-seq-receipt"

    class _SessionManager:
        sessions_dir = tmp_path

        def clear_interrupt(self, *args, **kwargs):
            pass

        def _apply_appended_ui_event_side_effects(self, *args, **kwargs):
            pass

        def append_ui_event(self, *args, **kwargs):
            pass

        def _load_metadata(self, session_id):
            return {"name": "existing"}

        def set_session_name(self, *args, **kwargs):
            pass

        def mark_session_unread_result(self, *args, **kwargs):
            pass

    async def fake_run_react(state, emit):
        out = dict(state)
        out["final_response"] = "done"
        return out

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_load_key_context_for_run", lambda session_id: "")
    monkeypatch.setattr(agent_loop, "_load_model_history_dicts_v2_primary", lambda session_id, reconcile_legacy=True: [])
    monkeypatch.setattr(agent_loop, "_load_work_history_dicts_for_run", lambda session_id: [])
    monkeypatch.setattr(agent_loop.session_plan_store, "sync_session_from_key_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_append_model_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_session_messages_with_model_replace", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_run_react_node_off_loop", fake_run_react)

    async def collect():
        return [
            ev async for ev in agent_loop.astream_events(
                "hello live seq",
                session_id=sid,
                run_id="run-seq-1",
                user_operation_id="op-123",
            )
        ]

    events = asyncio.run(collect())
    receipts = [
        ev for ev in events
        if ev.get("protocol") == "runtime_v2"
        and ev.get("skip_ui") is True
        and (ev.get("runtime_event") or {}).get("type") == "user_turn_committed"
    ]
    assert len(receipts) == 1
    receipt = receipts[0]
    assert int(receipt["runtime_seq"]) > 0
    assert receipt["seq"] == receipt["runtime_seq"]
    assert receipt["runtime_event"]["payload"].get("operation_id") == "op-123"
    ui_users = [
        e for e in RuntimeUiProjection(tmp_path).read_ui_events(sid)
        if e.get("type") == "user"
    ]
    assert len(ui_users) == 1
    assert ui_users[0]["runtime_seq"] == receipt["runtime_seq"]
