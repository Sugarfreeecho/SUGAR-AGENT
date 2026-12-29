import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from runtime_lifecycle import (LifecycleConflict, LifecycleStore, RuntimeLifecycle,
                               invoke_restart, supervisor_environment)
from lifecycle_supervisor import RestartMailbox, backend_ready


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    store = LifecycleStore(tmp_path / "state.sqlite3")
    mailbox = RestartMailbox("controller", "secret", store=store)
    interrupts = []
    manager = SimpleNamespace(sessions_dir=tmp_path / "sessions",
                              request_interrupt=lambda *a, **k: interrupts.append((a, k)))
    env = supervisor_environment("controller", "secret", "old-instance")
    service = RuntimeLifecycle(manager, store=store, environment=env)
    monkeypatch.setattr(service, "impact", lambda: {"running_tasks": 1, "background_jobs": 0, "terminals": 0})
    service.mark_ready()
    return service, mailbox, interrupts


def request(service, **kwargs):
    return service.request(session_id="session", run_id="run", tool_call_id="tool",
                           reason="修改后端后加载新代码", **kwargs)


def test_no_supervisor_means_no_request(tmp_path):
    service = RuntimeLifecycle(SimpleNamespace(sessions_dir=tmp_path), store=LifecycleStore(tmp_path / "state"), environment={})
    with pytest.raises(LifecycleConflict, match="restart_unavailable"):
        request(service)


def test_tool_request_requires_checkpoint_before_supervisor_claim(lifecycle):
    service, mailbox, _ = lifecycle
    record = request(service)
    assert record["phase"] == "authorized"
    assert mailbox.tick() is None
    service.checkpoint(record["restart_id"], "session", "run")
    claimed = mailbox.tick()
    assert claimed["phase"] == "draining"
    assert claimed["expected_new_instance_id"] != service.instance_id
    assert mailbox.tick() is None


def test_duplicate_requests_and_concurrent_claims_claim_once(lifecycle):
    service, mailbox, _ = lifecycle
    record = request(service)
    assert request(service)["restart_id"] == record["restart_id"]
    service.checkpoint(record["restart_id"], "session", "run")
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: mailbox.tick(), range(12)))
    assert sum(item is not None for item in claims) == 1


def test_foreign_checkpoint_and_wrong_supervisor_secret_rejected(lifecycle):
    service, mailbox, _ = lifecycle
    record = request(service)
    with pytest.raises(LifecycleConflict):
        service.checkpoint(record["restart_id"], "session", "wrong-run")
    service.checkpoint(record["restart_id"], "session", "run")
    assert service.store.claim(mailbox.supervisor_id, "not-the-secret") is None
    assert mailbox.tick() is not None


def test_new_instance_restores_result_and_resume_choice_before_recovery(lifecycle):
    service, mailbox, interrupts = lifecycle
    record = request(service, resume_hint="检查新功能")
    service.store.transition(record["restart_id"], "authorized", resume_requester=False)
    service.checkpoint(record["restart_id"], "session", "run")
    operation = mailbox.tick()
    service.store.transition(record["restart_id"], "stopping")
    mailbox.starting(operation)
    restored = RuntimeLifecycle(service.manager, store=service.store, environment=mailbox.environment(operation=operation))
    assert interrupts[-1] == (("session",), {"reason": "manual_stop"})
    restored.mark_ready()
    result = restored.status(record["restart_id"])["operations"][0]
    assert result["phase"] == "completed"
    assert result["new_instance_id"] == restored.instance_id
    assert result["resume_hint"] == "检查新功能"
    assert mailbox.tick() is None


