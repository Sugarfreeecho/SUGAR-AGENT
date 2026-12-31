import sys
import asyncio
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


class _NoLegacySessionManager:
    def reconcile_llm_work_to_ui_user_count(self, *args, **kwargs):
        raise AssertionError("Runtime V2 projection reads must not reconcile legacy history")

    def _load_llm_history(self, session_id):
        raise AssertionError("Runtime V2 projection reads must not load legacy llm_history")

    def can_continue_after_subagents(self, session_id):
        return True

    def _load_key_context(self, session_id):
        raise AssertionError("Runtime V2 run setup must not load legacy key_context")

    def migrate_todo_plan_off_key_context(self, session_id, key_context):
        raise AssertionError("Runtime V2 run setup must not migrate legacy key_context")


def test_change_review_boundary_forwards_committed_updates_and_honors_fence(monkeypatch):
    import agent_loop
    from types import SimpleNamespace

    calls = []
    event = {'type': 'file_changes_updated', '_runtime_v2_committed': True, 'changes': []}
    monkeypatch.setattr(agent_loop, '_workflow_callbacks', lambda: SimpleNamespace(
        call=lambda name, state: (calls.append(name), [event])[1]))
    monkeypatch.setattr(agent_loop, '_state_run_has_write_fence', lambda state: state.get('fence', True))
    state = {'session_id': 'review', '_change_review_dirty': True, 'stream_events': [], 'fence': False}
    asyncio.run(agent_loop._flush_file_tool_reviews(state))
    assert calls == [] and state['stream_events'] == []
    state['fence'] = True
    asyncio.run(agent_loop._flush_file_tool_reviews(state))
    assert calls == ['flush_file_tool_reviews']
    assert state['stream_events'] == [event]
    state['_change_review_dirty'] = False
    asyncio.run(agent_loop._flush_file_tool_reviews(state))
    assert len(calls) == 1


