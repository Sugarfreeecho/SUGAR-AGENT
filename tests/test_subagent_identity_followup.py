"""Exercise real task/scheduler invokers, V2 storage and cross-loop handoffs offline."""
import asyncio
import dataclasses
import threading
import time

import pytest

import agent_loop
import agent_subagent as sub
import execution_metrics
import session_permissions as sp
from agent_messages import AssistantMessage
from agent_subagent_notifications import _batches
from host_tool_registry import HostToolInvocationContext, host_tool_invokers
from remote_control.store import DevicePrincipal
from session_control.configuration import runtime_scope, validate_config
from session_control.errors import ControlError
from session_control.policy import Principal
from tests.test_schedule_model_tools import context, definition, tool
from tests.test_session_control import composed, run_async
from tests.test_subagent_delegation import family, invoke


BRIDGE = "sugar:sugar-assistant:owner"
ACTOR = dict(level="whitelist", channel="sugar-assistant:wechat", subject=BRIDGE,
             sender="wechat:member-a", account="bot-a")
LEGACY = {k: v for k, v in ACTOR.items() if k != "sender"}


@pytest.mark.parametrize("current,creator", [
    (LEGACY, ACTOR), (ACTOR, LEGACY), (LEGACY, LEGACY),
    (ACTOR, {**ACTOR, "sender": "wechat:member-b"}),
    (ACTOR, {**ACTOR, "account": "bot-b"}),
    (ACTOR, {**ACTOR, "channel": "sugar-assistant:qq"}),
    (ACTOR, {**ACTOR, "level": "private"}),
    (ACTOR, {**ACTOR, "subject": "other"}),
])
def test_incomplete_or_different_actor_cannot_resume_or_claim_history(family, current, creator):
    manager, parent, child, _ = family
    sp.set_turn_actor(parent, **current)
    manager.patch_subagent_metadata(child, {"subagent_actor": creator, "subagent_run_status": "completed"})
    row = dict(agent_id=child, actor=creator, status="completed", result="secret", result_id="old",
               parent_run_id="parent-run")
    manager.append_pending_subagent_result(parent, row)
    for action in ("resume", "status", "interrupt"):
        response = invoke(parent, action=action, resume=child, prompt="continue")
        assert response.startswith("Error:") and "secret" not in response
    assert child not in sub.format_subagent_directory(parent)
    assert not manager.claim_pending_subagent_notifications(parent, "claim", parent_run_id="parent-run")
    assert manager._load_pending_subagent_results(parent)[0]["result"] == "secret"
    if creator == LEGACY:
        assert not _batches([row])


