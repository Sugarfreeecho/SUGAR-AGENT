import ast
import asyncio
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _make_full_plugin(discovery: Path) -> Path:
    root = discovery / "bundle"
    _write_json(
        root / ".myagent-plugin" / "plugin.json",
        {
            "schema_version": 1,
            "id": "demo.bundle",
            "name": "Demo Bundle",
            "version": "1.0.0",
            "skills": ["./skills"],
            "hooks": "./hooks/hooks.json",
            "mcp_servers": {
                "servers": {"echo": {"command": "demo-mcp", "args": []}}
            },
            "agents": ["./agents"],
            "prompts": ["./prompts"],
        },
    )
    skill = root / "skills" / "review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: review\ndescription: Review safely\n---\n\nReview instructions.",
        encoding="utf-8",
    )
    _write_json(root / "hooks" / "hooks.json", {"version": 1, "hooks": {}})
    (root / "agents").mkdir()
    (root / "agents" / "reviewer.md").write_text("Review as an agent.", encoding="utf-8")
    (root / "prompts").mkdir()
    (root / "prompts" / "finish.md").write_text("Finish the task.", encoding="utf-8")
    return root


def test_plugin_components_merge_into_host_registries(tmp_path, monkeypatch):
    import agent_extensions
    import agent_mcp
    import agent_tools
    from plugins import PluginManager

    discovery = tmp_path / "plugins"
    _make_full_plugin(discovery)
    manager = PluginManager([discovery], tmp_path / "plugin-state.json")
    monkeypatch.setenv("PLUGINS_ENABLED", "1")
    monkeypatch.setenv("HOOKS_ENABLED", "1")
    monkeypatch.setenv("MCP_ENABLED", "1")
    monkeypatch.setattr(agent_extensions, "plugin_manager", lambda: manager)
    monkeypatch.setattr(agent_extensions, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(agent_tools, "SKILLS_DIR", tmp_path / "project-skills")
    monkeypatch.setattr(agent_mcp, "_config_path", lambda: tmp_path / "missing-mcp.json")
    agent_extensions.invalidate_extension_caches()
    agent_tools.invalidate_skills_cache()

    loaded = agent_extensions.load_plugins(force=True)
    assert set(loaded.skill_directories) == {"demo.bundle:review"}
    assert set(loaded.mcp_servers) == {"demo.bundle/echo"}
    assert len(loaded.hook_sources) == 1

    discovered = {item["name"]: item for item in agent_tools.discover_skills()}
    assert discovered["review"]["source"] == "plugin"
    assert discovered["reviewer"]["source"] == "plugin_agent"
    assert discovered["finish"]["source"] == "plugin_prompt"
    assert "Review as an agent" in agent_tools.activate_skill("reviewer")
    assert "Review as an agent" in agent_tools.activate_skill("demo.bundle:reviewer")

    servers, error = agent_mcp._load_servers_dict_from_config()
    assert error is None
    assert servers["demo.bundle/echo"]["command"] == "demo-mcp"
    assert agent_extensions.hook_snapshot()["loaded_sources"] == [
        "plugin:demo.bundle:hooks"
    ]


def test_global_plugin_switch_removes_every_component(tmp_path, monkeypatch):
    import agent_extensions
    from plugins import PluginManager

    discovery = tmp_path / "plugins"
    _make_full_plugin(discovery)
    manager = PluginManager([discovery], tmp_path / "plugin-state.json")
    monkeypatch.setattr(agent_extensions, "plugin_manager", lambda: manager)
    agent_extensions.invalidate_extension_caches()

    monkeypatch.setenv("PLUGINS_ENABLED", "1")
    assert agent_extensions.load_plugins().plugins
    # A switch change must invalidate the effective cache key immediately,
    # without waiting for the hot-path TTL.
    monkeypatch.setenv("PLUGINS_ENABLED", "0")

    loaded = agent_extensions.load_plugins()
    assert loaded.globally_enabled is False
    assert loaded.plugins == ()
    assert loaded.skill_directories == {}
    assert loaded.hook_sources == ()
    assert loaded.mcp_servers == {}
    assert agent_extensions.plugin_instruction_resources() == {}


def test_global_hook_switch_prevents_project_and_plugin_execution(tmp_path, monkeypatch):
    import agent_extensions

    sentinel = tmp_path / "must-not-exist.txt"
    _write_json(
        tmp_path / "hooks.json",
        {
            "version": 1,
            "hooks": {
                "PreToolUse": [
                    {
                        "id": "disabled-hook",
                        "matcher": "run_shell",
                        "command": f'echo executed > "{sentinel}"',
                        "failure_policy": "block",
                    }
                ]
            },
        },
    )
    monkeypatch.setattr(agent_extensions, "_project_root", lambda: tmp_path)
    monkeypatch.setenv("HOOKS_ENABLED", "0")
    monkeypatch.setenv("HOOKS_PATH", str(tmp_path / "hooks.json"))
    monkeypatch.setenv("PLUGINS_ENABLED", "0")
    agent_extensions.invalidate_extension_caches()

    result = asyncio.run(
        agent_extensions.dispatch_hook(
            "PreToolUse",
            {"tool_name": "run_shell", "tool_input": {"command": "echo unsafe"}},
        )
    )

    assert result.enabled is False
    assert result.skipped is True
    assert not sentinel.exists()


def test_extensions_management_page_and_routes_are_wired():
    extensions = (ROOT / "app/templates/static/settings/sections_ext.js").read_text(encoding="utf-8")
    webui = (ROOT / "app/webui.py").read_text(encoding="utf-8")
    frontend = (ROOT / "frontend/src/app/modules/settings.js").read_text(encoding="utf-8")
    permissions = (ROOT / "frontend/src/app/modules/permissions.js").read_text(encoding="utf-8")
    shell = (ROOT / "app/templates/settings_center.html").read_text(encoding="utf-8")
    core = (ROOT / "app/templates/static/settings/core.js").read_text(encoding="utf-8")
    ops = (ROOT / "app/templates/static/settings/sections_ops.js").read_text(encoding="utf-8")

    assert "HOOKS_ENABLED" in extensions and "PLUGINS_ENABLED" in webui
    for route in (
        '@fastapi_app.get("/api/extensions")',
        '@fastapi_app.post("/api/extensions/session-ui")',
        '@fastapi_app.post("/api/extensions/reload")',
        '@fastapi_app.post("/api/plugins/{plugin_id}/enabled")',
        '@fastapi_app.get("/api/plugins/{plugin_id}/settings")',
        '@fastapi_app.patch("/api/plugins/{plugin_id}/settings")',
        '@fastapi_app.post("/api/security/mcp/{extension_id}/registration")',
    ):
        assert route in webui
    assert "settings-extensions" not in frontend
    assert 'id="st-nav-list"' in shell
    assert "registerSection(def)" in core
    for section in ("plugins", "hooks", "mcp"):
        assert "id: '" + section + "'" in extensions
    assert "id: 'env'" in ops
    assert "api('/api/extensions')" in extensions
    assert "c.href ? '<a" in extensions
    assert "'/api/plugins/' + encodeURIComponent(id) + '/enabled'" in extensions
    assert "api('/api/mcp_config')" in extensions
    assert "'/api/mcp/servers/' + encodeURIComponent(el.dataset.id) + '/register'" in extensions
    assert "'/api/security/extensions/'" in ops
    assert "promptPendingMcpRegistrations" in permissions
    assert "每次工具调用仍按当前权限模式审批" in permissions
    assert "t('已注册 Hook', 'Registered hooks')" in extensions
    assert "t('已停用', 'Disabled')" in extensions
    assert 'id="st-lang"' in shell
    assert "t('加载中…', 'Loading…')" in core


def test_bundled_plugin_catalog_visibility_matches_product_surfaces():
    system_plugin_ids = {
        "agent-team",
        "agent-goal",
        "session-todo",
    }
    visible_plugin_ids = {
        "desktop-notifications",
        "feishu-transport",
        "web-search-providers",
    }
    retired_plugin_ids = {
        # 执行看板已并入设置中心「用量统计」，不再作为独立插件出现。
        "execution-dashboard",
    }

    for plugin_id in retired_plugin_ids:
        assert not (ROOT / "plugins" / plugin_id).exists()

    for plugin_id in visible_plugin_ids:
        assert (ROOT / "plugins" / plugin_id / ".myagent-plugin" / "plugin.json").is_file()

    for plugin_id in system_plugin_ids:
        manifest = json.loads(
            (ROOT / "plugins" / plugin_id / ".myagent-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        assert manifest["system_builtin"] is True

    for plugin_id in visible_plugin_ids:
        manifest = json.loads(
            (ROOT / "plugins" / plugin_id / ".myagent-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        assert "system_builtin" not in manifest

    assert "system_builtin" not in json.loads(
        (ROOT / "plugins" / "game-arena" / ".myagent-plugin" / "plugin.json").read_text(
            encoding="utf-8"
        )
    )


def test_session_ui_endpoint_filters_unknown_sessions(monkeypatch):
    import agent_extensions
    import webui

    class Request:
        async def json(self):
            return {"session_ids": ["known", "missing", "known", ""]}

    class Manager:
        @staticmethod
        def list_sessions(include_archived=False):
            assert include_archived is True
            return [{"id": "known"}]

    captured = {}

    def project(session_ids, *, snapshot_reader):
        captured["session_ids"] = list(session_ids)
        captured["snapshot_reader"] = snapshot_reader
        return {"ok": True, "sessions": {"known": {"badges": [], "panels": []}}}

    monkeypatch.setattr(webui, "session_manager", Manager())
    monkeypatch.setattr(agent_extensions, "plugin_session_ui_snapshot", project)

    response = asyncio.run(webui.get_plugin_session_ui(Request()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 200
    assert payload["ok"] is True
    assert captured == {
        "session_ids": ["known"],
        "snapshot_reader": webui._runtime_v2_extensions_snapshot,
    }


def test_session_action_endpoint_uses_manifest_fixed_value(monkeypatch, tmp_path):
    import agent_extensions
    import runtime_v2
    import webui

    class Request:
        method = "POST"
        headers = {}
        url = type("Url", (), {"scheme": "https", "netloc": "testserver"})()

        async def json(self):
            return {
                "session_id": "known",
                "plugin_id": "session-todo",
                "action_id": "clear-plan",
                "value": {"has_plan": True, "items": ["untrusted"]},
            }

    class Repository:
        sessions_dir = tmp_path
        _path_resolver = None

    class Manager:
        repository = Repository()

        @staticmethod
        def list_sessions(include_archived=False):
            assert include_archived is True
            return [{"id": "known"}]

    captured = {}

    class Store:
        def __init__(self, *args, **kwargs):
            pass

        def set_latest(self, session_id, plugin_id, namespace, value):
            captured.update(
                session_id=session_id,
                plugin_id=plugin_id,
                namespace=namespace,
                value=value,
            )
            return {"revision": 2}

    monkeypatch.setattr(webui, "session_manager", Manager())
    monkeypatch.setattr(runtime_v2, "SessionExtensionStateStore", Store)
    monkeypatch.setattr(
        agent_extensions,
        "plugin_session_action",
        lambda plugin_id, action_id: {
            "plugin_id": plugin_id,
            "namespace": "plan",
            "action_id": action_id,
            "operation": "set_state",
            "state_value": {"has_plan": False, "items": []},
        },
    )
    monkeypatch.setattr(
        agent_extensions,
        "plugin_session_ui_snapshot",
        lambda session_ids, *, snapshot_reader: {
            "ok": True,
            "sessions": {"known": {"badges": [], "panels": []}},
        },
    )

    response = asyncio.run(webui.invoke_plugin_session_action(Request()))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 200
    assert payload["revision"] == 2
    assert captured["value"] == {"has_plan": False, "items": []}


def test_plugin_settings_routes_delegate_only_valid_value_objects(monkeypatch):
    import agent_extensions
    import webui

    class Request:
        def __init__(self, payload, headers=None):
            self.payload = payload
            self.method = "PATCH"
            self.headers = dict(headers or {})
            self.url = type("Url", (), {"scheme": "https", "netloc": "testserver"})()

        async def json(self):
            return self.payload

    captured = {}
    monkeypatch.setattr(
        agent_extensions,
        "plugin_settings_snapshot",
        lambda plugin_id: {"ok": True, "settings": {"plugin_id": plugin_id}},
    )

    def update(plugin_id, values):
        captured.update({"plugin_id": plugin_id, "values": dict(values)})
        return {"ok": True, "settings": {"plugin_id": plugin_id}}

    monkeypatch.setattr(agent_extensions, "update_plugin_settings", update)

    get_response = asyncio.run(webui.get_plugin_settings_api("demo.plugin"))
    patch_response = asyncio.run(
        webui.update_plugin_settings_api("demo.plugin", Request({"values": {"enabled": True}}))
    )
    invalid_response = asyncio.run(
        webui.update_plugin_settings_api("demo.plugin", Request({"values": []}))
    )
    cross_origin = asyncio.run(
        webui.update_plugin_settings_api(
            "demo.plugin",
            Request(
                {"values": {"enabled": False}},
                {"origin": "https://evil.example", "host": "testserver"},
            ),
        )
    )

    assert json.loads(get_response.body)["settings"]["plugin_id"] == "demo.plugin"
    assert patch_response.status_code == 200
    assert captured == {"plugin_id": "demo.plugin", "values": {"enabled": True}}
    assert invalid_response.status_code == 400
    assert cross_origin.status_code == 403


def test_advanced_env_api_synthesizes_core_switches_when_missing(tmp_path, monkeypatch):
    import webui

    env_path = tmp_path / ".env"
    env_path.write_text(
        "EXECUTOR_LLM=test-model\nOPENAI_API_KEY=legacy-key\nWORK_DIR=./workspace\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "dotenv_file_path", lambda: env_path)

    response = asyncio.run(webui.get_env_snapshot())
    payload = json.loads(response.body)
    variables = {
        row["key"]: row
        for group in payload["groups"]
        for row in group["vars"]
    }

    assert "GOAL_ENABLED" not in variables
    assert variables["SECURITY_ENABLED"]["value"] == "1"
    assert variables["EGRESS_HELPER_ENABLED"]["value"] == "1"
    assert variables["SANDBOX_FAIL_CLOSED"]["value"] == "0"
    assert variables["SANDBOX_FAIL_CLOSED_REMOTE"]["value"] == "1"
    assert variables["HOOKS_ENABLED"]["value"] == "1"
    assert variables["PLUGINS_ENABLED"]["value"] == "1"
    assert "EXECUTOR_LLM" not in variables
    assert "OPENAI_API_KEY" not in variables


def test_first_token_hedge_settings_are_not_masked_as_secrets():
    import webui

    entries = {
        row["key"]: row
        for row in webui._parse_env_entries(
            "OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC=30\n"
            "OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES=2\n"
            "OPENAI_API_KEY=secret\n"
        )
    }

    assert entries["OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC"]["sensitive"] is False
    assert entries["OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES"]["sensitive"] is False
    assert entries["OPENAI_API_KEY"]["sensitive"] is True


def test_setup_gate_depends_only_on_usable_model_profile(monkeypatch):
    import webui

    monkeypatch.setattr(webui.model_profiles, "sorted_profiles", lambda _root: [])
    assert webui._is_configured() is False

    monkeypatch.setattr(
        webui.model_profiles,
        "sorted_profiles",
        lambda _root: [{
            "id": "profile-a",
            "model": "model-a",
            "llm_type": "openai",
            "base_url": "https://api.example.com/v1",
            "api_key": "key",
            "context_window": 128000,
            "max_output_tokens": 8192,
        }],
    )
    assert webui._is_configured() is True


def test_setup_saves_model_to_profile_not_dotenv(tmp_path, monkeypatch):
    import webui

    class Request:
        async def json(self):
            return {
                "llm_provider": "openai-compatible",
                "llm_base_url": "https://api.example.com/v1",
                "api_key": "profile-key",
                "model_name": "model-a",
                "context_window": "128000",
                "max_output_tokens": "8192",
                "work_dir": "./workspace",
                "search_provider": "duckduckgo",
            }

    env_path = tmp_path / ".env"
    monkeypatch.setattr(webui, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(webui, "dotenv_file_path", lambda: env_path)
    monkeypatch.setattr(webui, "refresh_executor_client_from_env", lambda: None)
    monkeypatch.setattr(webui, "_invalidate_executor_config_cache", lambda *_args: None)

    result = asyncio.run(webui.save_config(Request()))

    assert result["ok"] is True
    env_text = env_path.read_text(encoding="utf-8")
    assert "WORK_DIR=./workspace" in env_text
    assert "EXECUTOR_LLM" not in env_text
    assert "OPENAI_API_KEY" not in env_text
    profiles = webui.model_profiles.sorted_profiles(tmp_path)
    assert len(profiles) == 1
    assert profiles[0]["model"] == "model-a"
    assert profiles[0]["api_key"] == "profile-key"
    assert profiles[0]["llm_type"] == "openai-compatible"


def test_setup_rejects_retired_or_unknown_protocol_before_writing(tmp_path, monkeypatch):
    import webui

    env_path = tmp_path / ".env"
    monkeypatch.setattr(webui, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(webui, "dotenv_file_path", lambda: env_path)
    for protocol in ("auto", "openai-respones"):
        class Request:
            async def json(self):
                return {
                    "llm_provider": protocol, "llm_base_url": "https://gateway.example/v1",
                    "api_key": "test-key", "model_name": "test-model", "work_dir": "./workspace",
                }

        result = asyncio.run(webui.save_config(Request()))
        assert result["ok"] is False
        assert "unsupported LLM provider" in result["error"]
    assert not env_path.exists()
    assert webui.model_profiles.load_store(tmp_path) == {"profiles": []}


def test_setup_without_runtime_fields_preserves_existing_env(tmp_path, monkeypatch):
    import webui

    class Request:
        async def json(self):
            return {
                "llm_provider": "openai",
                "llm_base_url": "https://api.example.com/v1",
                "api_key": "profile-key",
                "model_name": "model-a",
                "context_window": "128000",
                "max_output_tokens": "8192",
            }

    env_path = tmp_path / ".env"
    env_path.write_text(
        "WORK_DIR=D:/existing-workspace\n"
        "WEB_SEARCH_PROVIDER=tavily\n"
        "TAVILY_API_KEY=existing-key\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webui, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(webui, "dotenv_file_path", lambda: env_path)
    monkeypatch.setattr(webui, "refresh_executor_client_from_env", lambda: None)
    monkeypatch.setattr(webui, "_invalidate_executor_config_cache", lambda *_args: None)

    result = asyncio.run(webui.save_config(Request()))

    assert result["ok"] is True
    assert result["restart_required"] is False
    env_text = env_path.read_text(encoding="utf-8")
    assert "WORK_DIR=D:/existing-workspace" in env_text
    assert "WEB_SEARCH_PROVIDER=tavily" in env_text
    assert "TAVILY_API_KEY=existing-key" in env_text


def test_agent_loop_wires_hooks_before_safety_approval_and_across_lifecycles():
    source = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    lifecycle_sources = [source] + [
        path.read_text(encoding="utf-8")
        for path in (
            ROOT / "app/builtin_host_tools.py",
            ROOT / "plugins/agent-goal/host.py",
            ROOT / "plugins/agent-goal/runtime.py",
        )
    ]
    wrapper = source.split(
        "async def _execute_one_impl(tool_call, state, emit, background_marker):", 1
    )[1].split(
        "# ---------- 2.6 调用 LLM", 1
    )[0]
    core = source.split("async def _execute_one_core(tool_call, state, emit):", 1)[1].split(
        "async def execute_one(", 1
    )[0]

    assert wrapper.index('"PreToolUse"') < wrapper.index("_execute_one_core(call")
    assert 'call["args"] = tool_args' in wrapper
    assert 'call["_hook_approval_spec"]' in wrapper
    assert 'hook_approval_spec = tool_call.get("_hook_approval_spec")' in core
    approval = " ".join(core.split())
    deny_at = approval.index("if sec_decision.outcome == DecisionOutcome.DENY:")
    spec_at = approval.index("hook_approval_spec or _security_approval_spec(")
    assert deny_at < approval.index("return _blocked_tool_result(", deny_at) < spec_at
    assert "and not hook_approval_spec" in approval[spec_at:]
    assert wrapper.index("tool_name not in executable_tool_names") < wrapper.index(
        '"PreToolUse"'
    )
    assert 'user_intent=str(state.get("_submitted_user_input") or "")' in core
    # Some hooks are declared by tools, others are dispatched directly.
    lifecycle_events = {
        node.value
        for module in lifecycle_sources
        for node in ast.walk(ast.parse(module))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for event in (
        "PostToolUse",
        "PostToolUseFailure",
        "SubagentStart",
        "SubagentStop",
        "PreCompact",
        "PostCompact",
        "GoalCreated",
        "GoalBeforeContinue",
        "GoalCompleted",
        "GoalBlocked",
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "Stop",
        "RunFailed",
    ):
        assert event in lifecycle_events


def test_auto_review_override_window_keeps_always_allow_choice():
    """The manual override card must expose the same "always allow this kind"
    button as a normal approval whenever a durable rule can be generated.
    The reviewer rejection gates *this* request; it does not remove the
    user's choice to persist a rule for that kind of operation."""
    source = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    override = source.split('"auto_review_override": True', 1)[0].split(
        "override_spec = dict(spec)", 1
    )[1]
    assert '"allow_always_available": bool(' in override
    assert '"rule_action": str(' in override
    assert '"rule_pattern": str(' in override
    assert '"force_approval": bool(' in override
    assert '"approval_level": str(' in override
    assert '"allow_always_available": False' not in override


def test_auto_review_unavailable_falls_back_to_honest_human_approval():
    """When the automatic reviewer itself fails, the request must fall back to
    a normal human approval card with honest copy instead of being presented
    as an auto-review denial with an override window."""
    source = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    assert "审查不可用，请人工确认" in source
    assert "review.available" in source
    assert '"unavailable"' in source


def test_external_workspace_ops_grant_is_wired_into_approval_flow():
    """The one-time outside-workspace handling permission flows from the
    approval card through the resolve endpoint to the store setting."""
    webui = (ROOT / "app/webui.py").read_text(encoding="utf-8")
    service = (ROOT / "app/human_interaction/service.py").read_text(encoding="utf-8")
    core = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    runtime = (ROOT / "app/security/runtime.py").read_text(encoding="utf-8")
    assert "allow_external_workspace" in webui
    assert "allow_external_workspace" in service
    assert "external_workspace_grantable" in core
    assert "EXTERNAL_OPS_GRANTABLE_RULES" in runtime


def test_live_approval_events_include_reusable_rule_availability():
    source = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    normal_emit = source.split("async def _emit_appr():", 1)[1].split(
        "approved = await _await_steerable", 1
    )[0]
    override_emit = source.split("async def _emit_auto_review_override():", 1)[1].split(
        "approved = await _await_steerable", 1
    )[0]

    assert '"allow_always_available": bool(' in normal_emit
    assert '"allow_always_available": bool(' in override_emit
    assert '"rule_pattern": str(' in normal_emit
    assert '"rule_pattern": str(' in override_emit
