"""``reload_plugin`` host tool: schema, registration and targeted reload."""
import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

TARGET = "demo.target"


def _plugin(plugin_id=TARGET, signature="v1", **extra):
    fields = dict(skills=(), hooks=(), mcp_servers={}, agents=(), prompts=())
    fields.update(extra)
    return SimpleNamespace(plugin_id=plugin_id, content_signature=signature, **fields)


def _install(monkeypatch, plugins, *, discovered=None, enabled=True, rows=None,
             context=(None, {}), changed=None, errors=()):
    """Stub the agent_extensions seams the reload path depends on."""

    import agent_extensions as ext
    import plugin_hot_reload

    events = []
    changed_ids = tuple(p.plugin_id for p in plugins) if changed is None else tuple(changed)
    discovered_ids = tuple(discovered if discovered is not None else (plugins or [_plugin()]))

    class _Manager:
        def discover(self):
            return tuple(discovered_ids)

        def reload_changed(self):
            events.append(("reload_changed", ()))
            return SimpleNamespace(
                changes=SimpleNamespace(
                    added=(), changed=changed_ids, removed=(),
                    to_dict=lambda: {"added": [], "changed": list(changed_ids),
                                     "removed": [], "has_changes": bool(changed_ids)},
                ),
                loaded=SimpleNamespace(plugins=tuple(plugins), errors=tuple(errors)),
            )

        def is_enabled(self, plugin_id):
            return enabled

        def loaded_signature(self, plugin_id):
            return "v1"

    def invalidate(*, plugin_id=None, for_reload=False):
        events.append(("invalidate", plugin_id, for_reload))

    async def background(*, loaded=None):
        events.append(("background", tuple(p.plugin_id for p in loaded.plugins)))
        return list(rows or [])

    monkeypatch.setattr(ext, "plugin_manager", _Manager)
    monkeypatch.setattr(ext, "invalidate_extension_caches", invalidate)
    monkeypatch.setattr(ext, "start_plugin_background_services", background)
    monkeypatch.setattr(plugin_hot_reload, "_web_context", lambda: context)
    return events


def test_tool_is_registered_and_declared():
    import agent_loop
    import agent_subagent
    import agent_tools
    import builtin_host_tools  # noqa: F401 - registers built-in host tools
    import tool_search
    from host_tool_registry import host_tool_invokers

    assert host_tool_invokers.has("reload_plugin")
    assert host_tool_invokers.owner("reload_plugin") == "core.services"
    assert host_tool_invokers.is_enabled("reload_plugin")
    names = [row["function"]["name"] for row in agent_tools.OPENAI_TOOL_DEFINITIONS]
    assert "reload_plugin" in names
    # Deferred via tool_search like request_restart, excluded from subagents, and a batch barrier.
    assert "reload_plugin" not in tool_search.RESIDENT_TOOLS
    assert "reload_plugin" in agent_subagent.GENERAL_TOOLS_EXCLUDE
    assert "reload_plugin" in agent_loop.BATCH_BARRIER_TOOL_NAMES


def test_unknown_plugin_is_rejected_before_any_invalidation(monkeypatch):
    import agent_extensions as ext
    import plugin_hot_reload

    monkeypatch.setattr(ext, "plugin_manager", lambda: SimpleNamespace(discover=lambda: ()))
    monkeypatch.setattr(
        ext, "invalidate_extension_caches",
        lambda **_: pytest.fail("unknown plugin must not invalidate caches"),
    )
    outcome = asyncio.run(plugin_hot_reload.invoke_reload_plugin(None, {"plugin_id": "missing-plugin"}))
    assert outcome.code == "unknown_plugin"
    assert outcome.kind.value == "failed"