@run_async
async def test_schedule_source_to_child_and_replay_isolation(composed, monkeypatch):
    import session_control.integration as integration
    c = composed
    monkeypatch.setattr(integration, "_application", c.control)
    source = {"id": "sugar-assistant", "epoch": 7}
    c.store.put("host_sources", source["id"], {"enabled": True, "epoch": 7})
    plugin = DevicePrincipal(device_id=BRIDGE, name="bridge", scopes=frozenset({"read", "write"}),
                             credential_kind="plugin")
    inbound = {"_source": source, "_channel": "wechat", "_level": ACTOR["level"], "_subject": BRIDGE,
               "_sender": ACTOR["sender"], "_account": ACTOR["account"]}
    await c.control.start()
    created, _ = await c.service.execute(plugin, "session.create", {
        **inbound, "name": "daily", "work_dir": str(c.root),
    }, idempotency_key="new")
    sid = created["session_id"]
    parent = c.service._turn_principal(c.service.principal(plugin), inbound, sid)
    seen = []
    stream = c.service.deps.astream_events

    async def capture(message, **kwargs):
        seen.append(sp.subagent_actor_snapshot(sp.get_turn_actor(sid)))
        child = c.manager.create_subagent_session(sid, "daily task", "generalPurpose", 1)
        assert sp.same_subagent_actor(c.manager._load_metadata(child)["subagent_actor"], ACTOR)
        assert sp.same_subagent_actor(c.manager._runtime_subagent_store().list_tasks(sid)[0]["subagent_actor"], ACTOR)
        async for event in stream(message, **kwargs):
            yield event

    c.service.deps.astream_events = capture
    try:
        with runtime_scope(sid, validate_config({}), principal=parent):
            schedule = await tool(context(c, sid), definition())
        row = c.store.get("automations", schedule["id"])
        assert row["_principal"]["source_ancestors"] == [source]
        assert sp.same_subagent_actor(row["_principal"]["actor"], ACTOR)
        receipt = await c.service.engine.fire(row, "test", time.time())
        result, _ = await c.service.execute(c.admin, "operation.wait", {"id": receipt["operation_id"], "timeout": 5})
        assert result["status"] == "succeeded" and len(seen) == 1
        assert sp.same_subagent_actor(seen[0], ACTOR)
        origin = Principal(**row["_principal"])
        for actor in (LEGACY, {**ACTOR, "sender": "wechat:member-b"}, {**ACTOR, "account": "other"}):
            other = dataclasses.replace(origin, actor=actor)
            with pytest.raises(ControlError):
                c.service.require_document("automations", row["id"], other)
            with pytest.raises(ControlError):
                await c.service.execute(other, "operation.get", {"id": receipt["operation_id"]})
            assert not (await c.service.execute(other, "automation.history", {"id": row["id"]}))[0]["executions"]
            with pytest.raises(ControlError):
                await c.service.engine.fire({**row, "_principal": dataclasses.asdict(other)}, "test", time.time())
            with runtime_scope(sid, validate_config({}), principal=other):
                duplicate = await host_tool_invokers.invoke("manage_scheduled_task", context(c, sid), definition())
                assert duplicate.code in {"scope_denied", "idempotency_conflict"}
        c.store.put("host_sources", source["id"], {"enabled": True, "epoch": 8})
        rebound = dataclasses.replace(origin, source_ancestors=[{**source, "epoch": 8}])
        with pytest.raises(ControlError):
            c.service.require_document("automations", row["id"], rebound)
        with runtime_scope(sid, validate_config({}), principal=rebound):
            duplicate = await host_tool_invokers.invoke("manage_scheduled_task", context(c, sid), definition())
            assert duplicate.code == "idempotency_conflict"
        with pytest.raises(ControlError, match="revoked"):
            await c.service.engine.fire(row, "next", time.time())
        assert len(seen) == 1
    finally:
        await c.control.close()


@pytest.fixture
def offline(family, monkeypatch):
    monkeypatch.setattr(execution_metrics, "start_run", lambda *a, **kw: None)
    monkeypatch.setattr(execution_metrics, "finish_run", lambda *a, **kw: None)
    return family


async def invoke_host(parent, arguments, call="call", *, run="root-run"):
    async def wait(awaitable, stage):
        return await awaitable

    ctx = HostToolInvocationContext(session_id=parent, run_id=run, tool_call_id=call,
        services={"await_steerable": wait, "should_propagate_exception": lambda exc: True})
    return await host_tool_invokers.invoke("task", ctx, arguments)


async def task(parent, child, action, prompt, call, *, run="root-run"):
    result = await invoke_host(parent, {"action": action, "resume": child, "prompt": prompt}, call, run=run)
    return result.content


@run_async
async def test_removed_actions_and_options_cannot_fall_through_to_execution(offline):
    manager, parent, child, _ = offline
    for args in [
        {"action": "collect"}, {"action": "steer", "resume": child, "prompt": "write"},
        {"action": "resume", "resume": child, "steer_mode": "append", "prompt": "write"},
        {"action": "status", "collect_result": False}, {"check_status": True},
        {"subagent_type": "best-of-n-runner", "collect_result": True, "prompt": "write"},
        {"action": "start", "interrupt": True, "prompt": "write"},
        {"resume": child, "prompt": "more"}, {"action": "resume", "prompt": "more"},
        *({"action": "resume", "resume": child, "prompt": value} for value in [None, "  ", {}]),
    ]:
        outcome = await invoke_host(parent, args)
        assert outcome.code == "subagent_error" and outcome.content.startswith("Error:"), args
    assert [row["id"] for row in manager.list_subagents_flat(parent)] == [child]
    assert not sub.subagent_registry.is_running(child)
    assert not agent_loop.list_session_steers(child)["items"]