def test_restart_receipt_is_written_once_without_finishing_the_user_turn(lifecycle):
    from runtime_v2 import RuntimeHistoryOps, RuntimeModelProjection, RuntimeMirror, RuntimeUiProjection
    service, mailbox, _ = lifecycle
    root = service.manager.sessions_dir
    service.manager.repository = SimpleNamespace(sessions_dir=root)
    service.manager.get_session_summary = lambda _: {"id": "session"}
    ops = RuntimeHistoryOps(root)
    ops.append_model_message("session", "user", "请修改后端并验证")
    mirror = RuntimeMirror(root)
    mirror.mirror_ui_event("session", {"type": "user", "content": "请修改后端并验证"})
    record = request(service, resume_hint="验证修改生效")
    service.checkpoint(record["restart_id"], "session", "run")
    operation = mailbox.tick()
    service.store.transition(record["restart_id"], "stopping")
    mailbox.starting(operation)
    environment = mailbox.environment(operation=operation)
    RuntimeLifecycle(service.manager, store=service.store, environment=environment)
    RuntimeLifecycle(service.manager, store=service.store, environment=environment)
    messages = RuntimeModelProjection(root).read_message_dicts("session")
    receipts = [row for row in messages if "服务重启回执" in str(row.get("content") or "")]
    assert len(receipts) == 1 and "验证修改生效" in receipts[0]["content"]
    assert RuntimeUiProjection(root).has_unanswered_user("session")


def test_manual_restart_enters_checkpointed_immediately_without_approval(lifecycle):
    service, mailbox, _ = lifecycle
    record = service.request_manual("用户重启")
    assert record["phase"] == "checkpointed"
    claimed = mailbox.tick()
    assert claimed is not None and claimed["restart_id"] == record["restart_id"]
    assert claimed["phase"] == "draining"


def test_failed_drain_retry_enters_checkpointed_immediately(lifecycle):
    service, mailbox, _ = lifecycle
    record = service.request_manual("manual")
    claimed = mailbox.tick()
    service.draining = True
    mailbox.fail(claimed, "stop failed")
    with pytest.raises(LifecycleConflict):
        request(service)
    retry = service.request_manual("用户重新重启")
    assert retry["phase"] == "checkpointed" and retry["restart_id"] != record["restart_id"]
    assert service.draining
    reclaimed = mailbox.tick()
    assert reclaimed is not None and reclaimed["restart_id"] == retry["restart_id"]


def test_launch_credentials_are_not_settings_or_extension_environment(tmp_path, monkeypatch):
    import agent_harness
    from security.extensions import minimal_extension_environment
    path = tmp_path / ".env"
    path.write_text("MYAGENT_LIFECYCLE_TOKEN=forged\nMYAGENT_LIFECYCLE_SUPERVISOR_ID=forged\n", encoding="utf-8")
    monkeypatch.setattr(agent_harness, "dotenv_file_path", lambda: path)
    monkeypatch.setenv("MYAGENT_LIFECYCLE_TOKEN", "supervisor-secret")
    monkeypatch.setenv("MYAGENT_LIFECYCLE_SUPERVISOR_ID", "supervisor")
    agent_harness.load_app_dotenv()
    assert __import__("os").environ["MYAGENT_LIFECYCLE_TOKEN"] == "supervisor-secret"
    assert "MYAGENT_LIFECYCLE_TOKEN" not in minimal_extension_environment(
        allow_names=["MYAGENT_LIFECYCLE_TOKEN"], explicit={"MYAGENT_LIFECYCLE_TOKEN": "secret"})


def test_full_access_shell_does_not_inherit_lifecycle_credentials(tmp_path, monkeypatch):
    import agent_tools
    from security.models import PermissionMode
    monkeypatch.setattr(agent_tools, "active_security_context", lambda: {"context": SimpleNamespace(mode=PermissionMode.FULL_ACCESS)})
    monkeypatch.setattr(agent_tools, "WORK_DIR", tmp_path)
    monkeypatch.setenv("MYAGENT_LIFECYCLE_TOKEN", "secret")
    monkeypatch.setenv("MYAGENT_LIFECYCLE_SUPERVISOR_ID", "controller")
    assert not any(name.startswith("MYAGENT_LIFECYCLE_") for name in agent_tools._subprocess_env_for_shell())