def test_reload_is_targeted_and_reports_changes(monkeypatch):
    import plugin_hot_reload

    rows = [
        {"plugin_id": TARGET, "services": [{"name": "indexer", "status": "running"}]},
        {"plugin_id": "demo.other", "services": []},
    ]
    events = _install(monkeypatch, [_plugin()], rows=rows)
    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET, reason="edited manifest"))

    assert ("invalidate", TARGET, True) in events
    assert ("background", (TARGET,)) in events
    assert payload["changed"] is True
    assert payload["enabled"] is True and payload["active"] is True
    assert payload["signature_before"] == "v1" and payload["signature_after"] == "v1"
    assert payload["background_services"] == [rows[0]]
    assert payload["routes_reinstalled"] is False
    assert any("FastAPI" in warning for warning in payload["warnings"])
    assert payload["errors"] == [] and payload["elapsed_ms"] >= 0


def test_unchanged_plugin_reports_no_change(monkeypatch):
    import plugin_hot_reload

    _install(monkeypatch, [_plugin()], changed=())
    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET))
    assert payload["changed"] is False
    assert payload["changes"]["has_changes"] is False


def test_disabled_plugin_reports_inactive_without_starting_workers(monkeypatch):
    import plugin_hot_reload

    events = _install(monkeypatch, [], enabled=False, changed=())
    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET))

    assert payload["active"] is False and payload["enabled"] is False
    assert ("invalidate", TARGET, False) in events
    assert ("background", ()) not in events
    assert payload["warnings"]


def test_load_errors_for_the_plugin_are_surfaced(monkeypatch):
    import plugin_hot_reload

    load_errors = [f"{TARGET}: manifest rejected", "other-plugin: unrelated"]
    _install(monkeypatch, [], errors=load_errors, changed=())
    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET))
    assert payload["errors"] == [load_errors[0]]


def test_routes_are_reinstalled_and_mcp_refreshed(monkeypatch):
    import agent_mcp
    import plugin_hot_reload
    import plugins.host as host

    calls = []

    def install(app, plugins, context):
        calls.append(("install", app))

    async def start(plugins, context):
        calls.append(("start",))

    async def reload_mcp(plugin_id):
        calls.append(("mcp", plugin_id))

    monkeypatch.setattr(host, "install_bundled_host_extensions", install)
    monkeypatch.setattr(host, "start_bundled_host_extensions", start)
    monkeypatch.setattr(agent_mcp, "reload_plugin", reload_mcp)
    app = object()
    _install(monkeypatch, [_plugin(mcp_servers={"docs": {"command": "node"}})],
             context=(app, {"app": "ctx"}))

    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET))

    assert [call[0] for call in calls] == ["install", "start", "mcp"]
    assert calls[0][1] is app
    assert calls[2] == ("mcp", TARGET)
    assert payload["routes_reinstalled"] is True and payload["mcp_refreshed"] is True
    assert payload["components"]["mcp_servers"] == 1


def test_host_reinstall_failure_is_a_warning_not_a_failure(monkeypatch):
    import plugin_hot_reload
    import plugins.host as host

    def install(app, plugins, context):
        raise RuntimeError("route conflict")

    monkeypatch.setattr(host, "install_bundled_host_extensions", install)
    _install(monkeypatch, [_plugin()], context=(object(), {}))

    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET))
    assert payload["ok"] is True and payload["routes_reinstalled"] is False
    assert any("route conflict" in warning for warning in payload["warnings"])


def test_tool_result_is_json_payload(monkeypatch):
    import plugin_hot_reload

    _install(monkeypatch, [_plugin()])
    outcome = asyncio.run(plugin_hot_reload.invoke_reload_plugin(None, {"plugin_id": "Demo.Target"}))
    body = json.loads(outcome.content)
    assert body["ok"] is True and body["plugin_id"] == TARGET


