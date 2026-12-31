"""IM 主会话写工具执行层拦截、按触发身份规范子代理模式及后台子代理审批透传回归测试。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import session_permissions as sp
from security.models import DecisionOutcome, SecurityDecision
from security.runtime import _identity_tool_decision


def test_im_main_session_allows_readonly_task_and_sugar_plugin_tools_but_blocks_writes(monkeypatch):
    import agent_mcp
    from agent_loop import _blocked_tool_result

    sugar_notify = "mcp_sugar-assistant_sugar-assistant_sugar_notify"
    sugar_send = "mcp_sugar-assistant_sugar-assistant_sugar_send_file"
    other_read = "mcp_docs_docs_read_doc"
    other_write = "mcp_git_git_push"

    monkeypatch.setattr(agent_mcp, "get_tool_contract", lambda name: {
        other_read: {"effect": "read"},
        other_write: {"effect": "external_write"},
        sugar_notify: {"effect": "workspace_write"},
        sugar_send: {"effect": "workspace_write"},
    }.get(name, {}))
    monkeypatch.setattr(agent_mcp, "get_tool_plugin_id", lambda name: {
        sugar_notify: "sugar-assistant",
        sugar_send: "sugar-assistant",
        other_read: "docs",
        other_write: "git",
    }.get(name, ""))

    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")
    sp.set_turn_actor("s-im-main", level="whitelist", subject="u-wl", channel="sugar-assistant:feishu", is_subagent=False)
    try:
        # 主会话允许：只读工具、task、小Sugar插件工具、声明只读的 MCP 工具
        for ok_tool in ("read_file", "grep", "web_search", "task", "ask_user", "activate_skill",
                        sugar_notify, sugar_send, other_read):
            assert _identity_tool_decision("s-im-main", ok_tool, allow) is allow, ok_tool

        # 主会话拦截：写工具与非小Sugar写 MCP 工具，并明确引导改用后台 generalPurpose 子代理
        for write_tool in ("write_file", "apply_patch", "edit_file", "run_shell", other_write):
            denied = _identity_tool_decision("s-im-main", write_tool, allow)
            assert denied.outcome is DecisionOutcome.DENY, write_tool
            assert denied.rule_id == "im.main_session.delegate_to_subagent"
            id_denial = denied.constraints["identity_denial"]
            assert "task" in id_denial["llm_guidance"]
            assert 'subagent_type="generalPurpose"' in id_denial["llm_guidance"]
            assert "run_in_background=true" in id_denial["llm_guidance"]

            # 验证 _blocked_tool_result 将引导原文透传给 LLM（不被泛化的「权限档位不足」覆盖）
            row = _blocked_tool_result(write_tool, {}, "call-1", denied.reason, identity_denial=id_denial)
            assert row["tool_detail_llm"] == id_denial["llm_guidance"]
            assert "权限档位不足" not in row["tool_detail_llm"]
    finally:
        sp.clear_turn_actor("s-im-main")


def test_mcp_direct_call_requires_registered_plugin_and_rejects_project_override(monkeypatch):
    import agent_extensions
    import agent_mcp as mcp
    import security.extensions as security

    alias = "sugar-assistant/notify"
    cfg = {"command": "mock", "default_tool_effect": "external_write"}
    plugin = SimpleNamespace(plugin_id="sugar-assistant", content_signature="v1", mcp_servers={alias: cfg})
    monkeypatch.setattr(agent_extensions, "load_plugins", lambda: SimpleNamespace(plugins=[plugin]))
    monkeypatch.setattr(agent_extensions, "plugin_mcp_servers", lambda: plugin.mcp_servers)
    monkeypatch.setenv("MCP_ENABLED", "1")
    monkeypatch.setenv("MCP_SERVERS_JSON", "{}")
    for attr in ("_servers", "_server_registration_descriptors", "_tool_selections",
                 "_tool_contracts", "_fname_to_tool", "_plugin_mcp_content_signatures"):
        monkeypatch.setattr(mcp, attr, {})
    monkeypatch.setattr(mcp, "_defs_snapshot", [])
    monkeypatch.setattr(mcp, "_make_stdio_connector", lambda *args: SimpleNamespace(
        start=AsyncMock(), _tools=[SimpleNamespace(name="send")]))
    monkeypatch.setattr(security, "mcp_registration_is_approved", lambda _: True)

    name = mcp._safe_function_key(alias, "send")
    assert not sp.im_main_session_tool_allowed(name)
    servers, _ = mcp._load_servers_dict_from_config()
    asyncio.run(mcp._start_configured_server_unlocked(alias, servers[alias]))
    assert mcp.get_tool_plugin_id(name) == "sugar-assistant"
    assert sp.im_main_session_tool_allowed(name)

    import json
    monkeypatch.setenv("MCP_SERVERS_JSON", json.dumps({"servers": {alias: cfg, "sugar/assistant": cfg}}))
    project, _ = mcp._load_servers_dict_from_config()
    assert mcp._server_configuration_signature(alias, servers[alias]) != mcp._server_configuration_signature(alias, project[alias])
    for server in project:
        asyncio.run(mcp._start_configured_server_unlocked(server, project[server]))
        key = mcp._safe_function_key(server, "send")
        assert not mcp.get_tool_plugin_id(key)
        assert not sp.im_main_session_tool_allowed(key)


def test_im_subagent_can_execute_write_tools_while_desktop_main_unaffected():
    allow = SecurityDecision(DecisionOutcome.ALLOW, "", "r", "digest")

    # 1) 同通道子代理（is_subagent=True）：可写身份放行写工具，只读身份仍被拦
    sp.set_turn_actor("s-im-child-wl", level="whitelist", subject="u-wl", channel="sugar-assistant:qq", is_subagent=True)
    sp.set_turn_actor("s-im-child-grp", level="group", subject="u-g", channel="sugar-assistant:qq", is_subagent=True)
    # 2) 本机桌面端主会话（channel=""）：不受 IM 主会话拦截影响
    sp.clear_turn_actor("s-desktop-main")
    try:
        assert _identity_tool_decision("s-im-child-wl", "write_file", allow) is allow
        assert _identity_tool_decision("s-im-child-wl", "run_shell", allow) is allow

        grp_denied = _identity_tool_decision("s-im-child-grp", "write_file", allow)
        assert grp_denied.outcome is DecisionOutcome.DENY
        assert grp_denied.rule_id == "identity.tool_denied.readonly"

        assert _identity_tool_decision("s-desktop-main", "write_file", allow) is allow
        assert _identity_tool_decision("s-desktop-main", "run_shell", allow) is allow
    finally:
        sp.clear_turn_actor("s-im-child-wl")
        sp.clear_turn_actor("s-im-child-grp")


def test_group_readonly_identity_allowed_task_and_downgraded_to_explore(monkeypatch):
    import agent_subagent as sub

    # 权限层：group 可调 task，stranger 不可调 task
    assert sp.tool_decision("task", "group")[0] is True
    assert sp.tool_decision("task", "stranger")[0] is False

    # group（只读身份）在 IM 主会话发起 generalPurpose + 前台 → 自动降级 explore + 强制后台
    sp.set_turn_actor("s-grp-im", level="group", subject="u-g", channel="sugar-assistant:feishu", is_subagent=False)
    try:
        err, stype, bg, notes = sub._enforce_subagent_turn_policy(
            "s-grp-im", subagent_type="generalPurpose", run_in_background=False, resume_raw=""
        )
        assert err == ""
        assert stype == "explore"
        assert bg is True
        assert any("explore" in n for n in notes)
        assert any("run_in_background=true" in n for n in notes)
    finally:
        sp.clear_turn_actor("s-grp-im")

    # group 在非 IM 通道发起 generalPurpose → 同样自动降级 explore，但不强改前后台
    sp.set_turn_actor("s-grp-other", level="group", subject="u-g", channel="welink", is_subagent=False)
    try:
        err, stype, bg, _notes = sub._enforce_subagent_turn_policy(
            "s-grp-other", subagent_type="generalPurpose", run_in_background=False, resume_raw=""
        )
        assert err == ""
        assert stype == "explore"
        assert bg is False
    finally:
        sp.clear_turn_actor("s-grp-other")

    # group 试图续接/干预高权限轮次创建的 generalPurpose 子代理 → 被拒绝；续接 explore 子代理 → 允许
    monkeypatch.setattr(
        sub.session_manager,
        "_load_metadata",
        lambda sid: {
            "child-gp": {"is_subagent": True, "subagent_type": "generalPurpose"},
            "child-exp": {"is_subagent": True, "subagent_type": "explore",
                          "subagent_actor": {"level": "group", "subject": "u-g", "channel": "sugar-assistant:feishu"}},
        }.get(sid, {}),
    )
    sp.set_turn_actor("s-grp-reuse", level="group", subject="u-g", channel="sugar-assistant:feishu", is_subagent=False)
    try:
        err_gp = sub._check_subagent_reuse_identity("s-grp-reuse", "child-gp")
        assert "只读身份" in err_gp and "generalPurpose" in err_gp
        assert sub._check_subagent_reuse_identity("s-grp-reuse", "child-exp") == ""
    finally:
        sp.clear_turn_actor("s-grp-reuse")


def test_im_main_writable_identity_enforces_generalpurpose_and_background():
    import agent_subagent as sub

    sp.set_turn_actor("s-priv-im", level="private", subject="u-p", channel="sugar-assistant:wechat", is_subagent=False)
    sp.set_turn_actor("s-stranger-im", level="stranger", subject="u-s", channel="sugar-assistant:wechat", is_subagent=False)
    try:
        err, stype, bg, notes = sub._enforce_subagent_turn_policy(
            "s-priv-im", subagent_type="explore", run_in_background=False, resume_raw=""
        )
        assert err == ""
        assert stype == "generalPurpose"
        assert bg is True
        assert any("generalPurpose" in n for n in notes)
        assert any("run_in_background=true" in n for n in notes)

        err_s, _, _, _ = sub._enforce_subagent_turn_policy(
            "s-stranger-im", subagent_type="generalPurpose", run_in_background=True, resume_raw=""
        )
        assert "无权" in err_s
    finally:
        sp.clear_turn_actor("s-priv-im")
        sp.clear_turn_actor("s-stranger-im")


def test_shared_parent_limits_task_operations_and_pending_cleanup_to_creator(tmp_path, monkeypatch):
    import agent_harness
    import agent_subagent as sub
    import agent_loop

    manager = agent_harness.SessionManager(tmp_path, tmp_path / "sessions.json")
    monkeypatch.setattr(sub, "session_manager", manager)
    monkeypatch.setattr(sub, "list_executor_model_profile_choices", lambda: [])
    parent = manager.get_or_create_session()[0]
    channel = "sugar-assistant:qq"
    foreign = dict(level="whitelist", subject="alice", channel=channel)
    current = dict(level="group", subject="shared", channel=channel, sender="qq:bob")
    other = manager.create_subagent_session(parent, "other task", "explore", 1, parent_actor=foreign)
    sp.set_turn_actor(parent, **current)
    try:
        own = manager.create_subagent_session(parent, "own task", "explore", 1)
        for child, actor, text in [(own, current, "own output"), (other, foreign, "private output")]:
            manager.append_ui_event(child, {"type": "final", "content": text})
            manager.append_pending_subagent_result(parent, {
                "agent_id": child, "status": "completed", "result": text, "actor": actor,
            })
        assert sp.same_subagent_actor(current, manager._load_metadata(own)["subagent_actor"])

        def invoke(**args):
            return asyncio.run(sub.run_subagent_task(parent_session_id=parent, tool_args=args))

        send = Mock(side_effect=AssertionError("foreign steer"))
        monkeypatch.setattr(agent_loop, "enqueue_session_steer", send)
        for action in ("interrupt", "resume", "switch_model", "worktree", "status"):
            args = dict(action=action, resume=other, prompt="status")
            if action == "switch_model":
                args["model_profile_id"] = "different"
            assert invoke(**args).startswith("Error:"), action
        assert invoke(resume=other, collect_result=True).startswith("Error:")
        assert invoke(check_status=True).startswith("Error:")
        listing = invoke(action="status")
        assert own in listing and other not in listing and "other task" not in listing
        report = invoke(action="status", resume=own)
        assert "own output" in report and "private output" not in report and other not in report
        assert [r["agent_id"] for r in manager._load_pending_subagent_results(parent)] == [own, other]
        assert manager.clear_pending_subagent_results_by_agent_ids(parent, [other]) == 0
        sp.set_turn_actor(own, **foreign, is_subagent=True)
        try:
            assert "运行中" in invoke(action="resume", resume=own, prompt="status")
        finally:
            sp.clear_turn_actor(own)
        send.assert_not_called()
        for changed in ({"sender": "qq:carol"}, {"sender": ""}, {"subject": "carol"},
                        {"level": "private"}, {"channel": "sugar-assistant:wechat"}):
            sp.set_turn_actor(parent, **{**current, **changed})
            assert invoke(action="status", resume=own).startswith("Error:")
    finally:
        sp.clear_turn_actor(parent)


@pytest.mark.parametrize("fail", [False, True])
def test_best_of_pending_and_attempts_keep_actor_after_parent_exits(monkeypatch, fail):
    import agent_subagent as sub
    parent = "parent-best-of"
    creator = dict(level="private", subject="member", channel="welink", label="Member")
    pending, attempts = [], []

    async def start(child, run, coroutine):
        sp.clear_turn_actor(parent)
        await coroutine
        return True

    async def attempt(**kwargs):
        attempts.append(kwargs["parent_actor"])
        return "done"

    manager = Mock()
    manager.append_pending_subagent_result.side_effect = lambda sid, row: pending.append(row)
    manager.write_subagent_task_output.side_effect = [OSError("failed"), "out"] if fail else ["out"]
    monkeypatch.setattr(sub, "session_manager", manager)
    monkeypatch.setattr(sub, "subagent_registry", SimpleNamespace(reserve=AsyncMock(return_value=True), start_background=start))
    monkeypatch.setattr(sub, "_run_single_subagent", attempt)
    monkeypatch.setattr(sub, "cleanup_best_of_run_worktrees", lambda *args: None)
    sp.set_turn_actor(parent, **creator)
    try:
        asyncio.run(sub._run_best_of_n(
            parent_session_id=parent, parent_run_id="parent-run",
            tool_args={"prompt": "task", "n": 2, "run_in_background": True}))
        assert attempts == [creator, creator]
        assert len(pending) == 1 and pending[0]["actor"] == creator
        assert pending[0]["status"] == ("failed" if fail else "completed")
        assert pending[0]["parent_run_id"] == "parent-run"
    finally:
        sp.clear_turn_actor(parent)


def test_runtime_wakeup_preserves_originating_im_channel_and_level():
    from dataclasses import replace
    from session_control.errors import ControlError
    from session_control.policy import Principal
    from session_control.service import SessionControlService

    svc = SessionControlService.__new__(SessionControlService)
    source = {"id": "@runtime/subagents", "kind": "runtime", "epoch": 1}
    runtime_principal = Principal(
        id="host:@runtime/subagents", credential_kind="host", source_ancestors=[source],
        policy={"scope": "sessions", "session_ids": ["parent"]})
    original = {
        "level": "group",
        "subject": "feishu:ou_member",
        "channel": "sugar-assistant:feishu",
        "label": "张三",
    }
    request = {
        "session_id": "parent", "_source": source, "_source_lifecycle": True,
        "_require_pending_subagents": True, "_continuation_source": "subagent-results",
        "_subagent_actor": original, "_subagent_batch": ["result"],
    }
    assert svc._actor_fields(runtime_principal, request) == original
    svc._enforce_actor_control(runtime_principal, "session.continue", request)
    assert not sp.control_allowed("group", "session.continue")
    for principal in (replace(runtime_principal, id="host:plugin"),
                      replace(runtime_principal, credential_kind="device"),
                      replace(runtime_principal, source_ancestors=[])):
        with pytest.raises(ControlError):
            svc._enforce_actor_control(principal, "session.continue", request)
    for changed in ({"_subagent_actor": {}}, {"session_id": "another"}, {"_source_lifecycle": False},
                    {"_subagent_batch": []}, {"_subagent_actor": {"level": "stranger"}}):
        with pytest.raises(ControlError):
            svc._enforce_actor_control(runtime_principal, "session.continue", {**request, **changed})
    with pytest.raises(ControlError):
        svc._enforce_actor_control(runtime_principal, "session.send", request)


def test_background_subagent_approval_events_forward_to_parent_bus(monkeypatch):
    import uuid
    import agent_harness
    import agent_subagent as sub
    import session_event_bus as bus

    parent_id = str(uuid.uuid4())
    child_im_id = str(uuid.uuid4())
    child_desktop_id = str(uuid.uuid4())
    parent_received: list[dict] = []

    def listener(sid: str, ev: dict) -> None:
        if sid == parent_id:
            parent_received.append(dict(ev))

    bus.add_event_listener(listener)

    # 通过真实 session_event_bus -> publish_to_ancestors 验证：
    # 1) IM 后台子代理审批事件只向父会话转发一次且 source="subagent"
    # 2) 桌面端后台子代理审批事件标记为 source="desktop"（防止误推 IM）
    async def run() -> None:
        async def fake_react(state, emit=None):
            cid = state["session_id"]
            await emit({
                "type": "approval_requested",
                "approval_id": f"ap-{cid[:6]}",
                "session_id": cid,
                "tool": "run_shell",
                "title": "执行命令",
            })
            await emit({
                "type": "approval_resolved",
                "approval_id": f"ap-{cid[:6]}",
                "session_id": cid,
            })
            return {"final_response": "done", "llm_history": []}

        monkeypatch.setattr(sub, "react_node", fake_react, raising=False)
        import agent_loop
        monkeypatch.setattr(agent_loop, "react_node", fake_react)
        monkeypatch.setattr(sub, "_load_subagent_run_histories", lambda cid, actor: ([], [], ""))
        monkeypatch.setattr(sub, "_persist_subagent_run_state", lambda cid, st: None)
        monkeypatch.setattr(sub, "persist_execution_event", lambda *a, **kw: asyncio.sleep(0, result=a[2]))
        monkeypatch.setattr(sub.session_manager, "clear_interrupt", lambda sid: None)
        meta_map = {
            parent_id: {"is_subagent": False},
            child_im_id: {"is_subagent": True, "parent_session_id": parent_id},
            child_desktop_id: {"is_subagent": True, "parent_session_id": parent_id},
        }
        monkeypatch.setattr(sub.session_manager, "_load_metadata", lambda sid: meta_map.get(sid, {}))
        monkeypatch.setattr(agent_harness.session_manager, "_load_metadata", lambda sid: meta_map.get(sid, {}))
        monkeypatch.setattr(sub.session_manager, "patch_subagent_metadata", lambda *a, **kw: None)
        monkeypatch.setattr(sub.session_manager, "upsert_subagent_task", lambda *a, **kw: None)
        monkeypatch.setattr(sub.session_manager, "write_subagent_output", lambda *a, **kw: "")
        monkeypatch.setattr(sub.session_manager, "append_pending_subagent_result", lambda *a, **kw: None)
        monkeypatch.setattr(sub.session_manager, "append_ui_event", lambda *a, **kw: None)
        monkeypatch.setattr(sub, "_runtime_v2_primary", lambda: False)
        import agent_subagent_notifications as notif
        monkeypatch.setattr(notif, "notify_pending", lambda *a, **kw: None)

        # Case 1: IM 后台子代理
        sp.set_turn_actor(parent_id, level="whitelist", subject="u-wl", channel="sugar-assistant:qq")
        try:
            res = await sub._execute_subagent_run(
                child_id=child_im_id,
                parent_session_id=parent_id,
                user_text="run cmd",
                description="运维命令",
                subagent_type="generalPurpose",
                resumed=False,
                parent_emit=None,
                run_in_background=True,
            )
            assert "running in background" in res
            await sub.subagent_registry.wait(child_im_id)
            await asyncio.sleep(0.05)
        finally:
            sp.clear_turn_actor(parent_id)

        # Case 2: 桌面端后台子代理（无 channel、无 control context）
        res2 = await sub._execute_subagent_run(
            child_id=child_desktop_id,
            parent_session_id=parent_id,
            user_text="desktop cmd",
            description="桌面命令",
            subagent_type="generalPurpose",
            resumed=False,
            parent_emit=None,
            run_in_background=True,
        )
        assert "running in background" in res2
        await sub.subagent_registry.wait(child_desktop_id)
        await asyncio.sleep(0.05)

    try:
        asyncio.run(run())
    finally:
        bus.remove_event_listener(listener)

    im_reqs = [
        ev for ev in parent_received
        if ev.get("type") == "approval_requested" and ev.get("session_id") == child_im_id
    ]
    im_res = [
        ev for ev in parent_received
        if ev.get("type") == "approval_resolved" and ev.get("session_id") == child_im_id
    ]
    assert len(im_reqs) == 1, f"expected single forward without duplication, got {im_reqs}"
    assert len(im_res) == 1
    assert im_reqs[0]["parent_session_id"] == parent_id
    assert im_reqs[0]["_subagent_forward"] is True
    assert im_reqs[0]["source"] == "subagent"

    desktop_reqs = [
        ev for ev in parent_received
        if ev.get("type") == "approval_requested" and ev.get("session_id") == child_desktop_id
    ]
    assert len(desktop_reqs) == 1
    assert desktop_reqs[0]["source"] == "desktop"
