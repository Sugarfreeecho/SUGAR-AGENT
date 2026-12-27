"""Exercise the durable inbox and ReAct boundary with no external model calls."""
import asyncio
import json
import time
import uuid
from types import SimpleNamespace

import pytest

from tests.test_compaction_steer_deferral import _make_turn, _patch_minimal_react_harness
from tests.test_steer_model_tag import _make_runtime_v2_session_env


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    import webui

    agent, log, manager = _make_runtime_v2_session_env(monkeypatch, tmp_path)
    monkeypatch.setattr(agent, "WORK_DIR", tmp_path)
    monkeypatch.setattr(agent, "_ACTIVE_STEER_RUNS", {})
    monkeypatch.setattr(webui, "_is_session_stream_active", lambda sid: True)
    monkeypatch.setattr(webui, "_is_subagent_execution_active", lambda sid: False)
    monkeypatch.setattr(webui, "_has_local_run_activity", lambda sid: False)
    monkeypatch.setattr(webui, "session_manager", manager)
    return agent, log, webui


def run_state(agent, sid, run_id):
    return {
        "session_id": sid, "_runtime_v2_run_id": run_id,
        "_steer_control": agent._register_steer_run_control(sid, run_id),
        "work_messages": [], "llm_history": [], "dialogue": [], "stream_events": [],
    }


def post(webui, sid, client_id="now"):
    async def body():
        return {"message": "focus B", "client_id": client_id, "mode": "interrupt"}

    response = asyncio.run(webui.post_session_steer(sid, SimpleNamespace(json=body)))
    assert response.status_code == 200
    return json.loads(response.body)


@pytest.mark.parametrize("mode", ["append", "interrupt"])
@pytest.mark.parametrize("handoff", ["before_claim", "before_commit"])
def test_steer_only_current_owner_can_claim_and_commit(runtime, monkeypatch, mode, handoff):
    agent, log, _ = runtime
    sid = str(uuid.uuid4())
    old = run_state(agent, sid, "old")
    current = {}
    if handoff == "before_claim":
        current.update(run_state(agent, sid, "new"))
    else:
        commit = agent._runtime_v2_commit_user_turn

        def replace_then_commit(*args, **kwargs):
            if not current:
                current.update(run_state(agent, sid, "new"))
            return commit(*args, **kwargs)

        monkeypatch.setattr(agent, "_runtime_v2_commit_user_turn", replace_then_commit)

    op = agent.enqueue_session_steer(sid, "focus B", client_id="now", mode=mode)["item"]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent._consume_steer_messages(old))
    assert agent.get_session_steer(sid, op["id"])["item"]["state"] == "queued"
    assert asyncio.run(agent._consume_steer_messages(current))
    assert agent.get_session_steer(sid, op["id"])["item"]["consumed_by"] == "new"
    assert [ev.run_id for ev in log.read_all(sid) if ev.type == "user_turn_committed"] == ["new"]


def test_bound_followup_cannot_interrupt_or_be_consumed_by_successor(runtime):
    agent, _, _ = runtime
    sid = str(uuid.uuid4())
    first = run_state(agent, sid, "first")
    agent.enqueue_session_steer(sid, "for first", mode="interrupt", target_run_id="first")
    assert agent._steer_requested(first)
    successor = run_state(agent, sid, "second")
    assert not agent.abort_session_steer_run(sid, expected_run_id="first")
    assert not agent._steer_requested(successor)
    assert not asyncio.run(agent._consume_steer_messages(successor))
    assert agent.list_session_steers(sid)["items"][0]["state"] == "queued"