def test_hooks_cannot_allowlist_supervisor_credentials(tmp_path):
    from hooks.executor import build_hook_environment
    definition = SimpleNamespace(command=SimpleNamespace(env_allowlist=["MYAGENT_LIFECYCLE_TOKEN"], env={}),
                                 event="PreToolUse", execution_id="hook", source_id="source", source_root=tmp_path, plugin_id="")
    env = build_hook_environment(definition, tmp_path, source_environment={"MYAGENT_LIFECYCLE_TOKEN": "secret"})
    assert "MYAGENT_LIFECYCLE_TOKEN" not in env


def test_mcp_headers_cannot_expand_supervisor_credentials(monkeypatch):
    import agent_mcp
    monkeypatch.setenv("MYAGENT_LIFECYCLE_TOKEN", "secret")
    with pytest.raises(ValueError, match="protected supervisor"):
        agent_mcp._headers_from_config({"headers": {"Authorization": "${MYAGENT_LIFECYCLE_TOKEN}"}})


def test_impact_counts_owned_runs_and_only_visible_background_jobs(lifecycle, monkeypatch):
    import agent_subagent
    import execution_services.jobs
    import session_lifecycle
    service, _, _ = lifecycle
    monkeypatch.setattr(session_lifecycle, "active_run_rows", lambda: [{"session_id": "main", "run_id": "r"}])
    monkeypatch.setattr(agent_subagent.subagent_registry, "running_runs", lambda: {"child": "c", "main": "r"})
    active = SimpleNamespace(is_set=lambda: False)
    fake = SimpleNamespace(jobs={"background": SimpleNamespace(visible=True, done=active),
                                 "foreground": SimpleNamespace(visible=False, done=active)},
                           terminals=SimpleNamespace(sessions={"pty": SimpleNamespace(status="running")}))
    monkeypatch.setattr(execution_services.jobs, "_SERVICE", fake)
    assert RuntimeLifecycle.impact(service) == {"running_tasks": 2, "background_jobs": 1, "terminals": 1}


def test_requests_survive_store_recreation(lifecycle):
    service, _, _ = lifecycle
    record = request(service)
    assert LifecycleStore(service.store.path).read(record["restart_id"]) == record


@pytest.mark.parametrize("owner", ["live", "dead", "unknown"])
def test_supervisor_relaunch_only_settles_verified_dead_old_requests(lifecycle, monkeypatch, owner):
    service, _, _ = lifecycle
    record = request(service)
    monkeypatch.setattr("run_ownership._process_start_time", lambda _: (owner, None))
    replacement = RuntimeLifecycle(service.manager, store=service.store,
        environment=supervisor_environment("new-supervisor", "new-secret", "replacement"))
    operation = replacement.status(record["restart_id"])["operations"][0]
    assert operation["phase"] == ("failed" if owner == "dead" else "authorized")


@pytest.mark.parametrize("commit_fails", [False, True])
def test_run_terminal_commit_precedes_supervisor_handoff(lifecycle, monkeypatch, commit_fails):
    import agent_loop
    import agent_subagent_sync
    service, mailbox, _ = lifecycle
    record = request(service)
    monkeypatch.setattr("runtime_lifecycle._service", service)
    monkeypatch.setattr(agent_loop, "_workflow_callbacks", lambda: SimpleNamespace(call=lambda *a, **k: None))
    for name in ("_clear_steer_run_control", "_release_pending_queued_turn", "_mark_run_terminal_unread"):
        monkeypatch.setattr(agent_loop, name, lambda *a, **k: None)
    monkeypatch.setattr(agent_loop.execution_metrics, "finish_run", lambda *a, **k: None)
    async def ignore(*a, **k): pass
    monkeypatch.setattr(agent_loop, "close_session_stream", ignore)
    monkeypatch.setattr(agent_subagent_sync, "finish_manual_subagent_run", ignore)
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def commit(*a):
            entered.set()
            await release.wait()
            if commit_fails:
                raise OSError("disk write failed")
        task = asyncio.create_task(agent_loop._finalize_agent_run_lifecycle(
            state={"_lifecycle_restart_id": record["restart_id"], "_lifecycle_tool_checkpointed": True},
            session_id="session", run_id="run", mode="chat", continuation=False, completed=False,
            terminal_event={"type": "run_interrupted", "reason": "process_restart"},
            runtime_lifecycle=SimpleNamespace(commit=commit), power_guard=SimpleNamespace(close=ignore),
            steer_control=None, emit=ignore, queue=asyncio.Queue(), consumer_attached=False))
        await entered.wait()
        assert mailbox.tick() is None
        release.set()
        if commit_fails:
            with pytest.raises(OSError):
                await task
            assert mailbox.tick() is None
            assert service.store.read(record["restart_id"])["phase"] == "failed"
        else:
            await task
            assert mailbox.tick()["phase"] == "draining"
    asyncio.run(scenario())


