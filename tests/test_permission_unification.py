"""权限重构收口专项测试：入口守卫、身份控制轴、飞书建会话/审批边界与唯一审批服务。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

_FEISHU_PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "feishu-transport"
if str(_FEISHU_PLUGIN) not in sys.path:
    sys.path.insert(0, str(_FEISHU_PLUGIN))

import pytest
from fastapi.responses import HTMLResponse

import local_access as la
from remote_control.service import ControlDependencies
from remote_control.store import DevicePrincipal, RemoteControlStore
from session_control.errors import ControlError
from session_control.policy import IdentityService, Principal
from session_control.service import SessionControlService
from session_control.store import ControlStore


# ---------------------------------------------------------------------------
# 1. 统一本机 HTTP 入口守卫（覆盖 /api/security/*、防反代、自动种 HttpOnly Cookie）
# ---------------------------------------------------------------------------

def test_local_access_protects_security_and_plugin_writes(monkeypatch, tmp_path):
    monkeypatch.setenv("MYAGENT_SESSION_CONTROL_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("MYAGENT_LOCAL_TOKEN_STRICT", raising=False)
    la.reset_cache()
    try:
        for path in (
            "/api/security/settings",
            "/api/security/rules",
            "/api/security/extensions/mcp/demo/trust",
            "/api/plugins/demo/settings",
            "/sessions/s1/permissions",
        ):
            assert la.check_request(
                "POST",
                path,
                {"sec-fetch-site": "cross-site", "origin": "https://evil.example"},
                client_host="127.0.0.1",
                scheme="http",
                host="127.0.0.1:8192",
            ) == "local_cross_site_blocked"
            assert la.check_request(
                "POST",
                path,
                {"origin": "http://evil.example:8192"},
                client_host="127.0.0.1",
                scheme="http",
                host="127.0.0.1:8192",
            ) == "local_cross_origin_blocked"
            assert la.check_request(
                "POST",
                path,
                {"x-forwarded-for": "100.64.0.1"},
                client_host="127.0.0.1",
            ) == "local_proxy_blocked"
            assert la.check_request(
                "POST",
                path,
                {},
                client_host="192.168.1.50",
            ) == "local_non_loopback_blocked"

        # 独立鉴权前缀不受本机 UI 守卫误拦
        for prefix in ("/api/control/v1/rpc", "/api/remote/v1/pairings", "/api/browser/v1/messages"):
            assert la.check_request(
                "POST",
                prefix,
                {"origin": "chrome-extension://mdiicfkdpohkiccgjiomnlmokamaafbo"},
                client_host="127.0.0.1",
            ) == ""
    finally:
        la.reset_cache()


def test_local_access_issues_httponly_cookie_only_for_direct_loopback_ui(monkeypatch, tmp_path):
    monkeypatch.setenv("MYAGENT_SESSION_CONTROL_HOME", str(tmp_path / "state"))
    la.reset_cache()
    try:
        req = SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path="/"),
            client=SimpleNamespace(host="127.0.0.1"),
            headers={},
            cookies={},
        )
        resp = HTMLResponse("<html></html>")
        la.attach_local_token_cookie(resp, req)
        set_cookie = resp.headers.get("set-cookie", "")
        assert f"{la.COOKIE_NAME}={la.local_token()}" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=strict" in set_cookie or "samesite=strict" in set_cookie.lower()

        # 反代或非回环请求不得种下本地令牌 Cookie
        proxied_req = SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path="/settings"),
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"x-forwarded-for": "10.0.0.9"},
            cookies={},
        )
        resp_proxy = HTMLResponse("<html></html>")
        la.attach_local_token_cookie(resp_proxy, proxied_req)
        assert "set-cookie" not in resp_proxy.headers

        remote_req = SimpleNamespace(
            method="GET",
            url=SimpleNamespace(path="/"),
            client=SimpleNamespace(host="192.168.1.9"),
            headers={},
            cookies={},
        )
        resp_remote = HTMLResponse("<html></html>")
        la.attach_local_token_cookie(resp_remote, remote_req)
        assert "set-cookie" not in resp_remote.headers
    finally:
        la.reset_cache()


# ---------------------------------------------------------------------------
# 2. 控制面身份控制轴与飞书私聊/大群建会话 & 审批不放宽
# ---------------------------------------------------------------------------

class _StubSessionManager:
    def __init__(self, work_dir: Path):
        self.sessions_dir = work_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self.work_dir = work_dir
        self._sessions: dict[str, dict] = {}

    def _resolve_session_path(self, sid: str) -> Path:
        p = self.sessions_dir / sid
        p.mkdir(parents=True, exist_ok=True)
        return p

    def create_session_with_id(self, sid: str, *, work_dir="", model_profile_id="", created_by="", origin=""):
        self._sessions[sid] = {
            "id": sid,
            "name": sid,
            "work_dir": str(work_dir or self.work_dir),
            "created_by": created_by,
            "origin": origin,
            "shared": False,
        }
        return sid

    def set_session_name(self, sid: str, name: str):
        self._sessions[sid]["name"] = name

    def set_session_shared(self, sid: str, shared: bool):
        self._sessions[sid]["shared"] = bool(shared)

    def get_session_summary(self, sid: str):
        return dict(self._sessions[sid]) if sid in self._sessions else None

    def _load_metadata(self, sid: str):
        return dict(self._sessions.get(sid) or {})

    def list_sessions(self, include_archived=False):
        return list(self._sessions.values())


def _build_control_service(tmp_path: Path):
    manager = _StubSessionManager(tmp_path)

    async def fake_stream(*_a, **_kw):
        yield {"type": "final", "content": "ok"}

    deps = ControlDependencies(
        session_manager=manager,
        astream_events=fake_stream,
        reserve_start=lambda _s, _r: "tok",
        release_start=lambda _s, _t: None,
        is_stream_active=lambda _s: False,
    )
    remote_store = RemoteControlStore(tmp_path / "remote")
    control_store = ControlStore(tmp_path / "control.sqlite3")
    identities = IdentityService(control_store, remote_store)
    service = SessionControlService(deps, control_store, identities)
    return service, manager


def test_control_axis_enforced_for_private_group_whitelist_and_approvals(tmp_path):
    service, manager = _build_control_service(tmp_path)
    admin = Principal("admin-1", "Owner", admin=True, policy={"scope": "all", "capabilities": ["read"]})
    feishu_user = DevicePrincipal("feishu:u1", "Feishu U1", frozenset({"read", "write", "approvals"}), "feishu")

    async def scenario():
        # 私聊（private，control=3）允许新建会话
        res_dm, _ = await service.execute(
            feishu_user,
            "session.create",
            {"name": "私聊会话", "_level": "private", "_subject": "feishu-chat:oc_dm"},
            idempotency_key="dm-create-1",
        )
        assert res_dm["session_id"]

        # 大群普通成员（group，control=2）禁止新建会话
        with pytest.raises(ControlError) as group_denied:
            await service.execute(
                feishu_user,
                "session.create",
                {"name": "大群会话", "_level": "group", "_subject": "feishu-chat:oc_grp"},
                idempotency_key="grp-create-denied",
            )
        assert group_denied.value.code == "forbidden"

        # 群内白名单成员（whitelist，control=3）允许新建群会话
        res_grp, _ = await service.execute(
            feishu_user,
            "session.create",
            {"name": "大群共享会话", "shared": True, "_level": "whitelist", "_subject": "feishu-chat:oc_grp"},
            idempotency_key="grp-create-wl",
        )
        grp_sid = res_grp["session_id"]
        assert grp_sid

        # 即使传了 approvals scope，非机主（whitelist/private/group）调用 approval.resolve 一律被 control_allowed 拒绝
        for lvl in ("whitelist", "private", "group", "stranger"):
            with pytest.raises(ControlError) as appr_denied:
                await service.execute(
                    feishu_user,
                    "approval.resolve",
                    {"session_id": grp_sid, "approval_id": "ap-1", "approve": True, "_level": lvl, "_subject": "feishu-chat:oc_grp"},
                    idempotency_key=f"appr-denied-{lvl}",
                )
            assert appr_denied.value.code == "forbidden"

        # 管理员机主（admin=True）可以通过 control 校验进入审批裁决
        with pytest.raises(ControlError) as not_found:
            await service.execute(
                admin,
                "approval.resolve",
                {"session_id": grp_sid, "approval_id": "missing-ap", "decision": "allow_once"},
                idempotency_key="admin-appr-1",
            )
        assert not_found.value.code == "approval_not_pending"

    asyncio.run(scenario())


def test_feishu_adapter_private_creates_group_requires_whitelist_and_blocks_approve(tmp_path):
    from feishu_transport.adapter import FeishuTransportAdapter
    from feishu_transport.config import FeishuConfig
    from feishu_transport.store import FeishuStateStore
    from tests.test_feishu_adapter import _FakeSDK, _event

    service, _manager = _build_control_service(tmp_path)
    store = FeishuStateStore(tmp_path / "feishu")
    sdk = _FakeSDK()
    open_config = FeishuConfig(
        enabled=True,
        app_id="cli_test",
        app_secret="sec_test",
        state_dir=tmp_path / "feishu",
        group_require_mention=False,
    )
    wl_config = FeishuConfig(
        enabled=True,
        app_id="cli_test",
        app_secret="sec_test",
        state_dir=tmp_path / "feishu",
        allowed_open_ids=frozenset({"ou_wl"}),
        group_require_mention=False,
    )
    adapter = FeishuTransportAdapter(open_config, service, store, sdk_transport=sdk)
    wl_adapter = FeishuTransportAdapter(wl_config, service, store, sdk_transport=sdk)

    async def scenario():
        # 1. 私聊可直接 /new 新建会话
        await adapter.handle_event(_event("m-dm-new", "/new 我的私聊", chat_type="p2p", chat_id="oc_dm", open_id="ou_normal"))
        assert any("已新建并绑定会话" in r[1] for r in sdk.replies if r[0] == "m-dm-new")
        assert store.get_binding("p2p:on_1")

        # 2. 大群普通成员不可新建会话（直接发言或 /new 均拒绝）
        await adapter.handle_event(_event("m-grp-new", "/new 群会话", chat_type="group", chat_id="oc_big", open_id="ou_normal"))
        assert not store.get_binding("chat:oc_big")
        assert any("不可新建会话" in r[1] for r in sdk.replies if r[0] == "m-grp-new")

        # 3. 群内白名单成员触发 /new 成功建会话
        wl_ev = _event("m-grp-wl", "/new 团队群会话", chat_type="group", chat_id="oc_big", open_id="ou_wl")
        wl_ev["event"]["sender"]["sender_id"]["union_id"] = "on_wl"
        await wl_adapter.handle_event(wl_ev)
        assert store.get_binding("chat:oc_big")
        assert any("已新建并绑定会话" in r[1] for r in sdk.replies if r[0] == "m-grp-wl")

        # 4. 飞书 /approve 严格不放宽（哪怕是白名单成员）
        appr_ev = _event("m-appr", "/approve ap-123", chat_type="group", chat_id="oc_big", open_id="ou_wl")
        appr_ev["event"]["sender"]["sender_id"]["union_id"] = "on_wl"
        await wl_adapter.handle_event(appr_ev)
        assert any("不开放审批放行权" in r[1] for r in sdk.replies if r[0] == "m-appr")

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. 唯一规范审批服务（写入 grant 后再唤醒等待者）+ 确认旧双轨已彻底删除
# ---------------------------------------------------------------------------

def test_canonical_approval_resolve_via_control_service_writes_grant_before_wakeup(tmp_path, monkeypatch):
    import security.runtime as sec_runtime
    from human_interaction import HumanInteractionService
    from security.store import SecurityStore
    from tool_approval_gate import wait_tool_ui_approval_after_emit

    store = SecurityStore(tmp_path / "security.sqlite3")
    monkeypatch.setattr(sec_runtime, "_STORE", store)

    service, manager = _build_control_service(tmp_path)
    sid = manager.create_session_with_id("s-appr-1", work_dir=tmp_path)
    hi = HumanInteractionService(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    import human_interaction as hi_mod
    import human_interaction.service as hi_svc_mod

    monkeypatch.setattr(hi_mod, "_shared_human_interaction_service", hi, raising=False)
    monkeypatch.setattr(hi_svc_mod, "_shared_human_interaction_service", hi, raising=False)
    admin = Principal("admin-1", "Owner", admin=True, policy={"scope": "all", "capabilities": ["read"]})

    async def scenario():
        emitted = asyncio.Event()

        async def emit():
            emitted.set()

        waiter = asyncio.create_task(
            wait_tool_ui_approval_after_emit(
                sid,
                "ap-live-1",
                emit,
                metadata={
                    "_durable": True,
                    "tool": "run_shell",
                    "title": "安全权限请求",
                    "message": "echo hi",
                    "security_request_digest": "digest-abc-123",
                },
            )
        )
        await asyncio.wait_for(emitted.wait(), timeout=2)
        result, replayed = await service.execute(
            admin,
            "approval.resolve",
            {"session_id": sid, "approval_id": "ap-live-1", "approve": True},
            idempotency_key="resolve-live-1",
        )
        assert replayed is False
        assert result["ok"] is True
        approved = await asyncio.wait_for(waiter, timeout=2)
        assert approved is True
        # 确认 grant 已在唤醒前落盘，二次复验可直接消费
        assert store.consume_matching_grant(sid, "digest-abc-123", once_only=True) == "once"

    asyncio.run(scenario())


def test_legacy_duplicate_paths_are_removed():
    import agent_loop
    import remote_control.service as legacy_rc
    import webui

    assert not hasattr(legacy_rc, "SessionControlService")
    assert not hasattr(agent_loop, "_tool_ui_approval_spec")
    paths = {getattr(route, "path", "") for route in webui.fastapi_app.routes}
    assert "/sessions/{session_id}/tool-approval" not in paths
    assert "/sessions/{session_id}/approvals/{approval_id}/resolve" in paths


# ---------------------------------------------------------------------------
# 4. 插件用户（private / whitelist / group）发起定时任务与目录隔离、身份继承
# ---------------------------------------------------------------------------

from tests.test_session_control import composed  # noqa: F401


def test_plugin_private_and_whitelist_schedules_are_workspace_scoped_and_inherit_actor(composed, tmp_path, monkeypatch):
    import json
    import builtin_host_tools  # noqa: F401
    import session_control.integration as integration
    import session_permissions as sp
    from host_tool_registry import HostToolInvocationContext, host_tool_invokers
    from remote_control.store import DevicePrincipal
    from session_control.configuration import runtime_scope, validate_config
    from tool_registry import ToolOutcomeKind

    c = composed
    monkeypatch.setattr(integration, "_application", c.control)

    ws_a = tmp_path / "chat_a"
    ws_b = tmp_path / "chat_b"
    ws_a.mkdir()
    ws_b.mkdir()

    plugin_dev = DevicePrincipal(
        device_id="sugar:sugar-assistant:owner",
        name="Sugar Assistant",
        scopes=frozenset({"read", "write", "approvals"}),
        credential_kind="plugin",
    )
    remote_dev = DevicePrincipal(
        device_id="remote-phone",
        name="Phone",
        scopes=frozenset({"read", "write"}),
        credential_kind="device",
    )

    # 1. 插件拿得到 automation.* 写能力，但远程配对设备 device 拿不到
    plugin_principal = c.service.principal(plugin_dev)
    assert plugin_principal.permits("automation.create")
    assert plugin_principal.permits("session.config.update")
    assert not c.service.principal(remote_dev).permits("automation.create")
    assert not c.service.principal(remote_dev).permits("session.config.update")

    observed_levels: list[tuple[str, str, str]] = []
    orig_astream = c.service.deps.astream_events

    async def recording_astream(message, *, session_id="", **kwargs):
        actor = sp.get_turn_actor(session_id)
        observed_levels.append((session_id, actor["level"], actor["channel"]))
        async for ev in orig_astream(message, session_id=session_id, **kwargs):
            yield ev

    c.service.deps.astream_events = recording_astream

    src = c.store.put("host_sources", "sugar-assistant", {"enabled": True, "epoch": 1})
    source = {"id": "sugar-assistant", "epoch": src["epoch"]}

    async def scenario():
        await c.control.start()
        try:
            # 两个私聊各自在独立工作目录建会话（模拟小Sugar per_chat，带宿主注入的 _source）
            res_a, _ = await c.service.execute(
                plugin_dev,
                "session.create",
                {"name": "私聊A", "work_dir": str(ws_a), "_level": "private", "_subject": "sugar:sugar-assistant:owner", "_source": source},
                idempotency_key="create-a",
            )
            res_b, _ = await c.service.execute(
                plugin_dev,
                "session.create",
                {"name": "私聊B", "work_dir": str(ws_b), "_level": "private", "_subject": "sugar:sugar-assistant:owner", "_source": source},
                idempotency_key="create-b",
            )
            sid_a, sid_b = res_a["session_id"], res_b["session_id"]

            turn_priv_a = c.service._turn_principal(
                plugin_principal,
                {"_level": "private", "_subject": "sugar:sugar-assistant:owner", "_source": source, "_sender": "qq:a"},
                sid_a,
            )
            turn_priv_b = c.service._turn_principal(
                plugin_principal,
                {"_level": "private", "_subject": "sugar:sugar-assistant:owner", "_source": source, "_sender": "qq:b"},
                sid_b,
            )
            turn_group_a = c.service._turn_principal(
                plugin_principal,
                {"_level": "group", "_subject": "u-grp", "_source": {"id": "sugar-assistant"}},
                sid_a,
            )
            turn_wl_a = c.service._turn_principal(
                plugin_principal,
                {"_level": "whitelist", "_subject": "sugar:sugar-assistant:owner", "_source": source, "_sender": "qq:a"},
                sid_a,
            )

            # group 轮次的 Principal 剥离 automation.create，防止经 run_shell 令牌绕过
            assert not turn_group_a.permits("automation.create")
            # private 轮次自动收束到自己工作目录
            assert turn_priv_a.policy["scope"] == "workspace"
            assert turn_priv_b.policy["scope"] == "workspace"

            def mk_ctx(sid, call_id, ws):
                return HostToolInvocationContext(
                    session_id=sid,
                    run_id="r-1",
                    tool_call_id=call_id,
                    services={"session_manager": c.manager, "security_workspace": ws},
                )

            sched_def = {
                "action": "create",
                "name": "A 的每日提醒",
                "instructions": "提醒 A 看日程",
                "trigger": {"kind": "daily", "time": "09:00", "time_zone": "Asia/Shanghai"},
            }

            # 2. private 在自己目录创建、查看、修改定时任务成功
            with runtime_scope(sid_a, validate_config({}), principal=turn_priv_a):
                out_a = await host_tool_invokers.invoke("manage_scheduled_task", mk_ctx(sid_a, "c-a", ws_a), sched_def)
                assert out_a.kind is ToolOutcomeKind.COMPLETED, out_a.to_dict()
                task_a = json.loads(out_a.content)

                listed_a = await host_tool_invokers.invoke("scheduled_tasks", mk_ctx(sid_a, "l-a", ws_a), {"action": "list"})
                assert listed_a.kind is ToolOutcomeKind.COMPLETED
                assert [item["id"] for item in json.loads(listed_a.content)["items"]] == [task_a["id"]]

                # 不能跨工作目录给 B 的会话建定时任务
                cross_create = await host_tool_invokers.invoke(
                    "manage_scheduled_task",
                    mk_ctx(sid_a, "c-cross", ws_a),
                    {**sched_def, "name": "越权任务", "session_id": sid_b},
                )
                assert cross_create.kind is ToolOutcomeKind.FAILED

            # 3. private B 在工作目录 B 里完全看不见、也改/删不了 A 的任务
            with runtime_scope(sid_b, validate_config({}), principal=turn_priv_b):
                listed_b = await host_tool_invokers.invoke("scheduled_tasks", mk_ctx(sid_b, "l-b", ws_b), {"action": "list"})
                assert listed_b.kind is ToolOutcomeKind.COMPLETED
                assert json.loads(listed_b.content)["items"] == []

                get_a = await host_tool_invokers.invoke("scheduled_tasks", mk_ctx(sid_b, "g-a", ws_b), {"action": "get", "id": task_a["id"]})
                assert get_a.kind is ToolOutcomeKind.FAILED

                del_a = await host_tool_invokers.invoke(
                    "manage_scheduled_task",
                    mk_ctx(sid_b, "d-a", ws_b),
                    {"action": "delete", "id": task_a["id"], "expected_revision": task_a["revision"]},
                )
                assert del_a.kind is ToolOutcomeKind.FAILED

            # 4. group 身份即使绕过安全层直接调用也会在控制面被拒
            with runtime_scope(sid_a, validate_config({}), principal=turn_group_a):
                grp_out = await host_tool_invokers.invoke("manage_scheduled_task", mk_ctx(sid_a, "c-grp", ws_a), sched_def)
                assert grp_out.kind is ToolOutcomeKind.FAILED

            # 5. private 创建的任务触发执行时，turn_actor 严格继承 private（不提权到 owner）
            fire_a = await c.service.engine.fire(c.store.get("automations", task_a["id"]), "fire-priv", 1.0, manual=True)
            wait_a, _ = await c.service.execute(c.admin, "operation.wait", {"id": fire_a["operation_id"], "timeout": 5})
            assert wait_a["status"] == "succeeded"
            assert (sid_a, "private", "sugar-assistant") in observed_levels

            # 5b. private 在自己目录建 target_mode="new_once" 任务：新会话落在本目录、归属原主体、执行仍为 private
            with runtime_scope(sid_a, validate_config({}), principal=turn_priv_a):
                out_new = await host_tool_invokers.invoke(
                    "manage_scheduled_task",
                    mk_ctx(sid_a, "c-new-once", ws_a),
                    {**sched_def, "name": "A 的独立任务", "target_mode": "new_once"},
                )
                assert out_new.kind is ToolOutcomeKind.COMPLETED, out_new.to_dict()
                task_new = json.loads(out_new.content)
            fire_new = await c.service.engine.fire(c.store.get("automations", task_new["id"]), "fire-new", 1.5, manual=True)
            wait_new, _ = await c.service.execute(c.admin, "operation.wait", {"id": fire_new["operation_id"], "timeout": 5})
            assert wait_new["status"] == "succeeded"
            new_sid = wait_new["session_id"]
            assert new_sid and new_sid != sid_a
            assert (new_sid, "private", "sugar-assistant") in observed_levels
            new_meta = c.manager._load_metadata(new_sid) or {}
            assert new_meta.get("created_by") == "sugar:sugar-assistant:owner"
            assert Path(new_meta.get("work_dir", "")).resolve() == ws_a.resolve()

            # 6. whitelist 创建的任务同样生效，且触发时继承 whitelist（不提权到 owner）
            with runtime_scope(sid_a, validate_config({}), principal=turn_wl_a):
                out_wl = await host_tool_invokers.invoke(
                    "manage_scheduled_task",
                    mk_ctx(sid_a, "c-wl", ws_a),
                    {**sched_def, "name": "白名单提醒"},
                )
                assert out_wl.kind is ToolOutcomeKind.COMPLETED, out_wl.to_dict()
                task_wl = json.loads(out_wl.content)
            fire_wl = await c.service.engine.fire(c.store.get("automations", task_wl["id"]), "fire-wl", 2.0, manual=True)
            wait_wl, _ = await c.service.execute(c.admin, "operation.wait", {"id": fire_wl["operation_id"], "timeout": 5})
            assert wait_wl["status"] == "succeeded"
            assert (sid_a, "whitelist", "sugar-assistant") in observed_levels

            # 7. private 无法通过伪造 _level="owner" 或 "whitelist" 提权
            forged = c.service._actor_fields(turn_priv_a, {"_level": "whitelist"})
            assert forged["level"] == "private"
            forged_owner = c.service._actor_fields(turn_priv_a, {"_level": "owner"})
            assert forged_owner["level"] == "private"
        finally:
            await c.control.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5. 子代理身份继承、full_access 边界收束与身份拒绝审计
# ---------------------------------------------------------------------------

def test_subagent_inherits_parent_turn_actor_and_clears_on_exit(tmp_path, monkeypatch):
    import agent_subagent as sub
    import agent_loop
    import session_permissions as sp
    from session_control.configuration import _principal_context, runtime_scope, validate_config

    ws = tmp_path / "ws"
    ws.mkdir()

    class _FakeSubagentManager:
        def __init__(self, root: Path):
            self.sessions_dir = root / "sessions"
            self.sessions_dir.mkdir(parents=True, exist_ok=True)
            self._meta: dict[str, dict] = {
                "parent-s1": {"work_dir": str(ws)},
                "child-s1": {"work_dir": str(ws), "is_subagent": True, "parent_session_id": "parent-s1"},
            }
            for sid in self._meta:
                (self.sessions_dir / sid).mkdir(exist_ok=True)

        def _resolve_session_path(self, sid):
            return self.sessions_dir / sid

        def _get_session_path(self, sid):
            return self.sessions_dir / sid

        def _load_metadata(self, sid):
            return dict(self._meta.get(sid) or {})

        def clear_interrupt(self, sid, *_a, **_kw):
            pass

        def upsert_subagent_task(self, *_a, **_kw):
            pass

        def append_pending_subagent_result(self, *_a, **_kw):
            pass

        def patch_subagent_metadata(self, sid, patch):
            self._meta.setdefault(sid, {}).update(patch)

        def append_ui_event(self, *_a, **_kw):
            pass

        def write_subagent_output(self, *_a, **_kw):
            return ""

    fake_mgr = _FakeSubagentManager(tmp_path)
    monkeypatch.setattr(sub, "session_manager", fake_mgr)
    monkeypatch.setattr(sub, "_load_subagent_run_histories", lambda _cid, actor: ([], [], ""))
    monkeypatch.setattr(sub, "_commit_subagent_initial_turn", lambda *_a, **_kw: None)
    monkeypatch.setattr(sub, "_patch_subagent_run_lifecycle", lambda *_a, **_kw: None)
    monkeypatch.setattr(sub, "_persist_subagent_run_state", lambda *_a, **_kw: None)
    monkeypatch.setattr(sub.todo_manager, "sync_session_from_key_context", lambda *_a, **_kw: None)

    observed: list[tuple[str, str, str | None]] = []

    async def fake_react_node(state, emit=None):
        cid = state["session_id"]
        actor = sp.get_turn_actor(cid)
        p = _principal_context.get()
        observed.append((actor["level"], actor["channel"], p.id if p else None))
        return {**state, "final_response": "done"}

    monkeypatch.setattr(agent_loop, "react_node", fake_react_node)

    parent_principal = Principal(
        "sugar:sugar-assistant:owner",
        "Sugar Assistant",
        False,
        {"scope": "workspace", "workspace": str(ws), "capabilities": ["read", "session.send"]},
        "plugin",
        actor={"level": "private", "subject": "u-priv", "channel": "sugar-assistant", "label": "Sugar"},
    )

    async def scenario():
        sp.set_turn_actor("parent-s1", level="private", subject="u-priv", channel="sugar-assistant", label="Sugar")
        try:
            with runtime_scope("parent-s1", validate_config({}), principal=parent_principal):
                await sub._execute_subagent_run(
                    child_id="child-s1",
                    parent_session_id="parent-s1",
                    user_text="帮我查一下",
                    description="check",
                    subagent_type="explore",
                    resumed=False,
                    run_in_background=False,
                )
        finally:
            sp.clear_turn_actor("parent-s1")

        # 子代理严格继承 private 身份与父 Principal（绝不回落为 owner）
        assert observed == [("private", "sugar-assistant", "sugar:sugar-assistant:owner")]
        # 子代理结束后清理自身 turn_actor，不残留
        assert sp.turn_level("child-s1") == "owner"

    asyncio.run(scenario())


def test_permission_mode_decoupled_from_identity_and_audits_identity_denials(tmp_path, monkeypatch):
    import security.runtime as sec_runtime
    import session_permissions as sp
    from security.models import DecisionOutcome, PermissionMode
    from security.store import SecurityStore

    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    target_outside = outside / "secret.txt"

    store = SecurityStore(tmp_path / "security.sqlite3")
    store.set_global_permission_mode(PermissionMode.FULL_ACCESS.value)
    monkeypatch.setattr(sec_runtime, "_STORE", store)
    monkeypatch.setenv("SECURITY_ENABLED", "1")

    try:
        # 1. 全局模式保持不变，IM 主会话需要将写操作交给继承同一身份的子代理。
        sp.set_turn_actor("s-owner", level="owner")
        _, dec_owner, _ = sec_runtime.authorize_tool(
            session_id="s-owner",
            tool_name="write_file",
            arguments={"path": str(target_outside), "content": "hi"},
            workspace=ws,
        )
        assert dec_owner.outcome is DecisionOutcome.ALLOW

        sp.set_turn_actor("s-wl", level="whitelist", subject="u-wl", channel="sugar-assistant:feishu")
        _, dec_main, ctx_main = sec_runtime.authorize_tool(
            session_id="s-wl",
            tool_name="write_file",
            arguments={"path": str(target_outside), "content": "hi"},
            workspace=ws,
        )
        assert ctx_main.mode is PermissionMode.FULL_ACCESS
        assert dec_main.outcome is DecisionOutcome.DENY
        assert dec_main.rule_id == "im.main_session.delegate_to_subagent"

        sp.set_turn_actor("s-wl-child", level="whitelist", subject="u-wl",
                          channel="sugar-assistant:feishu", is_subagent=True)
        _, dec_wl, ctx_wl = sec_runtime.authorize_tool(
            session_id="s-wl-child",
            tool_name="write_file",
            arguments={"path": str(target_outside), "content": "hi"},
            workspace=ws,
        )
        assert ctx_wl.mode is PermissionMode.FULL_ACCESS
        assert dec_wl.outcome is DecisionOutcome.ALLOW

        # 2. 但目录 2 档（private）的硬边界仍拦截区外写，不被 full_access 绕过
        sp.set_turn_actor("s-priv", level="private", subject="u-priv", channel="sugar-assistant:feishu")
        _, dec_priv, _ = sec_runtime.authorize_tool(
            session_id="s-priv",
            tool_name="write_file",
            arguments={"path": str(target_outside), "content": "hi"},
            workspace=ws,
        )
        assert dec_priv.outcome is DecisionOutcome.DENY
        assert dec_priv.rule_id == "identity.directory_denied"

        # 3. 身份越档拒绝必须写入安全审计（event_type="identity_denial"）
        sp.set_turn_actor("s-grp", level="group", subject="u-grp", channel="sugar-assistant:feishu")
        _, dec_grp, _ = sec_runtime.authorize_tool(
            session_id="s-grp",
            tool_name="write_file",
            arguments={"path": str(ws / "a.txt"), "content": "hi"},
            workspace=ws,
        )
        assert dec_grp.outcome is DecisionOutcome.DENY
        with store._connect() as db:
            audits = [dict(row) for row in db.execute(
                "SELECT event_type, outcome, payload_json FROM audit_events WHERE session_id=?",
                ("s-grp",),
            ).fetchall()]
        assert any(
            row["event_type"] == "identity_denial"
            and row["outcome"] == "deny"
            and '"denied_by":"group"' in row["payload_json"]
            and '"tool":"write_file"' in row["payload_json"]
            for row in audits
        ), audits
    finally:
        for sid in ("s-owner", "s-wl", "s-wl-child", "s-priv", "s-grp"):
            sp.clear_turn_actor(sid)


def test_per_app_origin_composition_and_whitelist_control_scope(composed, tmp_path):
    c = composed
    ws_1 = tmp_path / "feishu_1"
    ws_2 = tmp_path / "feishu_2"
    ws_wx = tmp_path / "wechat_1"
    for d in (ws_1, ws_2, ws_wx):
        d.mkdir()
    plugin_dev = DevicePrincipal(
        device_id="sugar:sugar-assistant:owner",
        name="Sugar Assistant",
        scopes=frozenset({"read", "write", "approvals"}),
        credential_kind="plugin",
    )
    src = c.store.put("host_sources", "sugar-assistant", {"enabled": True, "epoch": 1})
    source = {"id": "sugar-assistant", "epoch": src["epoch"]}

    async def scenario():
        await c.control.start()
        try:
            fs1, _ = await c.service.execute(
                plugin_dev,
                "session.create",
                {"name": "飞书A", "work_dir": str(ws_1), "_level": "whitelist", "_channel": "feishu", "_source": source},
                idempotency_key="fs-1",
            )
            fs2, _ = await c.service.execute(
                plugin_dev,
                "session.create",
                {"name": "飞书B", "work_dir": str(ws_2), "_level": "whitelist", "_channel": "feishu", "_source": source},
                idempotency_key="fs-2",
            )
            wx1, _ = await c.service.execute(
                plugin_dev,
                "session.create",
                {"name": "微信A", "work_dir": str(ws_wx), "_level": "whitelist", "_channel": "wechat", "_source": source},
                idempotency_key="wx-1",
            )
            ui1, _ = await c.service.execute(
                c.admin,
                "session.create",
                {"name": "本机桌面会话", "work_dir": str(ws_1)},
                idempotency_key="ui-1",
            )
            assert (c.manager._load_metadata(fs1["session_id"]) or {}).get("origin") == "sugar-assistant:feishu"
            assert (c.manager._load_metadata(wx1["session_id"]) or {}).get("origin") == "sugar-assistant:wechat"

            # 飞书 whitelist 跨目录访问另一个飞书会话 → 放行
            got_fs2, _ = await c.service.execute(
                plugin_dev,
                "session.get",
                {"session_id": fs2["session_id"], "_level": "whitelist", "_channel": "feishu", "_source": source},
            )
            assert got_fs2["session"]["id"] == fs2["session_id"]

            # 飞书 whitelist 访问微信会话或本机 WebUI 会话 → 403 scope_denied
            with pytest.raises(ControlError) as exc_wx:
                await c.service.execute(
                    plugin_dev,
                    "session.get",
                    {"session_id": wx1["session_id"], "_level": "whitelist", "_channel": "feishu", "_source": source},
                )
            assert exc_wx.value.code == "scope_denied"
            with pytest.raises(ControlError) as exc_ui:
                await c.service.execute(
                    plugin_dev,
                    "session.get",
                    {"session_id": ui1["session_id"], "_level": "whitelist", "_channel": "feishu", "_source": source},
                )
            assert exc_ui.value.code == "scope_denied"

            # 同插件仍可在自己的细化子通道会话上写回 system_prompt
            cfg, _ = await c.service.execute(
                plugin_dev,
                "session.config.get",
                {"session_id": fs1["session_id"], "_level": "whitelist", "_channel": "feishu", "_source": source},
            )
            updated, _ = await c.service.execute(
                plugin_dev,
                "session.prompt.set",
                {
                    "session_id": fs1["session_id"],
                    "system_prompt": {"mode": "append", "text": "飞书人设"},
                    "expected_revision": cfg["revision"],
                    "_source": source,
                },
                idempotency_key="prompt-fs1",
            )
            assert updated["effective_from"] == "next_turn"
        finally:
            await c.control.close()

    asyncio.run(scenario())