@pytest.mark.parametrize("route", ["webui", "session_control"])
def test_interrupt_retry_never_aborts_again_even_after_handoff(runtime, route):
    from session_control.service import SessionControlService

    agent, _, webui = runtime
    sid = str(uuid.uuid4())
    first = run_state(agent, sid, "first")
    service = SimpleNamespace(deps=SimpleNamespace(is_stream_active=lambda sid: True))

    def send():
        if route == "webui":
            return post(webui, sid)
        return asyncio.run(SessionControlService._apply_steer(
            service, sid, {"message": "focus B", "client_id": "now", "mode": "interrupt"},
        ))

    original = send()
    assert original["aborted"]
    first["_steer_control"].reset()
    assert not send()["aborted"]
    assert not first["_steer_control"].is_aborted()
    assert asyncio.run(agent._consume_steer_messages(first))
    successor = run_state(agent, sid, "second")
    replay = send()
    assert replay["deduplicated"] and not replay["aborted"] and not replay["restart"]
    assert replay["item"]["id"] == original["item"]["id"]
    assert replay["item"]["state"] == "consumed"
    assert not successor["_steer_control"].is_aborted()


def test_steer_deferral_excludes_ordinary_turns_and_promotion_is_once(runtime):
    agent, _, webui = runtime
    sid = str(uuid.uuid4())
    state = run_state(agent, sid, "first")
    queued = agent.sync_session_followup_queue(sid, [
        {"content": "later", "mode": "interrupt", "client_id": "later"},
    ])["items"][0]
    post(webui, sid)
    agent._set_session_steers_deferred(sid, True, run_state=state)
    assert agent.get_session_steer(sid, client_id="now")["item"]["state"] == "deferred"
    assert agent.get_session_steer(sid, queued["id"])["item"]["state"] == "queued"
    agent._set_session_steers_deferred(sid, False, run_state=state)
    assert asyncio.run(agent._consume_steer_messages(state))
    state["_steer_control"].reset()
    promoted = post(webui, sid, "later")
    assert promoted["aborted"] and promoted["item"]["id"] == queued["id"]
    assert not promoted["item"]["after_turn"]
    assert not post(webui, sid, "later")["aborted"]


@pytest.mark.parametrize("recovery", ["watcher", "continuation"])
def test_deferred_steer_recovery_requires_owner_exit(runtime, recovery):
    agent, _, webui = runtime
    sid = str(uuid.uuid4())
    old = run_state(agent, sid, "old")
    op = post(webui, sid)["item"]
    agent._set_session_steers_deferred(sid, True, run_state=old)

    def recover():
        return asyncio.run(webui.recover_session_steer(sid, op["id"]))

    # Even with a stale idle snapshot, the live process fence wins.
    assert recover().status_code == 409
    assert agent.get_session_steer(sid, op["id"])["item"]["state"] == "deferred"
    agent._clear_steer_run_control(sid, old["_steer_control"])
    agent._STEER_QUEUES.clear()
    if recovery == "watcher":
        recovered = json.loads(recover().body)["item"]
        assert recovered["state"] == "restarting"
        assert recovered["replacement_run_id"]
        assert json.loads(recover().body)["item"] == recovered
    else:
        new = run_state(agent, sid, "continuation")
        assert agent._steer_requested(new)
        assert asyncio.run(agent._consume_steer_messages(new))
        assert not asyncio.run(agent._consume_steer_messages(new))