def test_tool_requires_once_grant_and_only_sets_checkpoint_intent(lifecycle, monkeypatch):
    from security.models import DecisionOutcome
    service, mailbox, _ = lifecycle
    monkeypatch.setattr("runtime_lifecycle._service", service)
    async def scenario():
        async def ignore(*_): return []
        unapproved = SimpleNamespace(session_id="session", run_id="run", tool_call_id="tool",
                                     state={}, services={}, publish=ignore)
        denied = await invoke_restart(unapproved, {"reason": "加载修改"})
        assert denied.code == "restart_approval_required"
        assert service.store.recent(service.supervisor_id) == []

        approved = SimpleNamespace(
            session_id="session",
            run_id="run",
            tool_call_id="tool",
            state={},
            services={
                "security_request": SimpleNamespace(action="runtime.restart"),
                "security_decision": SimpleNamespace(outcome=DecisionOutcome.ALLOW, rule_id="grant.once"),
            },
            publish=ignore,
        )
        outcome = await invoke_restart(approved, {"reason": "加载修改", "resume_hint": "验证修改"})
        payload = json.loads(outcome.content)
        assert payload["status"] == "restart_authorized"
        assert payload["resume_hint"] == "验证修改"
        records = service.store.recent(service.supervisor_id)
        assert len(records) == 1 and records[0]["phase"] == "authorized"
        assert approved.state["_lifecycle_restart_id"] == records[0]["restart_id"]
        assert mailbox.tick() is None  # Only persisted finalization may release it.
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["ask_for_approval", "approve_for_me", "full_access"])
def test_request_restart_requires_forced_once_approval_in_all_modes(lifecycle, monkeypatch, mode, tmp_path):
    from security import runtime as security
    from security.models import DecisionOutcome
    from security.store import SecurityStore

    service, _, _ = lifecycle
    store = SecurityStore(tmp_path / "security.sqlite3")
    store.set_global_permission_mode(mode)
    monkeypatch.setattr(security, "_STORE", store)
    monkeypatch.setattr("runtime_lifecycle._service", service)
    monkeypatch.setenv("SECURITY_ENABLED", "1")
    args = {"reason": "后端代码已修改", "change_summary": "完成回归", "resume_hint": "检查新行为"}

    def check(arguments=args):
        return security.authorize_tool(session_id="session", tool_name="request_restart", arguments=arguments, workspace=tmp_path)

    req, decision, _ = check()
    assert req.action == "runtime.restart"
    assert decision.outcome == DecisionOutcome.ASK
    assert decision.rule_id == "runtime.restart"
    assert security.always_ask_for(decision)

    # Reusable grants and user allow rules cannot bypass forced restart approval.
    security.add_approval_grant("session", decision.request_digest, "allow_session")
    store.add_permission_rule(behavior="allow", action="runtime.restart", pattern="runtime.restart", source="user", session_id="session")
    assert check()[1].outcome == DecisionOutcome.ASK

    # Volatile impact changes must not invalidate the approval digest.
    monkeypatch.setattr(service, "impact", lambda: {"running_tasks": 5, "background_jobs": 2, "terminals": 1})
    assert check()[1].request_digest == decision.request_digest
    # Changing the restart arguments produces a distinct digest.
    assert check({**args, "reason": "其他原因"})[1].request_digest != decision.request_digest

    # Exact one-time grant authorizes once and is consumed immediately.
    security.add_approval_grant("session", decision.request_digest, "allow_once")
    allowed = check()[1]
    assert allowed.outcome == DecisionOutcome.ALLOW and allowed.rule_id == "grant.once"
    assert check()[1].outcome == DecisionOutcome.ASK

    # Invalid arguments or unavailable supervisor are denied before prompting.
    assert check({"reason": "   "})[1].outcome == DecisionOutcome.DENY
    monkeypatch.setattr(service, "available", lambda: False)
    unavailable = check()[1]
    assert unavailable.outcome == DecisionOutcome.DENY and unavailable.rule_id == "runtime.restart_unavailable"


