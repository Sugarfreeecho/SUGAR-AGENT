"""Synthetic schedule -> session control worker -> real task host -> real child store."""
import pytest

import agent_harness
import agent_loop
import agent_subagent as sub
import background_tools
import execution_metrics
import session_control.integration as integration
from tests.test_schedule_model_tools import context, definition, tool
from tests.test_session_control import composed, new_session, run_async
from tests.test_subagent_identity_followup import finish, invoke_host


@pytest.fixture
def scheduled(composed, monkeypatch):
    c = composed
    monkeypatch.setattr(integration, "_application", c.control)
    for module in (agent_loop, agent_harness, sub):
        monkeypatch.setattr(module, "session_manager", c.manager)
    monkeypatch.setattr(sub, "WORK_DIR", c.root)
    monkeypatch.setattr(sub, "subagent_registry", sub.SubagentTaskRegistry())
    monkeypatch.setattr(sub, "inherited_executor_selection", lambda sid: {})
    monkeypatch.setattr(sub, "list_executor_model_profile_choices", lambda: [])
    for name in ("start_run", "finish_run"):
        monkeypatch.setattr(execution_metrics, name, lambda *a, **kw: None)
    c.results, c.executions = [], []
    c.assignment = {"action": "start", "description": "B站日报", "prompt": "制作第一期",
                    "isolation": "shared"}

    async def react(state, emit):
        c.executions.append((state["session_id"], state["_subagent_run_id"], state["user_input"]))
        return finish(state, "日报已生成")

    monkeypatch.setattr(agent_loop, "react_node", react)
    stream = c.service.deps.astream_events

    async def delegate(message, *, session_id, run_id, **kwargs):
        async def invoke():
            return await invoke_host(session_id, c.assignment, "issue", run=run_id)
        result = await background_tools.run_react_worker(invoke)
        c.results.append(result.content)
        async for event in stream(message, session_id=session_id, run_id=run_id, **kwargs):
            yield event

    c.service.deps.astream_events = delegate
    return c


async def setup_schedule(c):
    c.sid = await new_session(c)
    await c.control.start()
    created = await tool(context(c, c.sid), definition(name="B站日报", instructions="整理本期视频并收藏"))
    c.schedule = c.store.get("automations", created["id"])


async def fire(c, key, day):
    receipt = await c.service.engine.fire(c.schedule, key, 1800000000 + 86400 * day)
    completed, _ = await c.service.execute(c.admin, "operation.wait",
                                          {"id": receipt["operation_id"], "timeout": 6})
    assert completed["status"] == "succeeded", completed.get("error")
    return receipt["operation_id"]


@run_async
async def test_daily_goal_reuses_id_new_issues_and_deduplicates_delivery(scheduled):
    c = scheduled
    try:
        await setup_schedule(c)
        first = await fire(c, "day-1", 1)
        assert len(c.executions) == 1, c.results
        child = c.executions[0][0]
        meta = c.manager._load_metadata(child)
        assert meta["subagent_binding"] and meta["subagent_run_status"] == "completed"
        assert await fire(c, "day-1", 1) == first
        assert len(c.results) == 1
        await fire(c, "redelivery", 1)
        assert "本期已受理" in c.results[-1] and len(c.executions) == 1, c.results
        c.assignment.update(prompt="制作第二期，排除其他分类", description="今天视频和收藏")
        await fire(c, "day-2", 2)
        assert len(c.executions) == 2, c.results
        assert {x[0] for x in c.executions} == {child}
        assert c.executions[0][1] != c.executions[1][1] and "第二期" in c.executions[1][2]
        c.assignment = {"action": "resume", "resume": child, "prompt": "再次投递"}
        await fire(c, "day-2-redelivery", 2)
        assert "本期已受理" in c.results[-1] and len(c.executions) == 2
        assert len(c.store.list("scheduled_subagent_occurrences")) == 2
        assert len(c.manager.list_subagents_flat(c.sid, metadata_only=True)) == 1
    finally:
        await c.control.close()


@run_async
async def test_bound_im_issues_keep_authenticated_actor_and_separate_notifications(scheduled):
    from remote_control.store import DevicePrincipal
    from session_control.configuration import runtime_scope, validate_config
    from session_permissions import same_subagent_actor
    from tests.test_subagent_identity_followup import ACTOR, BRIDGE

    c = scheduled
    source = {"id": "sugar-assistant", "epoch": 7}
    c.store.put("host_sources", source["id"], {"enabled": True, "epoch": 7})
    plugin = DevicePrincipal(device_id=BRIDGE, name="bridge", scopes=frozenset({"read", "write"}),
                             credential_kind="plugin")
    inbound = {"_source": source, "_channel": "wechat", "_level": ACTOR["level"], "_subject": BRIDGE,
               "_sender": ACTOR["sender"], "_account": ACTOR["account"]}
    await c.control.start()
    try:
        row, _ = await c.service.execute(plugin, "session.create", {
            **inbound, "name": "daily", "work_dir": str(c.root)}, idempotency_key="im-daily")
        c.sid = row["session_id"]
        principal = c.service._turn_principal(c.service.principal(plugin), inbound, c.sid)
        with runtime_scope(c.sid, validate_config({}), principal=principal):
            task = await tool(context(c, c.sid), definition(name="B站日报", instructions="整理本期视频并收藏"))
        c.schedule = c.store.get("automations", task["id"])
        for day in (1, 2):
            c.assignment.update(prompt=f"制作第{day}期")
            await fire(c, f"issue-{day}", day)
            assert "自动通知" in c.results[-1], c.results
            for child in list(sub.subagent_registry.running_runs()):
                await sub.subagent_registry.wait(child, 5)
        await fire(c, "duplicate", 2)
        assert "本期已受理" in c.results[-1]
        assert len(c.executions) == 2 and len({t[0] for t in c.executions}) == 1
        notes = c.manager._load_pending_subagent_results(c.sid)
        assert len(notes) == 2 and {n["run_id"] for n in notes} == {t[1] for t in c.executions}
        assert all(same_subagent_actor(n["actor"], ACTOR) for n in notes)
    finally:
        await c.control.close()


@pytest.mark.parametrize("change", ["creator", "manual", "workspace", "profile", "capabilities", "stopped"])
@run_async
async def test_scheduled_reuse_rechecks_scope_and_never_hijacks_a_child(scheduled, change):
    c = scheduled
    try:
        await setup_schedule(c)
        await fire(c, "first", 1)
        assert len(c.executions) == 1, c.results
        child = c.executions[0][0]
        patch = {
            "creator": {"subagent_actor": {"level": "owner", "subject": "other"}},
            "manual": {"subagent_run_manual": True},
            "workspace": {"work_dir": str(c.root.parent)},
            "profile": {"model_profile_id": "gone"},
            "capabilities": {"authorized_dirs": [str(c.root.parent)]},
            "stopped": {"subagent_run_status": "interrupted"},
        }[change]
        c.manager.patch_subagent_metadata(child, patch)
        await fire(c, "second", 2)
        assert c.results[-1].startswith("Error:") and child not in c.results[-1], c.results
        assert len(c.executions) == 1 and len(c.store.list("scheduled_subagent_occurrences")) == 1
        assert len(c.manager.list_subagents_flat(c.sid, metadata_only=True)) == 1
    finally:
        await c.control.close()