def test_steer_replacement_reloads_history_after_commit_before_ack(runtime, monkeypatch):
    import agent_harness

    agent, log, webui = runtime
    sid = str(uuid.uuid4())
    op = agent.enqueue_session_steer(sid, "focus B", client_id="now", mode="interrupt")["item"]
    agent.transition_session_steer(sid, op["id"], {"queued"}, "claimed",
                                   claimed_at=time.time() - 31, claimed_by="old")
    agent._runtime_v2_commit_user_turn(
        {"session_id": sid, "_runtime_v2_run_id": "old"}, agent.UserMessage(content="[补充] focus B"),
        ui_content="focus B", ui_type="user_steer", operation_id=op["id"],
    )
    response = asyncio.run(webui.recover_session_steer(sid, op["id"]))
    replacement = json.loads(response.body)["item"]["replacement_run_id"]
    agent.transition_session_steer(sid, op["id"], {"restarting"}, "claimed",
                                   claimed_by=replacement, claimed_at=time.time())
    captured = []

    async def capture(state, **kwargs):
        captured.extend(message.content for message in state["llm_history"])
        return state

    monkeypatch.setattr(agent_harness, "warm_llm_connections_if_stale", lambda: None)
    monkeypatch.setattr(agent, "setup_logging", lambda *args: None)
    monkeypatch.setattr(agent, "_load_work_history_dicts_for_run", lambda sid: [])
    monkeypatch.setattr(agent, "_run_react_and_final_pipeline", capture)
    monkeypatch.setattr(agent.session_plan_store, "sync_session_from_key_context", lambda *args: None)
    monkeypatch.setattr(agent.execution_metrics, "start_run", lambda *args: None)

    async def replay():
        return [ev async for ev in agent.astream_events(
            "focus B", session_id=sid, run_id=replacement, ui_user_event_type="user_steer",
            user_operation_id=op["id"], run_source="desktop",
        )]

    asyncio.run(replay())
    assert captured.count("[补充] focus B") == 1
    assert agent.get_session_steer(sid, op["id"])["item"]["state"] == "consumed"
    assert len([ev for ev in log.read_all(sid) if ev.type == "user_turn_committed"]) == 1


@pytest.mark.parametrize("mode", ["append", "interrupt"])
def test_steer_on_final_stream_iteration_reaches_next_request(runtime, monkeypatch, tmp_path, mode):
    import agent_harness

    agent, log, _ = runtime
    sid = str(uuid.uuid4())
    monkeypatch.setenv("MCP_ENABLED", "0")
    monkeypatch.setattr(agent_harness.session_manager, "_get_session_path", agent.session_manager._resolve_session_path)
    commit = agent._runtime_v2_commit_user_turn
    control, fallbacks = _patch_minimal_react_harness(
        monkeypatch, tmp_path, sid, turns=[_make_turn("unexpected fallback")], runtime_v2_primary=True,
    )
    monkeypatch.setattr(agent, "_runtime_v2_commit_user_turn", commit)
    monkeypatch.setattr(agent, "MAX_REACT_ITER", 1)
    monkeypatch.setattr(agent, "EXECUTOR_STREAM", True)
    monkeypatch.setattr(agent, "estimate_full_input_tokens_for_messages",
                        lambda *a, **kw: (100, "local_calculated") if kw.get("return_source") else 100)
    monkeypatch.setattr(agent, "estimate_full_input_tokens_for_llm_history", lambda *a, **kw: 100)
    monkeypatch.setattr(agent, "estimate_hybrid_input_tokens_for_llm_history", lambda *a, **kw: (100, "local_calculated"))
    calls = []

    def worker(queue, client, model, messages, **kwargs):
        calls.append([msg.content for msg in messages])
        if len(calls) == 1:
            agent.enqueue_session_steer(sid, "focus B", client_id="now", mode=mode)
            if mode == "interrupt":
                control.abort("steer")
            else:
                queue.put(("turn", _make_turn("original completed")))
        else:
            queue.put(("turn", _make_turn("done")))
        queue.put(None)

    monkeypatch.setattr(agent, "run_chat_completion_stream_worker", worker)
    state = {"session_id": sid, "_runtime_v2_run_id": "run-1", "_steer_control": control,
             "user_input": "start", "key_context": "", "llm_calls": [], "stream_events": []}
    for field in ("llm_history", "work_messages", "dialogue"):
        state[field] = [agent.UserMessage(content="start")]

    async def emit(event):
        pass

    final = asyncio.run(asyncio.wait_for(agent._react_node_replanning(state, emit=emit), 15))
    assert not fallbacks and len(calls) == 2
    assert calls[1].count("[补充] focus B") == 1
    assert ("original completed" in calls[1]) == (mode == "append")
    assert any(ev["type"] == "llm_stream_aborted" for ev in state["stream_events"]) == (mode == "interrupt")
    assert final["final_response"] == "done" and not final.get("react_limit_reached")
    assert len([ev for ev in log.read_all(sid) if ev.type == "user_turn_committed"]) == 1