def test_restart_approval_card_spec_and_only_accepts_once(lifecycle, monkeypatch, tmp_path):
    import agent_loop
    from human_interaction.service import HumanInteractionService, HumanInteractionValidationError
    from security.models import PERMISSION_PRESETS, PermissionMode
    from security.policy import PolicyEngine
    from security.runtime import classify_tool

    service, _, _ = lifecycle
    monkeypatch.setattr("runtime_lifecycle._service", service)
    monkeypatch.setattr(service, "impact", lambda: {"running_tasks": 3, "background_jobs": 1, "terminals": 2})
    args = {"reason": "加载后端代码改动", "change_summary": "已通过单测", "resume_hint": "验证接口生效"}
    req = classify_tool("request_restart", args, tmp_path)
    decision = PolicyEngine(tmp_path).decide(req, PERMISSION_PRESETS[PermissionMode.FULL_ACCESS])
    spec = agent_loop._security_approval_spec("request_restart", args, decision, req, tmp_path)

    assert spec["title"] == "重启后端服务"
    assert "加载后端代码改动" in spec["message"]
    assert "已通过单测" in spec["message"]
    assert "验证接口生效" in spec["message"]
    assert "3 个运行任务" in spec["message"] and "1 个后台命令" in spec["message"] and "2 个终端" in spec["message"]
    assert spec["force_approval"] is True and spec["approval_level"] == "warning"
    assert spec["allow_session_available"] is False and spec["allow_always_available"] is False

    sid = "11111111-1111-1111-1111-111111111111"
    # A root alone still uses the global session resolver. Keep the fixed
    # restart-card ID local to this test, including across repeated runs.
    root = tmp_path / "interactions"
    interactions = HumanInteractionService(root, path_resolver=lambda key: root / key)
    interactions.create_approval(sid, approval_id="restart-card", metadata={
        **spec, "tool": "request_restart", "security_request_digest": decision.request_digest})
    with pytest.raises(HumanInteractionValidationError):
        interactions.resolve_approval(sid, "restart-card", "allow_session")
    with pytest.raises(HumanInteractionValidationError):
        interactions.resolve_approval(sid, "restart-card", "allow_always")
    assert interactions.resolve_approval(sid, "restart-card", "allow_once")["decision"] == "allow_once"


def test_manual_restart_api_requires_ui_token_and_removes_decision_endpoint(lifecycle, monkeypatch):
    from fastapi import FastAPI
    import runtime_lifecycle
    service, mailbox, _ = lifecycle
    monkeypatch.setattr(runtime_lifecycle, "_service", service)
    app = FastAPI()
    runtime_lifecycle.register_routes(app, service.manager)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            status = (await client.get("/api/lifecycle/status")).json()
            headers = {"X-MyAgent-Lifecycle-UI": status["ui_token"], "Origin": "http://test"}
            payload = {"reason": "用户从菜单请求重启服务"}
            assert (await client.post("/api/lifecycle/restarts", json=payload)).status_code == 409
            assert (await client.post("/api/lifecycle/restarts", json=payload, headers={**headers, "Origin": "https://evil.test"})).status_code == 409
            assert mailbox.tick() is None
            response = await client.post("/api/lifecycle/restarts", json=payload, headers=headers)
            assert response.status_code == 202
            operation = response.json()["operation"]
            assert operation["phase"] == "checkpointed"
            assert (await client.post(f'/api/lifecycle/restarts/{operation["restart_id"]}/decision', json={"decision": "allow_once"}, headers=headers)).status_code == 404
            claimed = mailbox.tick()
            assert claimed is not None and claimed["restart_id"] == operation["restart_id"]
            ready = (await client.get("/api/ready")).json()
            assert ready == {"ok": True, "protocol": "myagent-lifecycle-v1", "instance_id": service.instance_id}
    asyncio.run(scenario())


