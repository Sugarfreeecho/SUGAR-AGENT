import asyncio
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _install_minimal_session_env(monkeypatch, tmp_path, sid):
    import agent_loop

    session_dir = tmp_path / sid
    session_dir.mkdir(parents=True, exist_ok=True)
    interrupt_state = {"requested": False, "reason": ""}

    class _SessionManager:
        sessions_dir = tmp_path

        def _resolve_session_path(self, session_id):
            p = tmp_path / str(session_id)
            p.mkdir(parents=True, exist_ok=True)
            return p

        def _load_metadata(self, session_id):
            return {"session_id": session_id, "work_dir": str(tmp_path)}

        def is_interrupt_requested(self, session_id, run_id=None):
            return bool(interrupt_state["requested"])

        def get_interrupt_reason(self, session_id):
            return interrupt_state["reason"]

        def claim_pending_subagent_notifications(self, *args, **kwargs):
            return []

        def resolve_pending_subagent_claim(self, *args, **kwargs):
            return None

        def save_key_context(self, session_id, content):
            pass

        def load_key_context(self, session_id):
            return ""

        def _apply_appended_ui_event_side_effects(self, session_id, event):
            pass

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    return interrupt_state, session_dir


def test_keepalive_wait_defers_interrupt_steer_and_allows_withdraw(monkeypatch, tmp_path):
    import agent_loop

    sid = "s-keepalive-defer"
    _install_minimal_session_env(monkeypatch, tmp_path, sid)
    control = agent_loop._SteerRunControl(sid, "run-1")
    monkeypatch.setattr(agent_loop, "_state_run_has_write_fence", lambda _state: True)
    state = {"session_id": sid, "_steer_control": control, "stream_events": []}

    started = threading.Event()
    release = threading.Event()

    def slow_compact():
        started.set()
        release.wait(5)
        return "compacted-ok"

    async def scenario():
        waiter = asyncio.create_task(
            agent_loop._await_thread_with_sse_keepalive(
                slow_compact, state, None, interval_sec=10.0, defer_steer=True
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.01)

        first = agent_loop.enqueue_session_steer(
            sid, "first steer", client_id="c-1", mode="interrupt"
        )["item"]
        control.abort("steer")
        await asyncio.sleep(0.1)
        first_during = agent_loop.get_session_steer(sid, steer_id=first["id"])["item"]["state"]

        second = agent_loop.enqueue_session_steer(
            sid, "second steer", client_id="c-2", mode="interrupt"
        )["item"]
        await asyncio.sleep(0.1)
        second_during = agent_loop.get_session_steer(sid, steer_id=second["id"])["item"]["state"]

        # Withdrawing a deferred steer must succeed while compaction is running.
        withdrawn = agent_loop.remove_session_steer(sid, steer_id=second["id"])
        release.set()
        result = await waiter
        first_after = agent_loop.get_session_steer(sid, steer_id=first["id"])["item"]["state"]
        second_after = agent_loop.get_session_steer(sid, steer_id=second["id"])["item"]["state"]
        return result, first_during, second_during, withdrawn["ok"], first_after, second_after

    result, first_during, second_during, withdraw_ok, first_after, second_after = asyncio.run(scenario())
    assert result == "compacted-ok"
    assert first_during == "deferred"
    assert second_during == "deferred"
    assert withdraw_ok is True
    assert first_after == "interrupting"
    assert second_after == "cancelled"


def test_keepalive_wait_with_defer_steer_still_honors_explicit_stop(monkeypatch, tmp_path):
    import agent_loop

    sid = "s-keepalive-stop"
    interrupt_state, _ = _install_minimal_session_env(monkeypatch, tmp_path, sid)
    control = agent_loop._SteerRunControl(sid, "run-stop")
    monkeypatch.setattr(agent_loop, "_state_run_has_write_fence", lambda _state: True)
    state = {"session_id": sid, "_steer_control": control, "stream_events": []}

    started = threading.Event()
    release = threading.Event()

    def slow_work():
        started.set()
        release.wait(5)
        return "never"

    async def scenario():
        waiter = asyncio.create_task(
            agent_loop._await_thread_with_sse_keepalive(
                slow_work, state, None, interval_sec=10.0, defer_steer=True
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.01)
        interrupt_state["requested"] = True
        try:
            with pytest.raises(asyncio.CancelledError):
                await waiter
        finally:
            release.set()

    asyncio.run(scenario())


def test_context_manage_policy_is_non_interruptible():
    import agent_loop

    assert agent_loop._tool_steer_policy("context_manage") == {
        "interruptibility": "non_interruptible",
        "side_effect": "reversible",
    }


def _patch_minimal_react_harness(monkeypatch, tmp_path, sid, *, turns, runtime_v2_primary=False):
    import agent_loop
    import agent_openai
    import agent_tools
    import tool_registry as tool_registry_mod

    _install_minimal_session_env(monkeypatch, tmp_path, sid)
    control = agent_loop._SteerRunControl(sid, "run-1")
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: runtime_v2_primary)
    monkeypatch.setattr(agent_loop, "_state_run_has_write_fence", lambda _state: True)
    monkeypatch.setattr(agent_loop, "_persist_state", lambda _state: None)
    monkeypatch.setattr(agent_loop, "_persist_state_with_model_replace", lambda *_a, **_kw: None)
    monkeypatch.setattr(agent_loop, "_persist_state_with_model_append", lambda *_a, **_kw: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_append_model_message", lambda *_a, **_kw: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_checkpoint_context_tokens", lambda *_a, **_kw: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_commit_user_turn", lambda *_a, **_kw: True)
    monkeypatch.setattr(agent_loop, "_restore_execution_context", lambda _state: None)
    monkeypatch.setattr(agent_loop, "_flush_file_tool_reviews", lambda *_a, **_kw: asyncio.sleep(0))
    monkeypatch.setattr(agent_loop, "_emit_live_metrics", lambda *_a, **_kw: asyncio.sleep(0))
    monkeypatch.setattr(agent_loop, "_prune_stream_ephemeral", lambda *_a, **_kw: asyncio.sleep(0))
    monkeypatch.setattr(agent_loop, "_capture_tool_review_assistant_context", lambda *_a, **_kw: None)
    monkeypatch.setattr(agent_loop, "compute_context_breakdown_for_llm_history", lambda *_a, **_kw: {})
    monkeypatch.setattr(agent_loop, "auto_length_strategy_status_line", lambda base, **_kw: base)
    monkeypatch.setattr(agent_loop, "EXECUTOR_STREAM", False)
    fake_client = SimpleNamespace(current_candidate=lambda: {"model": "test-model", "input_modalities": ["text"]})
    monkeypatch.setattr(
        agent_loop,
        "resolve_executor_config_for_session",
        lambda _sid: (fake_client, "test-model", 512, 1000),
    )
    monkeypatch.setattr(
        agent_loop,
        "apply_model_concurrency_for_session_run",
        lambda _sid, c, m, mo, cw, lease=None: (c, m, mo, cw, None, None),
    )
    monkeypatch.setattr(agent_loop, "executor_runtime_snapshot_for_session", lambda _sid: {"context_window": 1000})
    monkeypatch.setattr(agent_loop, "_inject_plugin_context_step", lambda *_a, **_kw: asyncio.sleep(0))
    monkeypatch.setattr(agent_openai, "_client_input_modalities", lambda _c: ["text"])
    monkeypatch.setattr(
        agent_loop,
        "_dispatch_state_hook",
        lambda *_a, **_kw: asyncio.sleep(
            0, result=SimpleNamespace(blocked=False, should_pause=False, requires_approval=False, updated_input=None, additional_context="")
        ),
    )
    monkeypatch.setattr(
        agent_loop,
        "_prepare_react_iteration",
        lambda *_a, **_kw: asyncio.sleep(0, result=(None, False)),
    )
    monkeypatch.setattr(
        agent_loop,
        "_workflow_callbacks",
        lambda: SimpleNamespace(
            call=lambda *_a, **_kw: None,
            call_async=lambda *_a, **_kw: asyncio.sleep(0, result=None),
        ),
    )
    monkeypatch.setattr(
        agent_loop,
        "execution_metrics",
        SimpleNamespace(
            record_phase=lambda *_a, **_kw: None,
            record_request=lambda *_a, **_kw: None,
            record_tool=lambda *_a, **_kw: None,
            record_run_fields=lambda *_a, **_kw: None,
        ),
    )
    monkeypatch.setattr(agent_tools, "OPENAI_TOOL_DEFINITIONS", [
        d for d in agent_tools.OPENAI_TOOL_DEFINITIONS
        if (d.get("function") or {}).get("name") == "context_manage"
    ])

    llm_calls = []

    def fake_chat_completion(_client, _model, messages, **_kwargs):
        llm_calls.append(list(messages))
        idx = len(llm_calls) - 1
        turn = turns[idx] if idx < len(turns) else turns[-1]
        return SimpleNamespace(
            model="test-model",
            choices=[SimpleNamespace(message=turn, finish_reason="stop", stop_reason=None)],
            usage=None,
        )

    monkeypatch.setattr(agent_loop, "chat_completion", fake_chat_completion)
    monkeypatch.setattr(agent_loop, "parse_assistant_message", lambda message, **_kw: message)
    return control, llm_calls


def _make_turn(content="", tool_calls=None):
    return SimpleNamespace(
        content=content,
        reasoning_content="",
        tool_calls=list(tool_calls or []),
        reasoning_field=None,
        provider_data=None,
    )


def test_auto_compaction_defers_interrupt_steer_and_consumes_after_commit(monkeypatch, tmp_path):
    import agent_loop

    sid = str(uuid.uuid4())
    control, llm_calls = _patch_minimal_react_harness(
        monkeypatch,
        tmp_path,
        sid,
        turns=[_make_turn(content="final answer after compact and steer")],
    )

    # First estimate triggers auto-compaction (> 1000); after compaction estimate is small (200).
    def fake_est_msgs(_sid, msgs, *_a, return_source=False, **_kw):
        val = 1500 if any("very old verbose message" in str(getattr(m, "content", "")) for m in msgs) else 200
        return (val, "local_calculated") if return_source else val

    def fake_est_hist(_sid, hist, _key, *_a, **_kw):
        return 1500 if any("very old verbose message" in str(getattr(m, "content", "")) for m in hist) else 200

    monkeypatch.setattr(agent_loop, "estimate_full_input_tokens_for_messages", fake_est_msgs)
    monkeypatch.setattr(agent_loop, "estimate_full_input_tokens_for_llm_history", fake_est_hist)
    monkeypatch.setattr(agent_loop, "estimate_hybrid_input_tokens_for_llm_history", lambda *a, **kw: (fake_est_hist(*a, **kw), "local_calculated"))

    compact_calls = 0
    compact_started = threading.Event()
    compact_release = threading.Event()
    steer_state_during = {}

    def fake_policy(hist, key, session_id, **kwargs):
        nonlocal compact_calls
        compact_calls += 1
        compact_started.set()
        compact_release.wait(5)
        compacted = [
            agent_loop.SystemMessage(content="[Conversation compacted]"),
            agent_loop.UserMessage(content="[压缩摘要] summary of old turn"),
        ]
        return compacted, "updated key", True, [], True, "summary of old turn"

    monkeypatch.setattr(agent_loop, "_run_context_policy_serialized", fake_policy)

    emitted = []

    async def emit(ev):
        emitted.append(ev)

    state = {
        "session_id": sid,
        "_runtime_v2_run_id": "run-1",
        "_steer_control": control,
        "llm_history": [agent_loop.UserMessage(content="very old verbose message")],
        "work_messages": [agent_loop.UserMessage(content="very old verbose message")],
        "dialogue": [agent_loop.UserMessage(content="very old verbose message")],
        "key_context": "",
        "stream_events": [],
        "llm_calls": [],
    }

    async def scenario():
        run_task = asyncio.create_task(agent_loop._react_node_replanning(state, emit=emit))
        while not compact_started.is_set():
            if run_task.done():
                await run_task
                raise AssertionError("run_task finished before compaction started")
            await asyncio.sleep(0.01)

        item = agent_loop.enqueue_session_steer(
            sid, "focus on option B instead", client_id="auto-steer-1", mode="interrupt"
        )["item"]
        control.abort("steer")
        await asyncio.sleep(0.12)
        steer_state_during["state"] = agent_loop.get_session_steer(sid, steer_id=item["id"])["item"]["state"]
        compact_release.set()
        final_state = await run_task
        return final_state, item["id"]

    final_state, steer_id = asyncio.run(scenario())

    assert compact_calls == 1
    assert steer_state_during["state"] == "deferred"
    assert agent_loop.get_session_steer(sid, steer_id=steer_id)["item"]["state"] == "consumed"
    assert not any(ev.get("type") == "llm_stream_aborted" for ev in emitted)
    assert not any("仍有未结束的上下文压缩" in str(ev.get("content") or "") for ev in emitted)
    assert len(llm_calls) == 1
    sent_contents = [str(getattr(m, "content", "")) for m in llm_calls[0]]
    assert "[压缩摘要] summary of old turn" in sent_contents
    assert "[补充] focus on option B instead" in sent_contents
    assert sent_contents.index("[压缩摘要] summary of old turn") < sent_contents.index("[补充] focus on option B instead")
    assert final_state["final_response"] == "final answer after compact and steer"


def test_responses_native_compaction_defers_interrupt_steer_without_local_fallback(monkeypatch, tmp_path):
    import agent_loop

    sid = str(uuid.uuid4())
    control, llm_calls = _patch_minimal_react_harness(
        monkeypatch,
        tmp_path,
        sid,
        turns=[_make_turn(content="done with responses compact")],
        runtime_v2_primary=True,
    )

    committed_checkpoints = []
    compact_started = threading.Event()
    compact_release = threading.Event()

    def fake_responses_compact(*_a, **_kw):
        compact_started.set()
        compact_release.wait(5)
        return {"fake_checkpoint": True}

    monkeypatch.setattr(agent_loop, "compact_responses_history", fake_responses_compact)
    monkeypatch.setattr(
        agent_loop,
        "_runtime_v2_commit_responses_compaction",
        lambda _state, cp, **_kw: committed_checkpoints.append(cp),
    )
    monkeypatch.setattr(agent_loop, "_llm_request_context", lambda _sid: SimpleNamespace(responses_compaction=None))
    monkeypatch.setattr(
        agent_loop,
        "_responses_compacted_input_estimate",
        lambda *_a, **_kw: 300 if committed_checkpoints else None,
    )
    monkeypatch.setattr(
        agent_loop,
        "estimate_full_input_tokens_for_messages",
        lambda *_a, return_source=False, **_kw: (1500, "local_calculated") if return_source else 1500,
    )
    monkeypatch.setattr(agent_loop, "estimate_full_input_tokens_for_llm_history", lambda *_a, **_kw: 1500)
    monkeypatch.setattr(agent_loop, "estimate_hybrid_input_tokens_for_llm_history", lambda *_a, **_kw: (1500, "local_calculated"))
    monkeypatch.setattr(
        agent_loop,
        "_run_context_policy_serialized",
        lambda *_a, **_kw: pytest.fail("must not fall back to local compaction on steer"),
    )

    emitted = []

    async def emit(ev):
        emitted.append(ev)

    state = {
        "session_id": sid,
        "_runtime_v2_run_id": "run-resp",
        "_steer_control": control,
        "llm_history": [agent_loop.UserMessage(content="long history")],
        "work_messages": [agent_loop.UserMessage(content="long history")],
        "dialogue": [agent_loop.UserMessage(content="long history")],
        "key_context": "",
        "stream_events": [],
        "llm_calls": [],
    }

    async def scenario():
        run_task = asyncio.create_task(agent_loop._react_node_replanning(state, emit=emit))
        while not compact_started.is_set():
            if run_task.done():
                await run_task
                raise AssertionError("run_task finished before compaction started")
            await asyncio.sleep(0.01)

        item = agent_loop.enqueue_session_steer(
            sid, "steer during responses compact", client_id="resp-steer-1", mode="interrupt"
        )["item"]
        control.abort("steer")
        await asyncio.sleep(0.12)
        during = agent_loop.get_session_steer(sid, steer_id=item["id"])["item"]["state"]
        compact_release.set()
        final_state = await run_task
        return final_state, during, item["id"]

    final_state, during, steer_id = asyncio.run(scenario())

    assert during == "deferred"
    assert len(committed_checkpoints) == 1
    assert agent_loop.get_session_steer(sid, steer_id=steer_id)["item"]["state"] == "consumed"
    assert not any(ev.get("type") == "llm_stream_aborted" for ev in emitted)
    assert len(llm_calls) == 1
    sent_contents = [str(getattr(m, "content", "")) for m in llm_calls[0]]
    assert "[补充] steer during responses compact" in sent_contents
    assert final_state["final_response"] == "done with responses compact"


def test_context_manage_compact_defers_interrupt_steer_and_preserves_result(monkeypatch, tmp_path):
    import agent_loop

    sid = str(uuid.uuid4())
    control, llm_calls = _patch_minimal_react_harness(
        monkeypatch,
        tmp_path,
        sid,
        turns=[
            _make_turn(
                content="",
                tool_calls=[{"id": "call-cm-1", "name": "context_manage", "args": {"mode": "compact"}, "index": 0}],
            ),
            _make_turn(content="continued cleanly after manual compact and steer"),
        ],
    )

    monkeypatch.setattr(
        agent_loop,
        "estimate_full_input_tokens_for_messages",
        lambda *_a, return_source=False, **_kw: (200, "local_calculated") if return_source else 200,
    )
    monkeypatch.setattr(agent_loop, "estimate_full_input_tokens_for_llm_history", lambda *_a, **_kw: 200)
    monkeypatch.setattr(agent_loop, "estimate_hybrid_input_tokens_for_llm_history", lambda *_a, **_kw: (200, "local_calculated"))

    compact_started = threading.Event()
    compact_release = threading.Event()

    def fake_policy(hist, key, session_id, **kwargs):
        compact_started.set()
        compact_release.wait(5)
        compacted = [
            agent_loop.SystemMessage(content="[Conversation compacted]"),
            agent_loop.UserMessage(content="[压缩摘要] manual compact summary"),
            agent_loop.AssistantMessage(
                content="",
                tool_calls=[{"id": "call-cm-1", "name": "context_manage", "args": {"mode": "compact"}, "index": 0}],
            ),
        ]
        return compacted, "manual key", True, [], True, "manual compact summary"

    monkeypatch.setattr(agent_loop, "_run_context_policy_serialized", fake_policy)

    emitted = []

    async def emit(ev):
        emitted.append(ev)

    state = {
        "session_id": sid,
        "_runtime_v2_run_id": "run-tool",
        "_steer_control": control,
        "llm_history": [agent_loop.UserMessage(content="initial task")],
        "work_messages": [agent_loop.UserMessage(content="initial task")],
        "dialogue": [agent_loop.UserMessage(content="initial task")],
        "key_context": "",
        "stream_events": [],
        "llm_calls": [],
    }

    async def scenario():
        run_task = asyncio.create_task(agent_loop._react_node_replanning(state, emit=emit))
        while not compact_started.is_set():
            if run_task.done():
                await run_task
                raise AssertionError("run_task finished before compaction started")
            await asyncio.sleep(0.01)

        item = agent_loop.enqueue_session_steer(
            sid, "after compact please check file X", client_id="tool-steer-1", mode="interrupt"
        )["item"]
        control.abort("steer")
        await asyncio.sleep(0.12)
        during = agent_loop.get_session_steer(sid, steer_id=item["id"])["item"]["state"]
        compact_release.set()
        final_state = await run_task
        return final_state, during, item["id"]

    final_state, during, steer_id = asyncio.run(scenario())

    assert during == "deferred"
    assert agent_loop.get_session_steer(sid, steer_id=steer_id)["item"]["state"] == "consumed"
    assert not any(ev.get("type") == "llm_stream_aborted" for ev in emitted)
    assert not any("仍有未结束的上下文压缩" in str(ev.get("content") or "") for ev in emitted)
    assert any(
        ev.get("type") == "status" and "已完成上下文裁剪与摘要" in str(ev.get("content") or "")
        for ev in emitted
    )
    tool_events = [ev for ev in emitted if ev.get("type") == "tool_call" and ev.get("tool") == "context_manage"]
    assert len(tool_events) == 1
    assert tool_events[0].get("execution_status") != "interrupted"
    assert len(llm_calls) == 2
    second_call_contents = [str(getattr(m, "content", "")) for m in llm_calls[1]]
    assert "[压缩摘要] manual compact summary" in second_call_contents
    assert "手动压缩已完成" in second_call_contents
    assert "[补充] after compact please check file X" in second_call_contents
    assert second_call_contents.index("手动压缩已完成") < second_call_contents.index("[补充] after compact please check file X")
    assert final_state["final_response"] == "continued cleanly after manual compact and steer"