def test_loaded_signature_reports_the_recorded_baseline(tmp_path):
    from plugins import PluginManager

    root = tmp_path / "demo-hot"
    (root / ".myagent-plugin").mkdir(parents=True)
    (root / ".myagent-plugin" / "plugin.json").write_text(
        json.dumps({"schema_version": 1, "name": "demo-hot", "version": "0.1.0"}),
        encoding="utf-8",
    )
    manager = PluginManager([tmp_path], tmp_path / "state.json")
    manager.enable("demo-hot")

    loaded = manager.load_enabled()
    current = next(plugin for plugin in loaded.plugins if plugin.plugin_id == "demo-hot")
    assert manager.loaded_signature("demo-hot") == current.content_signature

    skill = root / "skills" / "review" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: review\ndescription: demo\n---\n\nbody\n", encoding="utf-8")
    # discovery sees the new tree; the recorded baseline still describes the last load
    assert manager.loaded_signature("demo-hot") != manager.discover()[0].content_signature


def test_security_policy_and_identity_gate_reload_plugin(tmp_path):
    import session_permissions as sp
    from security.models import (
        ApprovalPolicy,
        ApprovalReviewer,
        DecisionOutcome,
        PERMISSION_PRESETS,
        PermissionContext,
        PermissionMode,
        SandboxProfile,
    )
    from security.policy import PolicyEngine
    from security.runtime import classify_tool

    req = classify_tool("reload_plugin", {"plugin_id": "demo"}, tmp_path)
    assert req.action == "tool.call"
    assert req.effect == "control"

    engine = PolicyEngine(tmp_path)
    restricted = engine.decide(req, PERMISSION_PRESETS[PermissionMode.ASK_FOR_APPROVAL])
    assert restricted.outcome is DecisionOutcome.ASK
    assert restricted.rule_id == "tool.control.review"

    full = engine.decide(req, PERMISSION_PRESETS[PermissionMode.FULL_ACCESS])
    assert full.outcome is DecisionOutcome.ALLOW

    readonly = engine.decide(
        req,
        PermissionContext(
            sandbox_profile=SandboxProfile.READ_ONLY,
            approval_policy=ApprovalPolicy.ON_REQUEST,
            reviewer=ApprovalReviewer.USER,
        ),
    )
    assert readonly.outcome is DecisionOutcome.DENY

    for level in ("owner", "whitelist"):
        ok_trusted, rule_trusted, _ = sp.tool_decision("reload_plugin", level)
        assert ok_trusted is True and rule_trusted == ""
    for level in ("private", "group", "stranger"):
        ok, rule, available = sp.tool_decision("reload_plugin", level)
        assert ok is False, f"{level} must not be allowed to reload plugins"
        assert rule == "identity.tool_denied.trusted_only"
        assert "reload_plugin" not in available


def test_subagent_cannot_invoke_reload_plugin(monkeypatch):
    import agent_subagent
    import plugin_hot_reload
    from host_tool_registry import HostToolInvocationContext

    called = []

    async def fail_reload(*_args, **_kwargs):
        called.append(True)
        return {"ok": True}

    monkeypatch.setattr(plugin_hot_reload, "reload_plugin", fail_reload)
    monkeypatch.setattr(agent_subagent.subagent_registry, "is_running", lambda sid: sid == "child-session")

    ctx = HostToolInvocationContext(session_id="child-session", run_id="run-1")
    outcome = asyncio.run(plugin_hot_reload.invoke_reload_plugin(ctx, {"plugin_id": TARGET}))
    assert outcome.kind.value == "failed"
    assert outcome.code == "reload_requires_parent"
    assert called == []


def _write_demo_plugin(base_dir: Path, name: str, skill_body: str = "body-v1") -> Path:
    root = base_dir / name
    (root / ".myagent-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".myagent-plugin" / "plugin.json").write_text(
        json.dumps({"schema_version": 1, "name": name, "version": "0.1.0"}),
        encoding="utf-8",
    )
    skill = root / "skills" / "demo" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(f"---\nname: demo\ndescription: {name}\n---\n\n{skill_body}\n", encoding="utf-8")
    return root


