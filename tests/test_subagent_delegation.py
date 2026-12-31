"""Regression tests for task reuse guidance, progress snapshots and delivery."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

import agent_harness
import agent_subagent as sub
import session_permissions as permissions


@pytest.fixture
def family(monkeypatch, tmp_path):
    import agent_loop
    monkeypatch.setenv("RUNTIME_VERSION", "2")
    manager = agent_harness.SessionManager(tmp_path, tmp_path / "sessions.json")
    monkeypatch.setattr(sub, "session_manager", manager)
    monkeypatch.setattr(agent_harness, "session_manager", manager)
    monkeypatch.setattr(agent_loop, "session_manager", manager)
    monkeypatch.setattr(sub, "subagent_registry", sub.SubagentTaskRegistry())
    monkeypatch.setattr(sub, "list_executor_model_profile_choices", lambda: [])
    parent = manager.get_or_create_session()[0]
    actor = dict(level="whitelist", subject="group", channel="sugar-assistant:qq", sender="bob")
    permissions.set_turn_actor(parent, **actor)
    try:
        child = manager.create_subagent_session(parent, "修复登录页面", "generalPurpose", 1)
        yield manager, parent, child, actor
    finally:
        permissions.clear_turn_actor(parent)


def invoke(parent, **args):
    return asyncio.run(sub.run_subagent_task(parent_session_id=parent, tool_args=args))


def start(manager, parent, child):
    assert asyncio.run(sub.subagent_registry.reserve(child, "current", parent_session_id=parent))
    manager.patch_subagent_metadata(child, {
        "subagent_run_id": "current", "subagent_run_status": "running",
        "subagent_run_started_at": (datetime.now(timezone.utc) - timedelta(seconds=132)).isoformat(),
    })


def test_actor_scoped_directory_in_im_feedback_and_compaction(family, monkeypatch):
    from agent_loop import _blocked_tool_result, _refresh_subagent_directory
    from agent_messages import UserMessage
    from security.models import DecisionOutcome, SecurityDecision
    from security.runtime import _identity_tool_decision

    manager, parent, child, actor = family
    active = manager.create_subagent_session(parent, "修复接口", "generalPurpose", 1)
    start(manager, parent, active)
    foreign = manager.create_subagent_session(parent, "其他用户任务", "generalPurpose", 1,
                                             parent_actor={**actor, "sender": "alice"})
    nested = manager.create_subagent_session(child, "嵌套任务", "generalPurpose", 2, parent_actor=actor)
    monkeypatch.setattr(manager, "_load_ui_events_for_active_runtime", Mock(side_effect=AssertionError))
    denied = _identity_tool_decision(parent, "apply_patch", SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest"))
    result = _blocked_tool_result("apply_patch", {}, "call", denied.reason, session_id=parent,
                                  run_id="im-run",
                                  identity_denial=denied.constraints["identity_denial"])
    hint = result["tool_detail_llm"]
    assert child in hint and "修复登录页面" in hint and "空闲 · resume" in hint
    assert active in hint and "运行中 · resume" in hint
    assert 'action="status"' in hint and "steer" not in hint
    assert foreign not in hint and "其他用户任务" not in hint and nested not in hint
    assert child not in result["tool_detail_log"] and child not in result["tool_detail_ui"]
    assert "collect" not in hint
    from agent_subagent_directory import consulted
    assert consulted(parent, actor, "im-run") and not consulted(parent, actor, "another")
    again = _blocked_tool_result("apply_patch", {}, "call2", denied.reason, session_id=parent,
                                 run_id="im-run", identity_denial=denied.constraints["identity_denial"])
    assert child not in again["tool_detail_llm"] and 'action="status"' in again["tool_detail_llm"]
    state = {"session_id": parent, "_prompt_turn_cache": {"source_count": 1}}
    messages = [UserMessage("需求")]
    _refresh_subagent_directory(state, messages)
    assert len(messages) == 2 and child in messages[-1].content and foreign not in messages[-1].content
    assert "_prompt_turn_cache" not in state
    manager.patch_subagent_metadata(child, {"archived": True})
    _refresh_subagent_directory(state, messages)
    assert len(messages) == 2 and child not in messages[-1].content and active in messages[-1].content
    manager._load_ui_events_for_active_runtime.assert_not_called()


def test_notifications_and_snapshot_preserve_responses_prefix(family):
    from agent_loop import _refresh_subagent_directory
    from agent_messages import UserMessage, AssistantMessage, SystemMessage
    from agent_openai import messages_to_openai_params
    from agent_tokenizer import messages_for_openai_turns
    from llm.transport import _responses_request_body

    manager, parent, child, _ = family

    def request(history):
        msgs = [SystemMessage("stable instructions"), *messages_for_openai_turns(history)]
        return _responses_request_body({"model": "test", "messages": messages_to_openai_params(msgs)},
                                       stream=False)[0]

    history = [UserMessage("任务"), AssistantMessage("已委派")]
    before = request(history)
    _refresh_subagent_directory({"session_id": parent}, history)
    snapshot = request(history)
    line = manager._pending_subagent_notification_line(
        {"agent_id": child, "description": "修复", "status": "completed", "result": "执行成功"})
    history.append(SystemMessage("[后台子代理更新]\n" + line))
    after = request(history)
    assert before["instructions"] == snapshot["instructions"] == after["instructions"]
    assert before["prompt_cache_key"] == snapshot["prompt_cache_key"] == after["prompt_cache_key"]
    assert before["input"] == snapshot["input"][:-1] == after["input"][:-2]
    assert snapshot["input"] == after["input"][:-1]
    assert child in str(snapshot["input"][-1]) and "执行成功" in str(after["input"][-1])


def test_running_status_is_immediate_and_only_reads_current_public_progress(family, monkeypatch):
    from session_event_bus import publish_session_event
    from session_todo_extension import write_todo_extension

    manager, parent, child, actor = family
    start(manager, parent, child)
    wait = Mock(side_effect=AssertionError("status must not wait"))
    monkeypatch.setattr(sub.subagent_registry, "wait", wait)
    write_todo_extension(manager, child, [
        {"id": "1", "text": "检查页面", "status": "completed"},
        {"id": "2", "text": "对接接口", "status": "in_progress"},
    ], run_id="current")
    for event in [
        {"type": "llm_response", "content": "prior-run", "run_id": "old"},
        {"type": "final", "content": "prior-final", "run_id": "old"},
        {"type": "llm_reasoning", "content": "private-thought"},
        {"type": "llm_response", "content": "发现接口不匹配，password=secretvalue"},
        {"type": "tool_call", "tool": "read_file", "args": {"path": "login.py", "other": "private"},
         "result": "raw-tool-output", "tool_call_id": "read", "status": {"ok": False, "code": "file_missing"}},
        {"type": "approval_requested", "approval_id": "a1", "tool": "run_shell", "status": "pending"},
        {"type": "error", "content": "检查失败"},
    ]:
        manager.append_ui_event(child, {"run_id": "current", **event})
    asyncio.run(publish_session_event(child, {
        "type": "tool_pending", "ephemeral": True, "run_id": "current", "tool_call_id": "write",
        "tool": "edit_file", "args": {"path": "test.py", "content": "raw-edit"},
    }))
    # Even if the terminal notification arrived immediately before task cleanup,
    # reading a running child must not consume it.
    manager.append_pending_subagent_result(parent, {
        "actor": actor, "agent_id": child, "status": "completed", "run_id": "current",
        "result": "queued-final", "parent_run_id": "parent-run",
    })
    listing = invoke(parent, action="status")
    assert child in listing and "running" in listing and "queued-final" not in listing
    for _ in range(2):
        result = invoke(parent, action="status", resume=child)
        for expected in (child, "运行中", "2分", "1/2", "检查页面", "对接接口", "发现接口不匹配",
                         "read_file login.py", "file_missing", "edit_file test.py", "等待审批", "检查失败", "自动通知"):
            assert expected in result, result
        for hidden in ("private", "prior-", "secretvalue", "raw-tool-output", "raw-edit", "queued-final"):
            assert hidden not in result
        assert len(manager._load_pending_subagent_results(parent)) == 1
    assert "Queued follow-up" in invoke(parent, action="resume", resume=child, prompt="补充测试")
    wait.assert_not_called()
    asyncio.run(sub.subagent_registry.unregister(child, "current"))
    manager.patch_subagent_metadata(child, {"subagent_run_status": "completed"})
    assert "queued-final" in invoke(parent, action="status", resume=child)
    assert manager._load_pending_subagent_results(parent)[0]["result"] == "queued-final"


@pytest.mark.parametrize("status, label", [("completed", "已完成"), ("failed", "失败"), ("interrupted", "已中断")])
def test_terminal_status_is_run_scoped_and_preserves_notifications(family, status, label):
    manager, parent, child, actor = family
    manager.patch_subagent_metadata(child, {"subagent_run_id": "current", "subagent_run_status": status})
    manager.append_ui_event(child, {"type": "final", "run_id": "old", "content": "outdated-final"})
    for rid in ("current", "another"):
        manager.append_pending_subagent_result(parent, {
            "agent_id": child, "run_id": rid, "actor": actor, "status": status,
            "result": rid + "-result", "parent_run_id": "parent-run",
        })
    result = invoke(parent, action="status", resume=child)
    assert label in result and result.count("current-result") == 1
    assert "outdated-final" not in result and "another-result" not in result
    assert [row["run_id"] for row in manager._load_pending_subagent_results(parent)] == ["current", "another"]


def test_background_feedback_and_plan_tool_scope():
    for resumed in (False, True):
        reply = sub._format_subagent_result(child_session_id="c", description="登录", subagent_type="generalPurpose",
                                            final_response="", resumed=resumed, status="running")
        assert "自动通知" in reply and "结束当前轮次" in reply
        assert "collect" not in reply and "status" not in reply
    tools = [{"type": "function", "function": {"name": "update_todo"}}]
    meta = {"is_subagent": True, "subagent_type": "generalPurpose"}
    assert sub.filter_tools_for_session(tools, meta) == tools
    for limit in ({"subagent_type": "explore"}, {"readonly_strict": True}, {"tool_deny": ["update_todo"]}):
        assert sub.filter_tools_for_session(tools, {**meta, **limit}) == []


def test_live_background_resume_status_then_automatic_delivery(family, monkeypatch):
    """Drive the real background registry and V2 history, stopping only the model call."""
    import threading
    import agent_loop
    import execution_metrics
    from agent_messages import AssistantMessage
    from session_todo_extension import write_todo_extension

    manager, parent, child, actor = family
    ready, finish = threading.Event(), threading.Event()
    monkeypatch.setattr(execution_metrics, "start_run", lambda *a, **kw: None)
    monkeypatch.setattr(execution_metrics, "finish_run", lambda *a, **kw: None)

    async def react(state, emit):
        assert state["session_id"] == child
        rid = state["_subagent_run_id"]
        write_todo_extension(manager, child, [{"id": "1", "text": "验证修复", "status": "in_progress"}],
                             run_id=rid)
        await emit({"type": "llm_response", "content": "已定位登录问题", "react_iter": 1})
        await emit({"type": "tool_execution_state", "ephemeral": True, "tool": "run_shell",
                    "tool_call_id": "shell", "status": "running", "react_iter": 1})
        ready.set()
        assert await asyncio.to_thread(finish.wait, 5)
        state["final_response"] = "已修复并验证"
        state["llm_history"].append(AssistantMessage(content=state["final_response"], metadata={"is_final": True}))
        return state

    monkeypatch.setattr(agent_loop, "react_node", react)

    async def scenario():
        result = await sub.run_subagent_task(
            tool_args={"action": "resume", "resume": child, "prompt": "验证问题", "run_in_background": False},
            parent_session_id=parent, parent_run_id="rootrun")
        try:
            assert "修复登录页面" in result and "自动通知" in result
            assert "collect" not in result and "status" not in result
            assert await asyncio.to_thread(ready.wait, 3)
            progress = await asyncio.wait_for(sub.run_subagent_task(
                tool_args={"action": "status", "resume": child}, parent_session_id=parent), 2)
            assert "已定位登录问题" in progress and "验证修复" in progress and "run_shell" in progress
            assert sub.subagent_registry.is_running(child)
            assert not manager.has_pending_subagent_notifications(parent)
        finally:
            finish.set()
            await sub.subagent_registry.wait(child, 5)
        for _ in range(2):
            report = await sub.run_subagent_task(
                tool_args={"action": "status", "resume": child}, parent_session_id=parent)
            assert "已修复并验证" in report and "已完成" in report
        rows = manager.claim_pending_subagent_notifications(parent, "claim", parent_run_id="rootrun")
        assert len(rows) == 1 and rows[0]["status"] == "completed"
        assert "已修复并验证" in manager._pending_subagent_notification_line(rows[0])
        manager.resolve_pending_subagent_claim(parent, "claim", consumed=True)
        assert not manager.has_pending_subagent_notifications(parent)
        final = await sub.run_subagent_task(
            tool_args={"action": "status", "resume": child}, parent_session_id=parent)
        assert final.count("已修复并验证") == 1 and "已完成" in final, final

    asyncio.run(scenario())


def test_native_compaction_preserves_committed_prefix_and_appends_same_note(family, monkeypatch):
    import agent_loop
    from agent_messages import UserMessage, SystemMessage
    from agent_tokenizer import messages_for_openai_turns

    _, parent, child, _ = family
    prefix = [UserMessage("先前任务"), SystemMessage("[子代理目录]\n上次快照")]
    history = list(prefix)
    request = messages_for_openai_turns(history)
    prefix_text = [m.content for m in request]
    state = {"session_id": parent, "llm_history": history}
    persist = Mock()
    monkeypatch.setattr(agent_loop, "_persist_state_with_model_append", persist)
    agent_loop._refresh_subagent_directory(state, history, native_request=request)
    persist.assert_called_once_with(state, history[-1])
    assert history[:-1] == prefix
    assert [m.content for m in request[:-1]] == prefix_text
    assert child in request[-1].content
    assert request[-1].content == messages_for_openai_turns(history)[-1].content


def test_status_preserves_legacy_progress_after_interruption(family, monkeypatch):
    manager, parent, child, _ = family
    monkeypatch.setattr(sub, "_runtime_v2_primary", lambda: False)
    manager.patch_subagent_metadata(child, {"subagent_run_status": "interrupted", "subagent_run_error": "用户停止"})
    monkeypatch.setattr(manager, "_load_ui_events", lambda _: [
        {"type": "final", "content": "上轮产物"},
        {"type": "user", "content": "这轮任务"},
        {"type": "llm_response", "content": "已完成分析"},
    ])
    monkeypatch.setattr(manager, "get_todo_plan_snapshot", lambda _: {
        "items": [{"status": "pending", "text": "执行验证"}]})
    result = invoke(parent, action="status", resume=child)
    assert "已中断" in result and "用户停止" in result
    assert "执行验证" in result and "已完成分析" in result and "上轮产物" not in result


def test_answered_question_and_granted_approval_are_no_longer_blockers(family):
    manager, parent, child, _ = family
    start(manager, parent, child)
    for event in [
        {"type": "approval_requested", "approval_id": "a1", "title": "授权命令"},
        {"type": "interaction_requested", "interaction_id": "q1", "questions": [{"question": "选择配置"}]},
    ]:
        manager.append_ui_event(child, {"run_id": "current", **event})
    result = invoke(parent, action="status", resume=child)
    assert "等待审批 授权命令" in result and "等待用户协助 选择配置" in result
    for event in [
        {"type": "approval_resolved", "approval_id": "a1"},
        {"type": "interaction_resolved", "interaction_id": "q1"},
    ]:
        manager.append_ui_event(child, {"run_id": "current", **event})
    result = invoke(parent, action="status", resume=child)
    assert "等待审批" not in result and "等待用户协助" not in result


def test_terminal_notifications_include_outcome_and_followup_hint():
    from agent_subagent_results import format_pending_subagent_notification

    for status, label in (("failed", "失败"), ("interrupted", "已中断"), ("completed", "已完成")):
        text = format_pending_subagent_notification(
            {"agent_id": "c1", "description": "登录", "result": "结果", "status": status})
        assert label in text and "c1" in text and "resume" in text
    assert not format_pending_subagent_notification({"agent_id": "c1", "status": "running"})