def test_prepare_ack_commits_state_before_requesting_server_exit(lifecycle, monkeypatch):
    from fastapi import FastAPI
    import runtime_lifecycle
    service, mailbox, _ = lifecycle
    monkeypatch.setattr(runtime_lifecycle, "_service", service)
    order = []
    async def save(_):
        order.append("saved")
        return []
    monkeypatch.setattr(runtime_lifecycle, "prepare_runtime", save)
    monkeypatch.setattr(runtime_lifecycle, "_exit_callback", lambda: order.append("exit"))
    service.request_manual("manual")
    claimed = mailbox.tick()
    app = FastAPI()
    runtime_lifecycle.register_routes(app, service.manager)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = {"restart_id": claimed["restart_id"]}
            assert (await client.post("/api/lifecycle/prepare", json=body)).status_code == 403
            result = await client.post("/api/lifecycle/prepare", json=body, headers={"X-MyAgent-Supervisor": mailbox.token})
            assert result.status_code == 200 and result.json()["exiting"] is True
    asyncio.run(scenario())
    assert order == ["saved", "exit"]


@pytest.mark.parametrize("payload", [{"ok": True, "instance_id": "x"},
    {"ok": True, "protocol": "myagent-lifecycle-v1", "instance_id": "wrong"}, {"ok": False}])
def test_ready_needs_protocol_and_expected_identity(monkeypatch, payload):
    monkeypatch.setattr("lifecycle_supervisor.request_json", lambda *a, **k: payload)
    assert not backend_ready("http://test", "x")


def test_failed_prepare_after_teardown_exits_instead_of_serving(lifecycle, monkeypatch):
    """A dismantled backend must not stay alive and fail every later restart."""
    from fastapi import FastAPI
    import runtime_lifecycle
    service, mailbox, _ = lifecycle
    monkeypatch.setattr(runtime_lifecycle, "_service", service)
    exits = []
    async def broken(_):
        runtime_lifecycle._prepare_state["teardown_started"] = True
        raise RuntimeError("execution service is shutting down")
    monkeypatch.setattr(runtime_lifecycle, "prepare_runtime", broken)
    monkeypatch.setattr(runtime_lifecycle, "_exit_callback", lambda: exits.append(True))
    record = service.request_manual("manual")
    claimed = mailbox.tick()
    app = FastAPI()
    runtime_lifecycle.register_routes(app, service.manager)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            result = await client.post("/api/lifecycle/prepare", json={"restart_id": claimed["restart_id"]},
                                       headers={"X-MyAgent-Supervisor": mailbox.token})
            assert result.status_code == 500
            await asyncio.sleep(.8)
    asyncio.run(scenario())
    assert exits == [True]
    assert service.store.read(record["restart_id"])["phase"] == "failed"


def test_failed_prepare_before_teardown_keeps_serving(lifecycle, monkeypatch):
    from fastapi import FastAPI
    import runtime_lifecycle
    service, mailbox, _ = lifecycle
    monkeypatch.setattr(runtime_lifecycle, "_service", service)
    async def broken(_):
        raise RuntimeError("nothing was torn down")
    monkeypatch.setattr(runtime_lifecycle, "prepare_runtime", broken)
    monkeypatch.setattr(runtime_lifecycle, "_exit_callback", lambda: pytest.fail("must not exit"))
    service.request_manual("manual")
    claimed = mailbox.tick()
    app = FastAPI()
    runtime_lifecycle.register_routes(app, service.manager)
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            result = await client.post("/api/lifecycle/prepare", json={"restart_id": claimed["restart_id"]},
                                       headers={"X-MyAgent-Supervisor": mailbox.token})
            assert result.status_code == 500
    asyncio.run(scenario())
    assert service.draining is False