def test_targeted_reload_isolates_unrelated_edited_plugin(tmp_path, monkeypatch):
    import agent_extensions as ext
    import plugin_hot_reload
    from plugins import PluginManager

    root_a = _write_demo_plugin(tmp_path, "plugin-a", "a-v1")
    root_b = _write_demo_plugin(tmp_path, "plugin-b", "b-v1")

    manager = PluginManager([tmp_path], tmp_path / "state.json")
    manager.enable("plugin-a")
    manager.enable("plugin-b")
    initial = manager.load_enabled()
    sig_a1 = next(p.content_signature for p in initial.plugins if p.plugin_id == "plugin-a")
    sig_b1 = next(p.content_signature for p in initial.plugins if p.plugin_id == "plugin-b")

    # Edit BOTH plugins on disk, then reload ONLY plugin-a.
    (root_a / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: plugin-a\n---\n\na-v2\n", encoding="utf-8"
    )
    (root_b / "skills" / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: plugin-b\n---\n\nb-v2\n", encoding="utf-8"
    )

    seen_bg_plugins = []

    async def fake_bg(*, loaded=None):
        seen_bg_plugins.append({p.plugin_id: p.content_signature for p in loaded.plugins})
        return []

    monkeypatch.setattr(ext, "plugin_manager", lambda: manager)
    monkeypatch.setattr(ext, "invalidate_extension_caches", lambda **_: None)
    monkeypatch.setattr(ext, "publish_plugin_cache", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(ext, "start_plugin_background_services", fake_bg)
    monkeypatch.setattr(plugin_hot_reload, "_web_context", lambda: (None, {}))

    payload_a = asyncio.run(plugin_hot_reload.reload_plugin("plugin-a"))
    assert payload_a["changed"] is True
    assert payload_a["signature_before"] == sig_a1
    assert payload_a["signature_after"] != sig_a1
    assert payload_a["changes"]["changed"] == ["plugin-a"]
    # plugin-b kept its previous definition and recorded baseline untouched.
    assert manager.loaded_signature("plugin-b") == sig_b1
    assert seen_bg_plugins[-1]["plugin-b"] == sig_b1

    # Later reloading plugin-b still detects its real change from sig_b1 -> sig_b2.
    payload_b = asyncio.run(plugin_hot_reload.reload_plugin("plugin-b"))
    assert payload_b["changed"] is True
    assert payload_b["signature_before"] == sig_b1
    assert payload_b["signature_after"] != sig_b1


def test_broken_manifest_surfaces_error_and_cleans_up_routes_and_workflows(tmp_path, monkeypatch):
    import agent_extensions as ext
    import plugin_hot_reload
    import plugins.host as host
    import workflow_extensions
    from plugins import PluginManager

    root = _write_demo_plugin(tmp_path, "demo-broken", "v1")
    manager = PluginManager([tmp_path], tmp_path / "state.json")
    manager.enable("demo-broken")
    initial = manager.load_enabled()
    loaded_plugin = next(p for p in initial.plugins if p.plugin_id == "demo-broken")

    stopped = []
    workflow_refreshes = []

    class _Adapter:
        async def stop(self, _ctx, plugin):
            stopped.append(plugin.plugin_id)

    fake_app = SimpleNamespace(routes=[("keep",), ("demo-route",)], openapi_schema={"cached": True})
    fake_ctx = {"session_manager": None, "app": fake_app}

    monkeypatch.setattr(ext, "plugin_manager", lambda: manager)
    monkeypatch.setattr(ext, "invalidate_extension_caches", lambda **_: None)
    monkeypatch.setattr(ext, "publish_plugin_cache", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(plugin_hot_reload, "_web_context", lambda: (fake_app, fake_ctx))
    monkeypatch.setattr(host, "_STARTED", [(loaded_plugin, _Adapter())])
    monkeypatch.setattr(host, "_INSTALLED", {(id(fake_app), "demo-broken", loaded_plugin.content_signature)})
    monkeypatch.setattr(host, "_INSTALLED_ROUTES", {(id(fake_app), "demo-broken"): [("demo-route",)]})
    monkeypatch.setattr(host, "_MODULES", {("demo-broken", loaded_plugin.content_signature): _Adapter()})
    monkeypatch.setitem(sys.modules, "agent_loop", SimpleNamespace())
    monkeypatch.setattr(
        workflow_extensions,
        "activate_bundled_workflow_callbacks",
        lambda mod, *, force=False: workflow_refreshes.append((mod, force)),
    )

    # Corrupt plugin.json after the plugin was already loaded.
    (root / ".myagent-plugin" / "plugin.json").write_text("{ invalid json", encoding="utf-8")

    payload = asyncio.run(plugin_hot_reload.reload_plugin("demo-broken"))
    assert payload["ok"] is True
    assert payload["active"] is False
    assert payload["changed"] is True
    assert payload["errors"]
    assert stopped == ["demo-broken"]
    assert ("demo-route",) not in fake_app.routes
    assert ("keep",) in fake_app.routes
    assert workflow_refreshes and workflow_refreshes[-1][1] is True


def test_removing_mcp_servers_or_disabling_still_reloads_mcp(monkeypatch):
    import agent_extensions as ext
    import agent_mcp
    import plugin_hot_reload

    mcp_calls = []

    async def reload_mcp(plugin_id):
        mcp_calls.append(plugin_id)

    prev = _plugin(mcp_servers={"docs": {"command": "node"}})
    now = _plugin(mcp_servers={})

    class _Manager:
        last_load = SimpleNamespace(plugins=(prev,))

        def discover(self):
            return (now,)

        def reload_changed(self):
            return SimpleNamespace(
                changes=SimpleNamespace(
                    added=(), changed=(TARGET,), removed=(),
                    to_dict=lambda: {"added": [], "changed": [TARGET], "removed": [], "has_changes": True},
                ),
                loaded=SimpleNamespace(plugins=(now,), errors=()),
            )

        def is_enabled(self, _pid):
            return True

        def loaded_signature(self, _pid):
            return "v1"

    async def no_bg(*, loaded=None):
        return []

    monkeypatch.setattr(ext, "plugin_manager", _Manager)
    monkeypatch.setattr(ext, "invalidate_extension_caches", lambda **_: None)
    monkeypatch.setattr(ext, "start_plugin_background_services", no_bg)
    monkeypatch.setattr(plugin_hot_reload, "_web_context", lambda: (None, {}))
    monkeypatch.setattr(agent_mcp, "reload_plugin", reload_mcp)

    payload = asyncio.run(plugin_hot_reload.reload_plugin(TARGET))
    assert payload["mcp_refreshed"] is True
    assert mcp_calls == [TARGET]


def test_error_matching_does_not_bleed_across_prefix_names(monkeypatch):
    import plugin_hot_reload

    load_errors = [
        "foo-bar: manifest rejected",
        "demo.foo: unrelated error",
        "foo: broken skill",
    ]
    _install(
        monkeypatch,
        [],
        discovered=[_plugin(plugin_id="foo")],
        errors=load_errors,
        changed=(),
    )
    payload = asyncio.run(plugin_hot_reload.reload_plugin("foo"))
    assert payload["errors"] == ["foo: broken skill"]


def test_cross_loop_async_lock_serializes_concurrent_loops():
    import threading
    import time
    import plugin_hot_reload

    lock = plugin_hot_reload._CrossLoopAsyncLock()
    active = 0
    max_active = 0
    guard = threading.Lock()
    barrier = threading.Barrier(2)

    async def worker():
        nonlocal active, max_active
        barrier.wait(timeout=5)
        async with lock:
            with guard:
                active += 1
                max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            with guard:
                active -= 1

    threads = [threading.Thread(target=lambda: asyncio.run(worker())) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
        assert not t.is_alive()
    assert max_active == 1


def test_forget_bundled_host_extension_evicts_plugin_submodules_but_keeps_synthetic_state(tmp_path):
    import importlib.util
    import types
    import plugins.host as host

    pkg_dir = tmp_path / "demo_hot_pkg"
    pkg_dir.mkdir()
    mod_file = pkg_dir / "helper.py"
    mod_file.write_text("VALUE = 1\n", encoding="utf-8")

    spec = importlib.util.spec_from_file_location("demo_hot_pkg_helper_test", mod_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["demo_hot_pkg_helper_test"] = module

    synthetic = types.ModuleType("demo_hot_synthetic_state_test")
    synthetic.token = "keep"
    sys.modules["demo_hot_synthetic_state_test"] = synthetic

    try:
        host.forget_bundled_host_extension("demo-hot", plugin_root=tmp_path)
        assert "demo_hot_pkg_helper_test" not in sys.modules
        assert sys.modules.get("demo_hot_synthetic_state_test") is synthetic
    finally:
        sys.modules.pop("demo_hot_pkg_helper_test", None)
        sys.modules.pop("demo_hot_synthetic_state_test", None)


def test_clear_signature_cache_targeted_eviction(tmp_path):
    import os
    from plugins import security as plugin_security

    p1 = _write_demo_plugin(tmp_path, "cache-one", "v1")
    p2 = _write_demo_plugin(tmp_path, "cache-two", "v1")

    plugin_security.plugin_content_signature(p1)
    plugin_security.plugin_content_signature(p2)
    key1 = os.path.normcase(str(p1.resolve()))
    key2 = os.path.normcase(str(p2.resolve()))
    assert key1 in plugin_security._SIGNATURE_CACHE
    assert key2 in plugin_security._SIGNATURE_CACHE

    plugin_security.clear_signature_cache(p1)
    assert key1 not in plugin_security._SIGNATURE_CACHE
    assert key2 in plugin_security._SIGNATURE_CACHE


def test_http_reload_route_precedes_plugin_api_wildcard():
    import webui

    paths = [getattr(route, "path", "") for route in webui.fastapi_app.routes]
    reload_idx = paths.index("/api/plugins/{plugin_id}/reload")
    wildcard_idx = paths.index("/api/plugins/{plugin_id}/{api_path:path}")
    assert reload_idx < wildcard_idx


def test_http_reload_plugin_api_delegates_lossless_reload(monkeypatch):
    import plugin_hot_reload
    import webui
    from plugins import PluginValidationError

    calls = []

    async def fake_reload(plugin_id, *, reason=""):
        calls.append((plugin_id, reason))
        if plugin_id == "missing":
            raise PluginValidationError("Unknown plugin: missing")
        return {"ok": True, "plugin_id": plugin_id, "reason": reason, "elapsed_ms": 12.5}

    monkeypatch.setattr(plugin_hot_reload, "reload_plugin", fake_reload)

    class _Req:
        def __init__(self, raw: bytes):
            self._raw = raw

        async def body(self):
            return self._raw

    # Empty body works
    resp = asyncio.run(webui.reload_plugin_api("sugar-assistant", _Req(b"")))
    assert resp.status_code == 200
    assert json.loads(resp.body) == {
        "ok": True, "plugin_id": "sugar-assistant", "reason": "", "elapsed_ms": 12.5,
    }

    # Explicit reason body works
    resp = asyncio.run(webui.reload_plugin_api("sugar-assistant", _Req(b'{"reason": "console_reload"}')))
    assert resp.status_code == 200
    assert json.loads(resp.body)["reason"] == "console_reload"
    assert calls == [("sugar-assistant", ""), ("sugar-assistant", "console_reload")]

    # Invalid JSON -> 400
    resp = asyncio.run(webui.reload_plugin_api("sugar-assistant", _Req(b"{bad json")))
    assert resp.status_code == 400
    assert json.loads(resp.body)["ok"] is False

    # Unknown plugin -> 404
    resp = asyncio.run(webui.reload_plugin_api("missing", _Req(b"{}")))
    assert resp.status_code == 404
    assert json.loads(resp.body)["ok"] is False