@run_async
async def test_simultaneous_status_reads_leave_one_bounded_notification(offline):
    manager, parent, child, actor = offline
    manager.patch_subagent_metadata(child, {"subagent_run_id": "last", "subagent_run_status": "completed"})
    manager.append_pending_subagent_result(parent, dict(
        agent_id=child, actor=actor, status="completed", result_id="result", run_id="last",
        parent_run_id="root-run", result="output-" + "x" * 10000))
    reports = await asyncio.gather(*(
        invoke_host(parent, {"action": "status", "resume": child}) for _ in range(4)))
    for report in reports:
        assert "output-" in report.content and "结果较长" in report.content and len(report.content) < 8500
    assert len(manager.claim_pending_subagent_notifications(parent, "claim", parent_run_id="root-run")) == 1
    assert not manager.claim_pending_subagent_notifications(parent, "other", parent_run_id="root-run")
    assert not sub.subagent_registry.is_running(child)


def finish(state, text):
    state["final_response"] = text
    state["llm_history"].append(AssistantMessage(content=text, metadata={"is_final": True}))
    return state


@run_async
async def test_racing_followups_late_inbox_and_retry_use_same_child_once(offline, monkeypatch):
    manager, parent, child, actor = offline
    calls = []
    ready, release = threading.Event(), threading.Event()

    async def react(state, emit):
        calls.append((state["session_id"], state["_subagent_run_id"], state["user_input"]))
        if len(calls) == 1:
            ready.set()
            assert await asyncio.to_thread(release.wait, 5)
        return finish(state, "complete-" + str(len(calls)))

    monkeypatch.setattr(agent_loop, "react_node", react)
    try:
        await task(parent, child, "resume", "battery plan", "1")
        assert await asyncio.to_thread(ready.wait, 3)
        replies = await asyncio.gather(*(task(parent, child, "resume", "include standby", "2") for _ in range(3)))
        assert sum("Queued follow-up" in r for r in replies) == 1
        assert sum("Duplicate" in r for r in replies) == 2
        assert "conflicting" in await task(parent, child, "resume", "changed", "2")
    finally:
        release.set()
        await sub.subagent_registry.wait(child, 5)
    assert len(calls) == 2 and calls[0][1] == calls[1][1] and calls[1][2] == "include standby"
    assert manager._load_metadata(child)["subagent_run_status"] == "completed"
    assert "Duplicate" in await task(parent, child, "resume", "include standby", "2")
    assert "自动通知" in await task(parent, child, "resume", "change schedule", "3")
    await sub.subagent_registry.wait(child, 5)
    assert "Duplicate" in await task(parent, child, "resume", "change schedule", "3")
    assert len(calls) == 3 and calls[2][1] != calls[1][1]
    assert {c[0] for c in calls} == {child}
    receipts = agent_loop.list_session_steers(child, include_terminal=True)["items"]
    assert len(receipts) == 3 and all(row["state"] == "consumed" for row in receipts)
    assert [r["target_run_id"] for r in receipts] == [c[1] for c in calls]
    assert sp.same_subagent_actor(manager._load_metadata(child)["subagent_run_actor"], actor)
    assert len(manager._load_pending_subagent_results(parent)) == 2


@run_async
async def test_sealed_run_handoff_and_manual_owner_exclusion(offline, monkeypatch):
    manager, parent, child, _ = offline
    registry = sub.subagent_registry
    assert await registry.reserve(child, "old", parent_session_id=parent)
    assert registry.seal(child, "old")
    with pytest.raises(RuntimeError, match="already owns"):
        agent_loop._register_steer_run_control(child, "manual")
    calls = []

    async def react(state, emit):
        calls.append(state["user_input"])
        return finish(state, "done")

    monkeypatch.setattr(agent_loop, "react_node", react)
    pending = asyncio.create_task(task(parent, child, "resume", "amend", "4"))
    await asyncio.sleep(.03)
    assert not pending.done()
    manager.patch_subagent_metadata(child, {"subagent_run_status": "completed", "subagent_run_id": "old"})
    await registry.unregister(child, "old")
    assert "自动通知" in await pending
    await registry.wait(child, 5)
    assert len(calls) == 1
    manual = agent_loop._register_steer_run_control(child, "manual")
    try:
        assert not await registry.reserve(child, "other")
        assert "not delivered" in await task(parent, child, "resume", "manual", "5")
        assert not agent_loop.list_session_steers(child)["items"]
    finally:
        agent_loop._clear_steer_run_control(child, manual)