def test_react_history_ops_uses_online_lock_budget(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setenv("RUNTIME_V2_REACT_TRANSACTION_TIMEOUT_SECONDS", "3.5")

    ops = agent_loop._runtime_v2_react_history_ops()

    assert ops._transaction_timeout_seconds == 3.5


def test_responses_compaction_estimate_is_scoped_and_counts_only_new_tail():
    import agent_loop
    from llm.types import LLMRequestContext

    transport = type("Transport", (), {"issuer": "issuer-1"})()
    client = type(
        "Client",
        (),
        {
            "next_candidate": lambda self: {
                "transport": transport,
                "model": "gpt-test",
            }
        },
    )()
    checkpoint = {
        "issuer": "issuer-1",
        "model": "gpt-test",
        "source_history_generation": 4,
        "source_estimated_tokens": 900,
        "usage": {"completion_tokens": 100},
    }
    context = LLMRequestContext(
        session_id="s1",
        history_generation=4,
        responses_compaction=checkpoint,
    )

    assert agent_loop._responses_compacted_input_estimate(
        client, "gpt-test", context, 950
    ) == 150
    wrong_client = type(
        "Client",
        (),
        {
            "next_candidate": lambda self: {
                "transport": transport,
                "model": "other-model",
            }
        },
    )()
    assert agent_loop._responses_compacted_input_estimate(
        wrong_client, "gpt-test", context, 950
    ) is None


def test_steer_inbox_is_persistent_and_client_idempotent(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()

    first = agent_loop.enqueue_session_steer("s1", "follow up", client_id="client-1")
    second = agent_loop.enqueue_session_steer("s1", "follow up", client_id="client-1")
    agent_loop._STEER_QUEUES.clear()  # simulate a process-local cache loss
    recovered = agent_loop._pop_session_steers("s1")

    assert first["item"]["id"] == second["item"]["id"]
    assert second["deduplicated"] is True
    assert [row["content"] for row in recovered] == ["follow up"]
    assert (tmp_path / "s1" / "steer_inbox.json").is_file()
    agent_loop.remove_session_steer("s1", client_id="client-1")
    cancelled = agent_loop.get_session_steer("s1", client_id="client-1")
    assert cancelled["item"]["state"] == "cancelled"


def test_runtime_v1_steer_transaction_uses_neutral_lock_not_v2_event_lock(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setenv("RUNTIME_VERSION", "1")

    with agent_loop._steer_transaction("legacy-session"):
        assert (tmp_path / "legacy-session" / ".steer.lock").is_file()

    assert not (tmp_path / "legacy-session" / ".events.lock").exists()


def test_steer_state_machine_claim_ack_and_cancel_fencing(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()

    queued = agent_loop.enqueue_session_steer(
        "s-state", "follow up", client_id="client-state", source_run_id="run-old"
    )["item"]
    steer_id = queued["id"]
    claimed = agent_loop._claim_session_steers("s-state", "run-old")
    assert [row["id"] for row in claimed] == [steer_id]
    assert agent_loop.get_session_steer("s-state", steer_id=steer_id)["item"]["state"] == "claimed"

    cancelled = agent_loop.remove_session_steer("s-state", steer_id=steer_id)
    assert cancelled == {"ok": False, "error": "steer already claimed or not pending"}

    consumed = agent_loop.transition_session_steer(
        "s-state", steer_id, {"claimed"}, "consumed", consumed_by="run-old"
    )
    assert consumed["ok"] is True
    assert consumed["item"]["state"] == "consumed"
    assert agent_loop._pop_session_steers("s-state") == []

    duplicate = agent_loop.enqueue_session_steer(
        "s-state", "follow up", client_id="client-state", source_run_id="run-old"
    )
    assert duplicate["deduplicated"] is True
    assert duplicate["item"]["id"] == steer_id
    assert duplicate["item"]["state"] == "consumed"


def test_append_steer_waits_for_safe_boundary_without_requesting_interrupt(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()

    appended = agent_loop.enqueue_session_steer(
        "s-modes", "append later", client_id="append-client", mode="append"
    )["item"]
    state = {"session_id": "s-modes"}
    assert appended["mode"] == "append"
    assert agent_loop._steer_requested(state) is False
    assert agent_loop._claim_session_steers("s-modes", "run-1", modes={"interrupt"}) == []

    interrupt = agent_loop.enqueue_session_steer(
        "s-modes", "interrupt now", client_id="interrupt-client", mode="interrupt"
    )["item"]
    assert agent_loop._steer_requested(state) is True
    append_claim = agent_loop._claim_session_steers("s-modes", "run-1", modes={"append"})
    assert [item["id"] for item in append_claim] == [appended["id"]]
    assert agent_loop.get_session_steer("s-modes", steer_id=interrupt["id"])["item"]["state"] == "queued"


def test_new_steer_defaults_to_append_and_honors_environment_override(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    monkeypatch.delenv("MYAGENT_STEER_MODE", raising=False)
    default_item = agent_loop.enqueue_session_steer(
        "s-default-mode", "default", client_id="default-mode"
    )["item"]
    monkeypatch.setenv("MYAGENT_STEER_MODE", "interrupt")
    interrupt_item = agent_loop.enqueue_session_steer(
        "s-default-mode", "override", client_id="override-mode"
    )["item"]

    assert default_item["mode"] == "append"
    assert interrupt_item["mode"] == "interrupt"


def test_append_steer_commit_emits_mode_at_safe_boundary(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_commit_user_turn", lambda *args, **kwargs: False)
    monkeypatch.setattr(agent_loop, "_persist_state_with_model_append", lambda *args, **kwargs: None)
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    item = agent_loop.enqueue_session_steer(
        "s-append", "new constraint", client_id="append-op", mode="append"
    )["item"]
    emitted = []

    async def emit(event):
        emitted.append(event)

    state = {
        "session_id": "s-append",
        "_runtime_v2_run_id": "run-append",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    consumed = asyncio.run(agent_loop._consume_steer_messages(
        state, emit=emit, modes={"append"}
    ))

    assert consumed is True
    assert state["llm_history"][-1].content == "[补充] new constraint"
    assert emitted[-1]["type"] == "user_steer"
    assert emitted[-1]["content"] == "new constraint"
    assert emitted[-1]["steer_mode"] == "append"
    assert agent_loop.get_session_steer("s-append", steer_id=item["id"])["item"]["state"] == "consumed"


def test_replacement_run_fences_late_old_run_events(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())

    old = agent_loop._register_steer_run_control("s-fence", "run-old")
    state = {
        "session_id": "s-fence",
        "_runtime_v2_run_id": "run-old",
        "_steer_control": old,
        "stream_events": [],
    }
    new = agent_loop._register_steer_run_control("s-fence", "run-new")
    emitted = []

    async def emit(event):
        emitted.append(event)

    asyncio.run(agent_loop._push_stream_event(state, {"type": "final", "content": "late"}, emit=emit))
    assert state["stream_events"] == []
    assert emitted == []
    agent_loop._clear_steer_run_control("s-fence", new)


def test_cross_process_fence_file_blocks_local_late_writer(monkeypatch, tmp_path):
    import json
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    control = agent_loop._register_steer_run_control("s-cross", "run-local")
    state = {"session_id": "s-cross", "_runtime_v2_run_id": "run-local", "_steer_control": control}
    fence_path = tmp_path / "s-cross" / "active_run_fence.json"
    fence_path.write_text(json.dumps({"run_id": "run-remote", "token": "remote-token"}), encoding="utf-8")

    assert agent_loop._state_run_has_write_fence(state) is False
    agent_loop._clear_steer_run_control("s-cross", control)


def test_stream_steer_polling_limits_file_reads_and_detects_external_inbox(monkeypatch, tmp_path):
    import json
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_STEER_QUEUES", {})
    monkeypatch.setattr(agent_loop, "_STEER_QUEUE_SIGNATURES", {})
    clock = [100.0]
    monkeypatch.setattr(agent_loop.time, "monotonic", lambda: clock[0])
    calls = []
    original = agent_loop._steer_requested

    def probe(state):
        calls.append(clock[0])
        return original(state)

    monkeypatch.setattr(agent_loop, "_steer_requested", probe)
    poller = agent_loop._StreamSteerPoller({"session_id": "s-poll"})
    assert poller.requested() is False
    for _ in range(500):
        assert poller.requested() is False
    assert len(calls) == 1

    inbox = tmp_path / "s-poll" / "steer_inbox.json"
    inbox.parent.mkdir()
    inbox.write_text(json.dumps([{"state": "queued", "mode": "interrupt"}]), encoding="utf-8")
    clock[0] = 100.24
    assert poller.requested() is False
    clock[0] = 100.25
    assert poller.requested() is True
    assert len(calls) == 2
    # The periodic idle-stream wake-up must still poll even if the last delta
    # check happened just before that wake-up.
    assert poller.requested(force_probe=True) is True
    assert len(calls) == 3


def test_stream_steer_local_abort_bypasses_file_poll_interval(monkeypatch):
    import agent_loop

    probes = []
    monkeypatch.setattr(agent_loop, "_steer_requested", lambda state: probes.append(state) or False)
    control = agent_loop._SteerRunControl("s-local", "run-local")
    poller = agent_loop._StreamSteerPoller({"session_id": "s-local", "_steer_control": control})
    assert poller.requested() is False
    control.abort("user_steer")
    assert poller.requested() is True
    assert len(probes) == 1


def test_twenty_consecutive_steers_replan_without_recursive_react(monkeypatch):
    import agent_loop

    calls = 0

    async def run_once(state, emit=None):
        nonlocal calls
        calls += 1
        if calls <= 20:
            raise agent_loop._SteerRestartRequested()
        state["done"] = True
        return state

    async def consume(state, emit=None, **_kwargs):
        return True

    monkeypatch.setattr(agent_loop, "_react_node_once", run_once)
    monkeypatch.setattr(agent_loop, "_consume_steer_messages", consume)
    monkeypatch.setattr(agent_loop, "_rollback_steer_partial_turn", lambda state: None)
    monkeypatch.setattr(agent_loop, "_reset_steer_control", lambda state: None)
    state = {"session_id": "s-many", "stream_events": []}

    result = asyncio.run(agent_loop.react_node(state))
    assert result["done"] is True
    assert calls == 21


def test_interrupt_steer_replanning_advances_react_iter_offset(monkeypatch):
    import agent_loop

    observed_offsets = []

    async def run_once(state, emit=None):
        observed_offsets.append(int(state.get("_queued_react_iter_offset") or 0))
        if len(observed_offsets) == 1:
            state["_current_react_iter"] = 140
            raise agent_loop._SteerRestartRequested()
        state["_current_react_iter"] = int(state.get("_queued_react_iter_offset") or 0) + 1
        state["done"] = True
        return state

    async def consume(state, emit=None, **_kwargs):
        return True

    monkeypatch.setattr(agent_loop, "_react_node_once", run_once)
    monkeypatch.setattr(agent_loop, "_consume_steer_messages", consume)
    monkeypatch.setattr(agent_loop, "_rollback_steer_partial_turn", lambda state: None)
    monkeypatch.setattr(agent_loop, "_reset_steer_control", lambda state: None)
    state = {"session_id": "s-steer-offset", "stream_events": []}

    result = asyncio.run(agent_loop.react_node(state))
    assert result["done"] is True
    assert observed_offsets == [0, 140]
    assert result["_current_react_iter"] == 141


def test_read_only_task_actions_are_exempt_from_uncertain_write_block():
    from tool_execution_policy import is_read_only_tool_invocation

    assert is_read_only_tool_invocation("task", {"action": "collect", "resume": "child-1"}, "write") is False
    assert is_read_only_tool_invocation("task", {"action": "status", "resume": "child-1"}, "write") is True
    assert is_read_only_tool_invocation("task", {"action": "worktree", "worktree_action": "diff"}, "write") is True
    assert is_read_only_tool_invocation("task", {"collect_result": True, "resume": "child-1"}, "write") is False
    assert is_read_only_tool_invocation("task", {"action": "resume", "resume": "child-1", "prompt": "more"}, "write") is False
    assert is_read_only_tool_invocation("job_output", {"job_id": "j1"}, "write") is True
    assert is_read_only_tool_invocation("task", {"action": "start", "prompt": "do"}, "write") is False
    assert is_read_only_tool_invocation("task", {"action": "steer", "resume": "child-1", "prompt": "stop"}, "write") is False
    assert is_read_only_tool_invocation("task", {"action": "worktree", "worktree_action": "merge"}, "write") is False
    assert is_read_only_tool_invocation("run_shell", {"command": "echo hi"}, "write") is False


def test_crash_after_user_turn_commit_replay_is_idempotent(monkeypatch, tmp_path):
    import agent_loop
    from runtime_v2 import RuntimeModelProjection, RuntimeUiProjection

    class _SessionManager:
        sessions_dir = tmp_path

        def _apply_appended_ui_event_side_effects(self, session_id, event):
            pass

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    state = {"session_id": "s-crash", "_runtime_v2_run_id": "run-1"}
    message = agent_loop.UserMessage(content="durable followup")

    assert agent_loop._runtime_v2_commit_user_turn(
        state,
        message,
        ui_content="durable followup",
        ui_type="user_steer",
        operation_id="steer-op",
        ui_metadata={"client_id": "client-op", "steer_mode": "append"},
    ) is True
    assert state["_last_user_turn_was_deduplicated"] is False

    # Simulate process loss after the atomic commit but before inbox ack.
    replay_state = {"session_id": "s-crash", "_runtime_v2_run_id": "run-2"}
    assert agent_loop._runtime_v2_commit_user_turn(
        replay_state,
        message,
        ui_content="durable followup",
        ui_type="user_steer",
        operation_id="steer-op",
        ui_metadata={"client_id": "client-op", "steer_mode": "append"},
    ) is True
    assert replay_state["_last_user_turn_was_deduplicated"] is True
    projected = RuntimeModelProjection(tmp_path).read_message_dicts("s-crash")
    assert [row["content"] for row in projected if row.get("type") in {"human", "user"}] == ["durable followup"]
    ui_event = RuntimeUiProjection(tmp_path).read_ui_events("s-crash")[0]
    assert ui_event["type"] == "user_steer"
    assert ui_event["steer_id"] == "steer-op"
    assert ui_event["client_id"] == "client-op"
    assert ui_event["steer_mode"] == "append"


def test_claim_cancel_race_has_single_winner(monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    steer_id = agent_loop.enqueue_session_steer("s-race", "race", client_id="race-client")["item"]["id"]
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait()
        return agent_loop._claim_session_steers("s-race", "run-race")

    def cancel():
        barrier.wait()
        return agent_loop.remove_session_steer("s-race", steer_id=steer_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed_future = pool.submit(claim)
        cancelled_future = pool.submit(cancel)
        claimed = claimed_future.result()
        cancelled = cancelled_future.result()

    final_state = agent_loop.get_session_steer("s-race", steer_id=steer_id)["item"]["state"]
    assert (bool(claimed), bool(cancelled.get("ok"))) in {(True, False), (False, True)}
    assert final_state in {"claimed", "cancelled"}


def test_deferred_write_tool_wait_preserves_result_before_steer(monkeypatch):
    import agent_loop

    checks = 0

    async def check(state, emit, stage):
        nonlocal checks
        checks += 1

    async def irreversible_write():
        await asyncio.sleep(0)
        return {"type": "tool", "result": "written"}

    monkeypatch.setattr(agent_loop, "_raise_if_steer_requested", check)
    result = asyncio.run(agent_loop._await_steerable(
        {"session_id": "s-write"}, irreversible_write(), None, "tool", defer_steer=True
    ))
    assert result["result"] == "written"
    assert checks == 1


def test_tool_steer_policy_does_not_claim_irreversible_rollback():
    import agent_loop

    assert agent_loop._tool_steer_policy("read_file") == {
        "interruptibility": "safe", "side_effect": "none"
    }
    assert agent_loop._tool_steer_policy("task")["interruptibility"] == "cooperative"
    assert agent_loop._tool_steer_policy("write_file") == {
        "interruptibility": "non_interruptible", "side_effect": "irreversible"
    }


def test_non_interruptible_tool_exposes_deferred_state_until_safe_point(monkeypatch, tmp_path):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    async def slow_write():
        await asyncio.sleep(0.16)
        return "done"

    async def scenario():
        waiting = asyncio.create_task(agent_loop._await_steerable(
            {"session_id": "s-deferred", "stream_events": []}, slow_write(), None, "tool", poll_sec=0.02, defer_steer=True
        ))
        await asyncio.sleep(0.03)
        item = agent_loop.enqueue_session_steer(
            "s-deferred", "change direction", client_id="defer-client", mode="interrupt"
        )["item"]
        await asyncio.sleep(0.07)
        during = agent_loop.get_session_steer("s-deferred", steer_id=item["id"])["item"]["state"]
        result = await waiting
        after = agent_loop.get_session_steer("s-deferred", steer_id=item["id"])["item"]["state"]
        return during, result, after

    during, result, after = asyncio.run(scenario())
    assert (during, result, after) == ("deferred", "done", "interrupting")


def test_user_turn_commit_failure_never_acknowledges_steer(monkeypatch, tmp_path):
    import pytest
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    item = agent_loop.enqueue_session_steer("s-fail", "must survive", client_id="fail-client")["item"]

    def fail_commit(*args, **kwargs):
        raise RuntimeError("injected commit failure")

    monkeypatch.setattr(agent_loop, "_runtime_v2_commit_user_turn", fail_commit)
    state = {
        "session_id": "s-fail",
        "_runtime_v2_run_id": "run-fail",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    with pytest.raises(RuntimeError, match="injected commit failure"):
        asyncio.run(agent_loop._consume_steer_messages(state))

    failed = agent_loop.get_session_steer("s-fail", steer_id=item["id"])["item"]
    assert failed["state"] == "failed"
    assert failed.get("consumed_at") is None


def test_steer_closure_keeps_incomplete_call_and_assistant_text():
    import agent_loop

    assistant = agent_loop.AssistantMessage(
        content="already streamed response",
        tool_calls=[
            {"name": "read_file", "args": {"path": "a"}, "id": "done"},
            {"name": "run_shell", "args": {"command": "sleep"}, "id": "running"},
        ],
        additional_kwargs={"reasoning_content": "already streamed reasoning"},
    )
    completed = agent_loop.ToolMessage(content="file contents", tool_call_id="done")

    from runtime_v2.execution_journal import close_unfinished_calls
    trimmed, added = close_unfinished_calls([assistant, completed], [
        {"tool_call_id": "running", "executed": True, "output": "partial"}])

    assert len(added) == 1
    assert len(trimmed) == 3
    assert trimmed[0].content == "already streamed response"
    assert [call["id"] for call in trimmed[0].tool_calls] == ["done", "running"]
    assert trimmed[1].tool_call_id == "done"
    assert trimmed[2].tool_call_id == "running" and "partial" in trimmed[2].content


def test_drop_orphan_tool_messages_preserves_only_direct_matching_results():
    import agent_loop

    assistant = agent_loop.AssistantMessage(
        content="",
        tool_calls=[{"name": "read_file", "args": {}, "id": "call-1"}],
    )
    messages = [
        agent_loop.SystemMessage(content="boundary"),
        agent_loop.ToolMessage(content="legacy orphan", tool_call_id="old-call"),
        assistant,
        agent_loop.ToolMessage(content="valid", tool_call_id="call-1"),
        agent_loop.ToolMessage(content="extra orphan", tool_call_id="extra"),
        agent_loop.UserMessage(content="continue"),
    ]

    clean, dropped = agent_loop._drop_orphan_tool_messages(messages)

    assert dropped == [1, 4]
    assert [type(item).__name__ for item in clean] == [
        "SystemMessage",
        "AssistantMessage",
        "ToolMessage",
        "UserMessage",
    ]


def test_invalid_assistant_history_drops_empty_retry_and_malformed_tool_turn():
    import agent_loop

    history = [
        agent_loop.UserMessage(content="Investigate the issue"),
        agent_loop.AssistantMessage(content="", additional_kwargs={"reasoning_content": "hidden"}),
        agent_loop.AssistantMessage(
            content=" what are you doing\n\n",
            tool_calls=[{"name": "", "id": "", "args": {"command": "python scan.py"}}],
        ),
        agent_loop.ToolMessage(content="Unknown or unavailable tool: ", tool_call_id=""),
        agent_loop.UserMessage(content="Continue"),
    ]

    clean, changed = agent_loop._remove_invalid_assistant_history(history)

    assert changed is True
    assert [type(item).__name__ for item in clean] == ["UserMessage", "UserMessage"]
    assert [item.content for item in clean] == ["Investigate the issue", "Continue"]


def test_invalid_assistant_history_keeps_only_identifiable_executed_calls():
    import agent_loop

    history = [
        agent_loop.AssistantMessage(
            content="Checking files",
            tool_calls=[
                {"name": "read_file", "id": "valid-1", "args": {"path": "a"}},
                {"name": "", "id": "", "args": {"command": "oops"}},
            ],
        ),
        agent_loop.ToolMessage(content="file data", tool_call_id="valid-1"),
        agent_loop.ToolMessage(content="invalid result", tool_call_id=""),
    ]

    clean, changed = agent_loop._remove_invalid_assistant_history(history)

    assert changed is True
    assert [call["id"] for call in clean[0].tool_calls] == ["valid-1"]
    assert len(clean) == 2
    assert clean[1].tool_call_id == "valid-1"


def test_outgoing_detection_persists_orphan_cleanup(monkeypatch):
    import agent_loop

    persisted = []
    monkeypatch.setattr(
        agent_loop,
        "_persist_state_with_model_replace",
        lambda state, messages, reason: persisted.append((state, messages, reason)),
    )
    history = [
        agent_loop.SystemMessage(content="Conversation truncated."),
        agent_loop.ToolMessage(content="orphan", tool_call_id="missing"),
        agent_loop.UserMessage(content="continue"),
    ]

    state = {
        "session_id": "session-1",
        "work_messages": [],
        "llm_history": history,
        "key_context": "facts",
    }
    _work, clean = agent_loop._persist_orphan_cleanup_after_outgoing_detection(
        state, [], history
    )

    assert not any(isinstance(item, agent_loop.ToolMessage) for item in clean)
    assert persisted and persisted[0][2] == "sanitize_orphan_tools_before_api"

def test_runtime_v2_model_history_prefers_projection(monkeypatch):
    import agent_loop

    monkeypatch.setattr(agent_loop, "session_manager", _NoLegacySessionManager())
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_model_history_dicts", lambda _sid: [
        {"type": "user", "content": "hello"},
    ])

    messages = agent_loop._load_model_history_dicts_v2_primary("s1", reconcile_legacy=True)

    assert messages == [{"type": "user", "content": "hello"}]


def test_runtime_v2_model_history_empty_projection_does_not_fallback_legacy(monkeypatch):
    import agent_loop

    monkeypatch.setattr(agent_loop, "session_manager", _NoLegacySessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_model_history_dicts", lambda _sid: [])

    messages = agent_loop._load_model_history_dicts_v2_primary("s1", reconcile_legacy=True)

    assert messages == []


def test_runtime_v1_model_history_keeps_legacy_fallback(monkeypatch):
    import agent_loop

    calls = []

    class _SessionManager:
        def reconcile_llm_work_to_ui_user_count(self, session_id, include_work=False):
            calls.append(("reconcile", session_id, include_work))

        def _load_llm_history(self, session_id):
            calls.append(("load", session_id))
            return [{"type": "user", "content": "legacy"}]

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: False)

    messages = agent_loop._load_model_history_dicts_v2_primary("s1", reconcile_legacy=True)

    assert messages == [{"type": "user", "content": "legacy"}]
    assert calls == [("reconcile", "s1", False), ("load", "s1")]


def test_runtime_v2_context_token_compute_uses_projection_not_legacy(monkeypatch):
    import agent_loop

    captured = {}

    class _SessionManager:
        sessions_dir = Path("unused")

        def get_or_create_session(self, session_id):
            raise AssertionError("Runtime V2 context token compute must not read legacy session history")

    def fake_estimate(session_id, messages, key_context, prompt_language, tools=None):
        captured["session_id"] = session_id
        captured["messages"] = messages
        captured["key_context"] = key_context
        captured["prompt_language"] = prompt_language
        captured["tools"] = tools
        return 123, "provider_calibrated"

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_model_history_dicts", lambda _sid: [
        {"type": "user", "content": "hello"},
    ])
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_context_summary", lambda _sid: "summary")
    monkeypatch.setattr(agent_loop, "get_context_token_mode", lambda: "hybrid")
    monkeypatch.setattr(agent_loop, "estimate_hybrid_input_tokens_for_llm_history", fake_estimate)
    monkeypatch.setattr(agent_loop, "resolve_executor_config_for_session", lambda _sid: (None, "m", 1024, 4096))
    monkeypatch.setattr(
        agent_loop,
        "compute_context_breakdown_for_llm_history",
        lambda *_args, **_kwargs: {"system_tokens": 7, "tools_tokens": 11, "message_tokens": 105},
    )

    tool_definitions = [{"type": "function", "function": {"name": "demo"}}]
    result = agent_loop.compute_context_tokens_for_session("s1", tool_definitions)

    assert result == {
        "ok": True,
        "estimated": 123,
        "threshold": 4096,
        "model": "m",
        "source": "runtime_v2_projection",
        "token_source": "provider_calibrated",
        "token_mode": "hybrid",
        "breakdown": {"system_tokens": 7, "tools_tokens": 11, "message_tokens": 105},
    }
    assert captured["session_id"] == "s1"
    assert captured["messages"][0].content == "hello"
    assert captured["key_context"] == "summary"
    assert captured["tools"] == tool_definitions


def test_react_resolves_model_config_at_each_llm_boundary():
    source = (APP_DIR / "agent_loop.py").read_text(encoding="utf-8")
    react_source = source.split("async def _react_node_once", 1)[1].split(
        "async def react_node", 1
    )[0]
    loop_source = react_source.split("while iter_count < max_react_iter:", 1)[1]

    assert 'resolve_executor_config_for_session(state["session_id"])' in loop_source
    assert "run_executor_config" not in react_source
    assert "resolve_model_config_reuse" not in react_source
    assert '_pre_api_timing_mark(pre_api_timings, "resolve_model_config"' in loop_source


def test_runtime_v2_run_key_context_uses_snapshot_not_legacy(monkeypatch):
    import agent_loop

    monkeypatch.setattr(agent_loop, "session_manager", _NoLegacySessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_context_summary", lambda _sid: "summary")

    assert agent_loop._load_key_context_for_run("s1") == "summary"


def test_runtime_v1_run_key_context_keeps_legacy_migration(monkeypatch):
    import agent_loop

    calls = []

    class _SessionManager:
        def _load_key_context(self, session_id):
            calls.append(("load", session_id))
            return "legacy"

        def migrate_todo_plan_off_key_context(self, session_id, key_context):
            calls.append(("migrate", session_id, key_context))
            return "migrated"

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: False)

    assert agent_loop._load_key_context_for_run("s1") == "migrated"
    assert calls == [("load", "s1"), ("migrate", "s1", "legacy")]


def test_agent_loop_does_not_auto_backfill_v2_model_history_from_legacy():
    source = (APP_DIR / "agent_loop.py").read_text(encoding="utf-8")

    assert "legacy_model_sync_on_read" not in source
    assert "legacy_model_sync_on_continuation" not in source
    assert ".ensure_backfilled_from_legacy(" not in source
    assert ".sync_from_legacy_if_needed(" not in source


def test_runtime_v2_run_does_not_load_work_messages(monkeypatch):
    import agent_loop

    class _SessionManager:
        def _load_work_messages(self, session_id):
            raise AssertionError("Runtime V2 run setup must not load work_messages")

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)

    assert agent_loop._load_work_history_dicts_for_run("s1") == []


def test_runtime_v2_lazy_work_materialize_is_noop(monkeypatch):
    import agent_loop

    class _SessionManager:
        def _load_work_messages(self, session_id):
            raise AssertionError("Runtime V2 lazy materialize must not read work_messages")

    msg = agent_loop.UserMessage(content="current")
    state = {
        "session_id": "s1",
        "work_messages": [msg],
        "_lazy_prepend_work_messages": True,
    }

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)

    agent_loop._materialize_lazy_work_messages(state)

    assert state["work_messages"] == [msg]
    assert state["work_messages"][0].content == "current"
    assert "_lazy_prepend_work_messages" not in state


def test_runtime_v2_todo_sync_uses_snapshot_not_legacy(monkeypatch, tmp_path):
    import agent_harness
    from runtime_v2 import RuntimeMirror

    monkeypatch.setenv("RUNTIME_VERSION", "2")
    RuntimeMirror(tmp_path).mirror_ui_event(
        "s1",
        {
            "type": "todo_plan",
            "items": [{"id": "1", "text": "from snapshot", "status": "in_progress"}],
            "has_plan": True,
            "done": 0,
            "total": 1,
        },
    )

    class _SessionManager:
        sessions_dir = tmp_path

        def load_todo_plan(self, session_id):
            raise AssertionError("Runtime V2 todo sync must not read legacy todo_plan.md")

    monkeypatch.setattr(agent_harness, "session_manager", _SessionManager())

    manager = agent_harness.TodoManager()
    manager.sync_session_from_key_context("s1", "")

    assert manager._by_session["s1"] == [
        {"id": "1", "text": "from snapshot", "status": "in_progress"}
    ]


def test_runtime_v2_todo_update_does_not_write_legacy_file(monkeypatch, tmp_path):
    import agent_harness

    monkeypatch.setenv("RUNTIME_VERSION", "2")

    class _SessionManager:
        sessions_dir = tmp_path

        def save_todo_plan(self, *args, **kwargs):
            raise AssertionError("Runtime V2 todo update must not write legacy todo_plan.md")

    monkeypatch.setattr(agent_harness, "session_manager", _SessionManager())

    manager = agent_harness.TodoManager()
    result = manager.update_for_session(
        "s1",
        [{"id": "1", "text": "keep in runtime snapshot", "status": "pending"}],
    )

    assert "keep in runtime snapshot" in result
    assert manager._by_session["s1"] == [
        {"id": "1", "text": "keep in runtime snapshot", "status": "pending"}
    ]


def test_runtime_v2_todo_active_check_uses_run_start_snapshot(monkeypatch):
    import agent_harness

    manager = agent_harness.TodoManager()
    manager._by_session["active"] = [
        {"id": "1", "text": "already synchronized", "status": "in_progress"}
    ]
    manager._by_session["done"] = [
        {"id": "1", "text": "finished", "status": "completed"}
    ]
    monkeypatch.setattr(
        manager,
        "_load_runtime_v2_items",
        lambda _sid: (_ for _ in ()).throw(
            AssertionError("per-round active check must not read Runtime V2 state")
        ),
    )

    assert manager.has_active_plan("active") is True
    assert manager.has_active_plan("done") is False
    assert manager.has_active_plan("missing") is False


def test_pre_api_total_excludes_nested_diagnostic_spans():
    import agent_loop

    timings = {
        "before_round": 120,
        "before_round_callback": 110,
        "before_round_lookup": 115,
        "before_round_reminder_persist": 40,
        "static_segments": 30,
        "static_segments_build": 28,
        "turn_cache": 5,
        "build_messages": 35,
        "tool_registry_cache_hit": 20,
        "tool_registry_revision": 18,
        "token_estimate": 10,
        "post_config_setup": 200,
        "context_tokens_emit": 160,
        "context_policy_decision": 30,
        "context_policy_run": 20,
        "resolve_model_config": 50,
        "model_config_client": 20,
        "model_config_language": 10,
        "model_config_request_context": 15,
        "model_config_compaction": 5,
        "model_config_thread_cpu": 7,
    }

    assert agent_loop._pre_api_timing_total(timings) == 435
    timings.update(tool_registry_total=4200, tool_registry_unattributed=4180)
    assert agent_loop._pre_api_timing_total(timings) == 4615


def test_todo_accepts_multiple_in_progress_items(monkeypatch, tmp_path):
    import agent_harness

    monkeypatch.setenv("RUNTIME_VERSION", "1")

    class _SessionManager:
        sessions_dir = tmp_path

        def save_todo_plan(self, *args, **kwargs):
            pass

    monkeypatch.setattr(agent_harness, "session_manager", _SessionManager())
    manager = agent_harness.TodoManager()

    result = manager.update_for_session(
        "s1",
        [
            {"id": "1", "text": "parallel task one", "status": "in_progress"},
            {"id": "2", "text": "parallel task two", "status": "in_progress"},
        ],
    )

    assert "parallel task one" in result
    assert "parallel task two" in result
    assert len(manager._by_session["s1"]) == 2


def test_todo_update_reminder_starts_after_twenty_rounds_and_repeats_every_five():
    source = (ROOT / "plugins/session-todo/runtime.py").read_text(encoding="utf-8")
    assert "rounds < 25" in source
    assert "(rounds - 25) % 5" in source
    assert '"before_round": before_round' in source


def test_workflow_round_reminder_mapping_type_is_imported():
    import agent_loop

    assert agent_loop.Mapping is not None


def test_tool_review_context_survives_workflow_plugin_extraction(monkeypatch):
    import agent_loop

    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: False)
    state = {
        "session_id": "review-session",
        "_submitted_user_input": "original question",
        "_tool_review_assistant_context": [],
        "_tool_review_user_followups": [],
    }

    agent_loop._capture_tool_review_assistant_context(
        state, "private reasoning", "assistant response"
    )
    agent_loop._capture_tool_review_user_followup(state, "follow-up question")
    context = agent_loop._build_tool_review_context(state, {"command": "echo ok"})

    assert context == {
        "initial_user_question": "original question",
        "user_followups": ["follow-up question"],
        "assistant_context": [
            {"kind": "reasoning", "content": "private reasoning"},
            {"kind": "response", "content": "assistant response"},
        ],
        "tool_arguments": {"command": "echo ok"},
    }


def test_tool_review_context_reads_tail_when_it_contains_current_user(monkeypatch):
    import agent_loop

    class Event:
        def __init__(self, event_type, content):
            self.type = event_type
            self.run_id = "run-1"
            self.payload = {"content": content}

    class EventLog:
        def read_tail_window(self, session_id, *, max_bytes, max_events):
            assert session_id == "s1"
            assert max_bytes == 4 * 1024 * 1024
            assert max_events == 4000
            return [
                Event("user_turn_committed", "current question"),
                Event("model_assistant", "current response"),
            ], False

        def iter_events(self, _session_id):
            raise AssertionError("a sufficient tail window must not trigger a full read")

    class Ops:
        event_log = EventLog()

    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_runtime_v2_react_history_ops", lambda: Ops())

    assert agent_loop._tool_review_conversation_from_events("s1") == {
        "initial_user_question": "current question",
        "user_followups": [],
        "assistant_context": [{"kind": "response", "content": "current response"}],
    }


def test_tool_review_context_falls_back_when_tail_has_no_user(monkeypatch):
    import agent_loop

    class Event:
        def __init__(self, event_type, content):
            self.type = event_type
            self.run_id = "run-1"
            self.payload = {"content": content}

    class EventLog:
        full_reads = 0

        def read_tail_window(self, _session_id, *, max_bytes, max_events):
            return [Event("model_assistant", "tail only")], False

        def iter_events(self, _session_id):
            self.full_reads += 1
            return iter([
                Event("user_turn_committed", "current question"),
                Event("model_assistant", "current response"),
            ])

    event_log = EventLog()

    class Ops:
        pass

    Ops.event_log = event_log
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_runtime_v2_react_history_ops", lambda: Ops())

    context = agent_loop._tool_review_conversation_from_events("s1")

    assert event_log.full_reads == 1
    assert context["initial_user_question"] == "current question"


def test_runtime_v2_persist_does_not_save_legacy_histories(monkeypatch, tmp_path):
    import agent_loop
    from runtime_v2 import SnapshotStore

    class _SessionManager:
        sessions_dir = None

        def update_session(self, *args, **kwargs):
            raise AssertionError("Runtime V2 persist must not write work_messages")

        def _save_llm_history(self, *args, **kwargs):
            raise AssertionError("Runtime V2 persist must not save legacy llm_history")

        def _save_work_messages(self, *args, **kwargs):
            raise AssertionError("Runtime V2 persist must not save legacy work_messages")

        def _save_key_context(self, *args, **kwargs):
            raise AssertionError("Runtime V2 persist must not save legacy key_context")

        def _save_dialogue_history(self, *args, **kwargs):
            raise AssertionError("Runtime V2 persist must not save legacy dialogue_history")

        def dialogue_dicts_from_ui_events_file(self, session_id):
            raise AssertionError("Runtime V2 persist must not read legacy ui_events for dialogue_history")

    manager = _SessionManager()
    manager.sessions_dir = tmp_path
    monkeypatch.setattr(agent_loop, "session_manager", manager)
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)

    agent_loop._persist_session_messages(
        {
            "session_id": "s1",
            "work_messages": [agent_loop.UserMessage(content="legacy")],
            "llm_history": [agent_loop.UserMessage(content="hello")],
            "key_context": "runtime v2 context",
        }
    )

    snapshot = SnapshotStore(tmp_path).read("s1")
    summary = snapshot.get("context", {}).get("summary", {})
    assert summary.get("summary") == "runtime v2 context"

    event_log_path = tmp_path / "s1" / "events.jsonl"
    before_events = event_log_path.read_text(encoding="utf-8")
    agent_loop._persist_session_messages(
        {
            "session_id": "s1",
            "work_messages": [agent_loop.UserMessage(content="legacy")],
            "llm_history": [agent_loop.UserMessage(content="hello")],
            "key_context": "runtime v2 context",
        }
    )
    after_events = event_log_path.read_text(encoding="utf-8")
    assert after_events == before_events


def test_runtime_v2_continuation_empty_projection_does_not_reconcile(monkeypatch):
    import agent_loop

    monkeypatch.setattr(agent_loop, "session_manager", _NoLegacySessionManager())
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_model_history_dicts", lambda _sid: [])
    monkeypatch.setattr(agent_loop, "_load_runtime_v2_context_summary", lambda _sid: "")
    monkeypatch.setattr(agent_loop, "setup_logging", lambda *args, **kwargs: None)

    async def collect():
        out = []
        async for ev in agent_loop.astream_events_continuation(
            "s1",
            require_pending_subagents=False,
        ):
            out.append(ev)
        return out

    import asyncio

    assert asyncio.run(collect()) == []


def test_title_worker_uses_title_generator_for_new_session(monkeypatch):
    import agent_loop

    names = []
    calls = []

    class _SessionManager:
        def _load_metadata(self, session_id):
            return {"name": "新会话"}

        def set_session_name(self, session_id, title):
            names.append((session_id, title))

    def fake_generate_title(session_id, first_user, final_response):
        prompt = f"Q:{first_user}\nA:{final_response}"
        calls.append((prompt, list(state["stream_events"])))
        return "model title", {"prompt_tokens": 3, "completion_tokens": 2}

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    # A bundled workflow captures its host on first activation. Do not leave
    # this minimal fake registered for subsequent streaming tests.
    monkeypatch.setattr(agent_loop, "_session_workflow_is_active_for_title", lambda _sid: False)
    monkeypatch.setattr(agent_loop, "load_prompt_template", lambda name: "Q:{first_user}\nA:{final_response}")
    monkeypatch.setattr(agent_loop, "_generate_session_title_with_diagnostics", fake_generate_title)
    monkeypatch.setattr(agent_loop, "_persist_session_messages_with_model_replace", lambda *args, **kwargs: None)

    state = {
        "session_id": "s1",
        "dialogue": [agent_loop.UserMessage(content="hello world from user")],
        "work_messages": [],
        "llm_history": [],
        "stream_events": [],
        "final_response": "done",
        "final_printed": False,
        "llm_calls": [],
    }

    out = agent_loop.finish(state)

    assert out["final_printed"] is True
    assert out["stream_events"][-1] == {"type": "final", "content": "done"}
    assert calls == []
    assert names == []

    agent_loop._run_session_title_generation("s1", "hello world from user", "done")

    assert calls == [("Q:hello world from user\nA:done", [{"type": "final", "content": "done"}])]
    assert names == [("s1", "model title")]


def test_title_worker_uses_first_persisted_user_and_latest_persisted_final(monkeypatch):
    import agent_loop

    calls = []
    names = []

    class _SessionManager:
        def _load_metadata(self, _session_id):
            return {"name": "New Session"}

        def _load_ui_events_for_active_runtime(self, _session_id):
            return [
                {"type": "user", "content": "original request"},
                {"type": "final", "content": "intermediate answer"},
                {"type": "user_steer", "content": "follow-up request"},
                {"type": "final", "content": "latest goal answer"},
            ]

        def set_session_name(self, session_id, title):
            names.append((session_id, title))

    def fake_generate_title(session_id, first_user, final_response):
        calls.append((session_id, first_user, final_response))
        return "stable title", None

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_session_workflow_is_active_for_title", lambda _sid: False)
    monkeypatch.setattr(agent_loop, "_generate_session_title_with_diagnostics", fake_generate_title)

    agent_loop._run_session_title_generation(
        "s-title-inputs",
        "follow-up request",
        "intermediate answer",
    )

    assert calls == [("s-title-inputs", "original request", "latest goal answer")]
    assert names == [("s-title-inputs", "stable title")]


def test_title_first_user_fallback_uses_dialogue_head_not_current_user_input():
    import agent_loop

    state = {
        "dialogue": [
            agent_loop.UserMessage(content="original request"),
            agent_loop.UserMessage(content="follow-up request"),
        ],
        "user_input": "follow-up request",
    }

    assert agent_loop._first_user_text_for_title(state) == "original request"


def test_title_generation_waits_while_goal_is_active(monkeypatch):
    import agent_loop

    monkeypatch.setattr(agent_loop, "_session_workflow_is_active_for_title", lambda _sid: True)
    state = {
        "session_id": "s-active-goal",
        "dialogue": [agent_loop.UserMessage(content="original request")],
        "user_input": "follow-up request",
        "final_response": "intermediate goal answer",
    }

    assert agent_loop.schedule_session_title_generation(state) is False


def test_generated_session_title_strips_leading_think_block():
    import agent_loop

    assert agent_loop._normalize_generated_session_title(
        "<think>The user wants a diagnostic title</think>\n修复会话标题"
    ) == "修复会话标题"
    assert agent_loop._normalize_generated_session_title(
        "<think>The user wants a diagnostic title"
    ) == ""


def test_title_generation_switches_model_when_response_is_truncated(monkeypatch):
    import agent_loop

    captured = {}

    def complete(messages, **kwargs):
        captured.update(messages=messages, **kwargs)
        assert kwargs["response_validator"]({
            "text": "",
            "status": "incomplete",
            "finish_reason": "length",
        }) is False
        assert kwargs["response_validator"]({
            "text": "仓库七月功能总结",
            "status": "completed",
            "finish_reason": "stop",
        }) is True
        return {
            "text": "仓库七月功能总结",
            "usage": None,
            "status": "completed",
            "finish_reason": "stop",
            "_myagent_candidate": {
                "model": "backup",
                "provider": "openai-compatible",
            },
        }

    monkeypatch.setattr(agent_loop, "load_prompt_template", lambda _name: "{first_user}\n{final_response}")
    monkeypatch.setattr(
        agent_loop,
        "executor_one_shot_complete",
        complete,
    )

    title, usage = agent_loop._generate_session_title_with_diagnostics("s1", "分析仓库", "完成")

    assert title == "仓库七月功能总结"
    assert usage is None
    assert captured["session_id"] == "s1"
    assert captured["purpose"] is agent_loop.LLMRequestPurpose.TITLE
    assert "max_tokens" not in captured
    assert captured["include_candidate_controls"] is False


def test_title_generation_does_not_inject_provider_specific_controls(monkeypatch):
    import agent_loop

    captured = {}

    def complete(_messages, **kwargs):
        captured.update(kwargs)
        return {
            "text": "兼容模型标题",
            "status": "completed",
            "finish_reason": "stop",
        }

    monkeypatch.setattr(agent_loop, "load_prompt_template", lambda _name: "{first_user}\n{final_response}")
    monkeypatch.setattr(
        agent_loop,
        "executor_one_shot_complete",
        complete,
    )

    title, _usage = agent_loop._generate_session_title_with_diagnostics("s1", "用户问题", "回答")

    assert title == "兼容模型标题"
    assert captured["include_candidate_controls"] is False


def test_title_worker_uses_user_text_when_all_models_fail(monkeypatch):
    import agent_loop

    names = []

    class _SessionManager:
        def _load_metadata(self, _session_id):
            return {"name": "新会话"}

        def set_session_name(self, session_id, title):
            names.append((session_id, title))

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_session_workflow_is_active_for_title", lambda _sid: False)
    monkeypatch.setattr(
        agent_loop,
        "_generate_session_title_with_diagnostics",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("all unavailable")),
    )

    agent_loop._run_session_title_generation(
        "s1",
        "分析下仓库改动，总结7月份新增功能",
        "done",
    )

    assert names == [("s1", "分析下仓库改动，总结7月份新增功能"[:100])]


def test_reasoning_polluted_session_title_needs_regeneration():
    import agent_loop

    assert agent_loop._session_title_needs_generation("<think>The user want", "hello")
    assert agent_loop._session_title_needs_generation("is. The conversation", "hello")


def test_finish_does_not_duplicate_prepared_final_event_or_generate_title(monkeypatch):
    import agent_loop

    names = []

    class _SessionManager:
        def _load_metadata(self, session_id):
            return {"name": "新会话"}

        def set_session_name(self, session_id, title):
            names.append((session_id, title))

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "load_prompt_template", lambda name: "{first_user} {final_response}")
    monkeypatch.setattr(agent_loop, "_generate_session_title_with_diagnostics", lambda *args: ("model title", None))
    monkeypatch.setattr(agent_loop, "_persist_session_messages_with_model_replace", lambda *args, **kwargs: None)

    state = {
        "session_id": "s1",
        "dialogue": [agent_loop.UserMessage(content="hello")],
        "work_messages": [],
        "llm_history": [],
        "stream_events": [],
        "final_response": "done",
        "final_printed": False,
        "llm_calls": [],
    }

    agent_loop.prepare_final_event(state)
    assert state["stream_events"] == [{"type": "final", "content": "done"}]

    out = agent_loop.finish(state)

    assert out["final_printed"] is True
    assert out["stream_events"] == [{"type": "final", "content": "done"}]
    assert names == []


def test_astream_finishes_while_title_generation_is_still_running(monkeypatch, tmp_path):
    import agent_loop

    seen = []
    unread_marks = []
    title_call_seen = []
    import threading

    title_started = threading.Event()
    release_title = threading.Event()
    title_done = threading.Event()

    class _SessionManager:
        sessions_dir = tmp_path

        def clear_interrupt(self, *args, **kwargs):
            pass

        def append_ui_event(self, *args, **kwargs):
            pass

        def _load_metadata(self, session_id):
            return {"name": "新会话"}

        def set_session_name(self, *args, **kwargs):
            pass

        def mark_session_unread_result(self, session_id, status="success", run_id=""):
            from runtime_v2.event_log import SessionEventLog
            from runtime_v2.projector import RuntimeProjector

            committed = RuntimeProjector().project(
                SessionEventLog(tmp_path).read_all(session_id)
            )
            assert committed["active_runs"] == []
            unread_marks.append(status)

        def clear_session_unread_result(self, *args, **kwargs):
            pass

    async def fake_run_react(state, emit):
        out = dict(state)
        out["final_response"] = "done"
        return out

    def fake_generate_title(*args):
        title_call_seen.append(list(seen))
        title_started.set()
        release_title.wait(timeout=5)
        title_done.set()
        return "model title", None

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_load_key_context_for_run", lambda session_id: "")
    monkeypatch.setattr(agent_loop, "_load_model_history_dicts_v2_primary", lambda session_id, reconcile_legacy=True: [])
    monkeypatch.setattr(agent_loop, "_load_work_history_dicts_for_run", lambda session_id: [])
    monkeypatch.setattr(agent_loop.session_plan_store, "sync_session_from_key_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_append_model_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_session_messages_with_model_replace", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_run_react_node_off_loop", fake_run_react)
    monkeypatch.setattr(agent_loop, "load_prompt_template", lambda name: "{first_user} {final_response}")
    monkeypatch.setattr(agent_loop, "_generate_session_title_with_diagnostics", fake_generate_title)

    async def collect():
        async for ev in agent_loop.astream_events("hello", session_id="s-final-first"):
            if ev.get("type") == "run_finished":
                from runtime_v2.event_log import SessionEventLog
                from runtime_v2.projector import RuntimeProjector

                committed = RuntimeProjector().project(
                    SessionEventLog(tmp_path).read_all("s-final-first")
                )
                assert committed["active_runs"] == []
            seen.append(ev)

    asyncio.run(collect())

    assert title_started.wait(timeout=2), "title generation should run in the background"
    assert any(ev.get("type") == "run_finished" for ev in seen)
    assert any(ev.get("type") == "final" and ev.get("content") == "done" for ev in seen)
    assert unread_marks == ["success"]
    release_title.set()
    assert title_done.wait(timeout=2)

    from runtime_v2.event_log import SessionEventLog
    from runtime_v2.projector import RuntimeProjector

    snapshot = RuntimeProjector().project(SessionEventLog(tmp_path).read_all("s-final-first"))
    assert snapshot["active_runs"] == []


def test_astream_can_record_initial_ui_message_as_user_steer(monkeypatch, tmp_path):
    import agent_loop

    ui_events = []

    class _SessionManager:
        sessions_dir = tmp_path

        def clear_interrupt(self, *args, **kwargs):
            pass

        def append_ui_event(self, session_id, event):
            ui_events.append((session_id, dict(event)))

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
        async for _ev in agent_loop.astream_events(
            "follow up",
            session_id="s-followup",
            ui_user_event_type="user_steer",
        ):
            pass

    asyncio.run(collect())

    assert ("s-followup", {"type": "user_steer", "content": "follow up", "steer": True}) in ui_events
    assert ("s-followup", {"type": "user", "content": "follow up"}) not in ui_events


def test_model_profile_bound_event_contract():
    """fallback 接管事件：类型/字段/ephemeral 契约（右下角选择器靠它刷新）。"""
    import agent_loop

    event = agent_loop._model_profile_bound_event("sess-1", "p2", "m2")
    assert event["type"] == "model_profile_bound"
    assert event["session_id"] == "sess-1"
    assert event["profile_id"] == "p2"
    assert isinstance(event["model"], str) and event["model"]
    assert event["ephemeral"] is True, "该事件只走事件流与重连快照，不进持久历史"
    assert "content" not in event, "无正文：避免被历史渲染兜底成日志行"


def test_set_fallback_adopted_callback_wiring():
    """接线：支持 setter 的客户端被设置/清空；不支持的客户端静默跳过。"""
    import agent_loop

    class _Client:
        def __init__(self):
            self.callback = None

        def set_fallback_adopted_callback(self, callback):
            self.callback = callback

    client = _Client()
    seen = []
    agent_loop._set_fallback_adopted_callback(
        client, lambda sid, pid, model: seen.append((sid, pid, model))
    )
    assert callable(client.callback)
    client.callback("s", "p", "m")
    assert seen == [("s", "p", "m")]

    agent_loop._set_fallback_adopted_callback(client, None)
    assert client.callback is None

    # 旧客户端（没有 setter/属性）与 setter 抛错都必须被吞掉。
    agent_loop._set_fallback_adopted_callback(object(), lambda *args: None)

    class _Broken:
        def set_fallback_adopted_callback(self, callback):
            raise RuntimeError("boom")

    agent_loop._set_fallback_adopted_callback(_Broken(), lambda *args: None)