@pytest.mark.parametrize("status", ["orphaned", "interrupted", "running", "pending", "completed"])
def test_resume_never_wakes_stopped_or_unfinished_child(offline, status):
    manager, parent, child, _ = offline
    manager.patch_subagent_metadata(child, {"subagent_run_status": status, "subagent_run_id": "old"})
    if status == "completed":
        manager.request_interrupt(child, reason="user_stop")
    assert invoke(parent, action="resume", resume=child, prompt="more").startswith("Error:")
    assert not sub.subagent_registry.is_running(child)
    assert not agent_loop.list_session_steers(child)["items"]
    if status == "completed":
        assert manager.is_interrupt_requested(child)


@run_async
async def test_cancelled_append_cannot_reach_successor(offline, monkeypatch):
    manager, parent, child, _ = offline
    ready = threading.Event()

    async def react(state, emit):
        ready.set()
        await asyncio.sleep(10)
        raise AssertionError("stop must cancel the run")

    monkeypatch.setattr(agent_loop, "react_node", react)
    await task(parent, child, "resume", "start", "1")
    assert await asyncio.to_thread(ready.wait, 3)
    assert "Queued follow-up" in await task(parent, child, "resume", "late", "2")
    reply = await sub.run_subagent_task(
        parent_session_id=parent, tool_args={"action": "interrupt", "resume": child})
    assert "interrupted" in reply
    assert not sub.subagent_registry.is_running(child)
    assert manager._load_metadata(child)["subagent_run_status"] == "interrupted"
    assert "cancelled" in await task(parent, child, "resume", "late", "2")
    assert not agent_loop._claim_session_steers(child, "later")
    assert manager.is_interrupt_requested(child)


@run_async
async def test_manual_takeover_preserves_creator_and_keeps_own_result(offline):
    from agent_subagent_sync import start_manual_subagent_run, finish_manual_subagent_run
    manager, parent, child, creator = offline
    state = {"session_id": child, "_runtime_v2_run_id": "manual", "final_response": "desktop-only"}
    sp.set_turn_actor(child, **{**creator, "sender": "another"})
    try:
        with pytest.raises(PermissionError):
            await start_manual_subagent_run(manager, state)
    finally:
        sp.clear_turn_actor(child)
    await start_manual_subagent_run(manager, state)
    await finish_manual_subagent_run(manager, state, {"type": "run_finished"})
    meta = manager._load_metadata(child)
    assert sp.same_subagent_actor(meta["subagent_actor"], creator)
    assert meta["subagent_run_actor"]["level"] == "owner"
    assert "desktop-only" not in await sub.run_subagent_task(
        parent_session_id=parent, tool_args={"action": "status"})
    assert (await task(parent, child, "resume", "late", "1")).startswith("Error:")
    assert not manager.claim_pending_subagent_notifications(parent, "claim", parent_run_id="later")


def test_feishu_group_identity_is_authenticated_by_transport(composed):
    service = composed.service
    message = {"_subject": "feishu-chat:shared", "_level": "whitelist",
               "_source": {"id": "feishu-transport", "epoch": 4}}
    a, b = [Principal("feishu:" + member, credential_kind="feishu") for member in ("a", "b")]
    first = service._actor_fields(a, message)
    assert first["sender"] == a.id
    assert not sp.same_subagent_actor(first, service._actor_fields(b, message))
    with pytest.raises(ControlError):
        service._actor_fields(a, {**message, "_sender": b.id})
    legacy = Principal(BRIDGE, actor=LEGACY, credential_kind="automation")
    with pytest.raises(ControlError):
        service._actor_fields(legacy, {"_sender": ACTOR["sender"]})


@run_async
async def test_continuous_nine_followups_keep_child_and_emit_each_result(offline, monkeypatch):
    manager, parent, child, _ = offline
    calls = []

    async def pass_once(state, emit):
        calls.append((state["session_id"], state["_subagent_run_id"]))
        return finish(state, "done-" + str(len(calls)))

    monkeypatch.setattr(agent_loop, "_react_node_once", pass_once)
    for i in range(9):
        assert "自动通知" in await task(parent, child, "resume", f"step-{i}", f"call-{i}")
        await sub.subagent_registry.wait(child, 5)
    assert len(calls) == len(set(calls)) == 9 and {sid for sid, _ in calls} == {child}
    results = manager._load_pending_subagent_results(parent)
    assert [r["run_id"] for r in results] == [rid for _, rid in calls]
    assert all(r["status"] == "completed" for r in results)
