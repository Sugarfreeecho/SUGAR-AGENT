"""Regression tests for the P0 "reload_plugin kills its own run" defect.

Covers the four fixes end to end through the real ``plugin_hot_reload`` and
``plugins.host`` seams:
1. ``reload_plugin`` recycles monitors/workers and restarts the bundled host
   adapter once without disabling ``host_sources[plugin_id]``, bumping its
   epoch, or cancelling running/queued operations; disabling a plugin still
   revokes the source and interrupts/cancels its operations.
2. ``invoke_reload_plugin`` rejects self-reload from runs originated by the
   target plugin, including subagent runs carrying it in ``source_ancestors``.
3. ``_interrupt_terminal_text`` only claims automatic resume for reasons in
   ``AUTO_RESUME_INTERRUPT_REASONS`` (shared with ``_runtime_v2_auto_resume_pending``).
4. ``browser-use`` prompt guidance explicitly warns against calling
   ``reload_plugin("browser-use")`` on ``browser_disconnected``.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.test_session_control import composed, new_session


SOURCE = "browser-use"
ROOT = Path(__file__).resolve().parents[1]


def _seed_operation(c, session_id, *, status="running", suffix="", source_id=SOURCE, epoch=None, principal=None):
    """Create a control-plane operation owned by ``source_id``."""

    if epoch is None:
        live = c.store.get("host_sources", source_id)
        epoch = live["epoch"] if live else 1
    params = {
        "session_id": session_id,
        "message": "capture a full-page screenshot",
        "_source": {"id": source_id, "epoch": epoch},
    }
    if principal is not None:
        params["_principal"] = principal
    op, duplicate = c.store.admit(
        "host:" + source_id,
        f"reload-{source_id}-{session_id}-{suffix or status}",
        "session.send",
        params,
    )
    assert not duplicate
    if status != "queued":
        c.store.update_operation(op["id"], expected="queued", status=status)
    return c.store.get_operation(op["id"])


def _wire_control(composed, monkeypatch):
    import agent_harness
    import session_control.integration as integration

    monkeypatch.setattr(integration, "_application", composed.control)
    monkeypatch.setattr(agent_harness, "session_manager", composed.manager)


def _install_reload_harness(composed, monkeypatch, *, plugin_id=SOURCE, signature="sig-v1", enabled=True):
    """Wire real ``plugin_hot_reload`` + ``plugins.host`` against a stub bundled adapter."""

    import agent_extensions as ext
    import agent_tools
    import plugin_hot_reload
    import plugins.host as host
    import workflow_extensions

    lifecycle_events = []
    plugin = SimpleNamespace(
        plugin_id=plugin_id,
        content_signature=signature,
        permissions={},
        skills=(),
        hooks=(),
        mcp_servers={},
        agents=(),
        prompts=(),
        raw_manifest={"capabilities": {"trusted_host": {"entry": "host.py"}}},
    )

    class _Adapter:
        def install(self, app, context, p):
            lifecycle_events.append(("install", p.plugin_id, p.content_signature))
            app.routes.append(("route", p.plugin_id, len(lifecycle_events)))

        async def start(self, context, p):
            lifecycle_events.append(("start", p.plugin_id, p.content_signature))

        async def stop(self, context, p):
            lifecycle_events.append(("stop", p.plugin_id, p.content_signature))

    adapter = _Adapter()
    fake_app = SimpleNamespace(routes=[])
    fake_context = {"session_manager": composed.manager, "app": fake_app}

    class _Manager:
        def discover(self):
            return (plugin,)

        def reload_changed(self):
            loaded_plugins = (plugin,) if enabled else ()
            return SimpleNamespace(
                changes=SimpleNamespace(
                    added=(),
                    changed=(),
                    removed=(),
                    to_dict=lambda: {"added": [], "changed": [], "removed": [], "has_changes": False},
                ),
                loaded=SimpleNamespace(plugins=loaded_plugins, errors=()),
            )

        def is_enabled(self, pid):
            return enabled if pid == plugin_id else False

        def loaded_signature(self, pid):
            return signature if pid == plugin_id else ""

    async def no_background(*, loaded=None):
        return []

    monkeypatch.setattr(ext, "plugin_manager", _Manager)
    monkeypatch.setattr(ext, "start_plugin_background_services", no_background)
    monkeypatch.setattr(
        ext,
        "get_plugin_runtime_registry",
        lambda: SimpleNamespace(invalidate=lambda **kwargs: lifecycle_events.append(("runtime_invalidate", kwargs))),
    )
    monkeypatch.setattr(workflow_extensions, "invalidate_bundled_workflow_callbacks", lambda: None)
    monkeypatch.setattr(agent_tools, "invalidate_skills_cache", lambda: None)
    monkeypatch.setattr(plugin_hot_reload, "_web_context", lambda: (fake_app, fake_context))

    monkeypatch.setattr(host, "_LIFECYCLE_LOCK", asyncio.Lock())
    monkeypatch.setattr(host, "_STARTED", [(plugin, adapter)])
    monkeypatch.setattr(host, "_INSTALLED", {(id(fake_app), plugin_id, signature)})
    monkeypatch.setattr(host, "_INSTALLED_ROUTES", {(id(fake_app), plugin_id): [("old-route",)]})
    monkeypatch.setattr(host, "_MODULES", {(plugin_id, signature): adapter})
    monkeypatch.setattr(host, "_module", lambda p: adapter if p.plugin_id == plugin_id else None)
    fake_app.routes.append(("old-route",))
    return lifecycle_events, fake_app, fake_context


def test_reload_plugin_preserves_runs_queued_ops_source_epoch_and_restarts_once(composed, monkeypatch):
    import plugin_hot_reload
    from session_control.policy import Principal
    from session_control.public import source_state

    _wire_control(composed, monkeypatch)
    events, fake_app, _ = _install_reload_harness(composed, monkeypatch)

    async def scenario():
        c = composed
        sid_running = await new_session(c)
        sid_queued = await new_session(c)
        initial_source = source_state(SOURCE, True, app=c.control)
        running_op = _seed_operation(c, sid_running, status="running", epoch=initial_source["epoch"])
        queued_op = _seed_operation(c, sid_queued, status="queued", epoch=initial_source["epoch"])

        payload = await plugin_hot_reload.reload_plugin(SOURCE, reason="code edit")

        assert payload["ok"] is True
        assert payload["routes_reinstalled"] is True
        # Active and queued operations stay intact; host_sources stays enabled with the same epoch.
        assert c.manager.is_interrupt_requested(sid_running, running_op["run_id"]) is False
        assert c.store.get_operation(running_op["id"])["status"] == "running"
        assert c.store.get_operation(queued_op["id"])["status"] == "queued"
        after_source = c.store.get("host_sources", SOURCE)
        assert after_source["enabled"] is True
        assert after_source["epoch"] == initial_source["epoch"]

        # An active run holding the original epoch still passes control authorization.
        principal = Principal(
            "host:" + SOURCE,
            SOURCE,
            False,
            {"scope": "all", "capabilities": ["read", "session.send"]},
            "host",
        )
        c.service.authorize(
            principal,
            "session.send",
            {"session_id": sid_running, "_source": {"id": SOURCE, "epoch": initial_source["epoch"]}},
        )

        # Single stop -> install -> start cycle (no redundant double restart), old routes replaced.
        adapter_steps = [step[0] for step in events if step[0] in {"stop", "install", "start"}]
        assert adapter_steps == ["stop", "install", "start"]
        assert ("old-route",) not in fake_app.routes
        assert len(fake_app.routes) == 1

    asyncio.run(scenario())


def test_disable_paths_still_interrupt_running_and_cancel_queued_operations(composed, monkeypatch):
    import agent_extensions as ext
    import plugins.host as host
    import workflow_extensions
    from session_control.public import source_state

    _wire_control(composed, monkeypatch)
    monkeypatch.setattr(ext, "get_plugin_runtime_registry", lambda: SimpleNamespace(invalidate=lambda **_: None))
    monkeypatch.setattr(workflow_extensions, "invalidate_bundled_workflow_callbacks", lambda: None)

    async def scenario():
        c = composed
        sid_running = await new_session(c)
        sid_queued = await new_session(c)
        initial_source = source_state(SOURCE, True, app=c.control)
        running_op = _seed_operation(c, sid_running, status="running", epoch=initial_source["epoch"])
        queued_op = _seed_operation(c, sid_queued, status="queued", epoch=initial_source["epoch"])

        # Default invalidate_extension_caches (used by set_plugin_enabled) must still disable & cancel.
        await asyncio.to_thread(ext.invalidate_extension_caches, plugin_id=SOURCE)

        assert c.manager.is_interrupt_requested(sid_running, running_op["run_id"]) is True
        assert c.manager.get_interrupt_reason(sid_running) == "plugin_disabled"
        assert c.store.get_operation(running_op["id"])["status"] == "cancelling"
        assert c.store.get_operation(queued_op["id"])["status"] == "cancelled"
        assert c.store.get("host_sources", SOURCE)["enabled"] is False
        assert c.store.get("host_sources", SOURCE)["epoch"] == initial_source["epoch"] + 1

        # Default stop_bundled_host_extension (release_leases=True) also cancels operations.
        sid_stop = await new_session(c)
        renewed = source_state(SOURCE, True, app=c.control)
        stop_op = _seed_operation(c, sid_stop, status="running", suffix="stop", epoch=renewed["epoch"])
        stub_plugin = SimpleNamespace(plugin_id=SOURCE, content_signature="v1")
        monkeypatch.setattr(host, "_LIFECYCLE_LOCK", asyncio.Lock())
        monkeypatch.setattr(host, "_STARTED", [(stub_plugin, SimpleNamespace())])

        await host.stop_bundled_host_extension(SOURCE, {"session_manager": c.manager})
        assert c.manager.is_interrupt_requested(sid_stop, stop_op["run_id"]) is True
        assert c.store.get("host_sources", SOURCE)["enabled"] is False

    asyncio.run(scenario())


def test_host_extension_hot_upgrade_and_route_tracking_preserve_operations(composed, monkeypatch):
    import plugins.host as host
    from session_control.public import source_state

    _wire_control(composed, monkeypatch)

    async def scenario():
        c = composed
        sid = await new_session(c)
        initial_source = source_state(SOURCE, True, app=c.control)
        running_op = _seed_operation(c, sid, status="running", suffix="upgrade", epoch=initial_source["epoch"])

        v1 = SimpleNamespace(plugin_id=SOURCE, content_signature="v1", permissions={})
        v2 = SimpleNamespace(plugin_id=SOURCE, content_signature="v2", permissions={})
        calls = []

        class _Mod:
            def install(self, app, context, plugin):
                # Simulate a plugin that also prunes existing routes before adding its own.
                app.routes[:] = [r for r in app.routes if not (isinstance(r, tuple) and r[0] == "self-pruned")]
                app.routes.append(("self-pruned", plugin.content_signature))

            async def start(self, context, plugin):
                calls.append(("start", plugin.content_signature))

            async def stop(self, context, plugin):
                calls.append(("stop", plugin.content_signature))

        mod = _Mod()
        fake_app = SimpleNamespace(routes=[("keep",), ("self-pruned", "legacy")], openapi_schema={"cached": True})
        monkeypatch.setattr(host, "_LIFECYCLE_LOCK", asyncio.Lock())
        monkeypatch.setattr(host, "_STARTED", [(v1, mod)])
        monkeypatch.setattr(host, "_INSTALLED", set())
        monkeypatch.setattr(host, "_INSTALLED_ROUTES", {})
        monkeypatch.setattr(host, "_module", lambda p: mod)
        ctx = {"session_manager": c.manager}

        # Route tracking must still capture newly added routes even when install() pruned earlier entries.
        host.install_bundled_host_extensions(fake_app, [v1], ctx)
        assert fake_app.openapi_schema is None
        assert host._INSTALLED_ROUTES[(id(fake_app), SOURCE)] == [("self-pruned", "v1")]

        # Upgrading v1 -> v2 while still enabled must NOT disable source or interrupt run.
        await host.start_bundled_host_extensions([v2], ctx)
        assert calls == [("stop", "v1"), ("start", "v2")]
        assert c.manager.is_interrupt_requested(sid, running_op["run_id"]) is False
        assert c.store.get("host_sources", SOURCE)["enabled"] is True
        assert c.store.get("host_sources", SOURCE)["epoch"] == initial_source["epoch"]

        # Removing the plugin from desired list IS a disable and MUST interrupt the run.
        await host.start_bundled_host_extensions([], ctx)
        assert c.manager.is_interrupt_requested(sid, running_op["run_id"]) is True
        assert c.store.get("host_sources", SOURCE)["enabled"] is False

    asyncio.run(scenario())


def test_invoke_reload_plugin_denies_self_reload_for_direct_and_subagent_runs(composed, monkeypatch):
    import plugin_hot_reload
    from host_tool_registry import HostToolInvocationContext
    from session_control.public import source_state

    _wire_control(composed, monkeypatch)
    called = []

    async def fake_reload(plugin_id, *, reason=""):
        called.append((plugin_id, reason))
        return {"ok": True, "plugin_id": plugin_id}

    monkeypatch.setattr(plugin_hot_reload, "reload_plugin", fake_reload)

    async def scenario():
        c = composed
        sid_direct = await new_session(c)
        source = source_state(SOURCE, True, app=c.control)
        direct_op = _seed_operation(c, sid_direct, status="running", epoch=source["epoch"])

        direct_ctx = HostToolInvocationContext(session_id=sid_direct, run_id=direct_op["run_id"])
        denied = await plugin_hot_reload.invoke_reload_plugin(direct_ctx, {"plugin_id": "Browser-Use"})
        assert denied.kind.value == "failed"
        assert denied.code == "plugin_self_reload_denied"
        assert "browser_disconnected" in denied.message
        assert called == []

        # Reloading a different plugin from the same browser-use run is allowed.
        allowed_other = await plugin_hot_reload.invoke_reload_plugin(direct_ctx, {"plugin_id": "sugar-assistant"})
        assert allowed_other.kind.value == "completed"
        assert called == [("sugar-assistant", "")]

        # A subagent spawned from a browser-use session carries browser-use in source_ancestors.
        sid_subagent = await new_session(c)
        subagent_op = _seed_operation(
            c,
            sid_subagent,
            status="running",
            suffix="subagent",
            source_id="@runtime/subagents",
            epoch=1,
            principal={
                "id": "host:@runtime/subagents",
                "source_ancestors": [
                    {"id": SOURCE, "epoch": source["epoch"], "kind": "browser-pairing"},
                    {"id": "@runtime/subagents", "epoch": 1, "kind": "runtime"},
                ],
            },
        )
        subagent_ctx = HostToolInvocationContext(session_id=sid_subagent, run_id=subagent_op["run_id"])
        denied_subagent = await plugin_hot_reload.invoke_reload_plugin(subagent_ctx, {"plugin_id": SOURCE})
        assert denied_subagent.kind.value == "failed"
        assert denied_subagent.code == "plugin_self_reload_denied"
        assert len(called) == 1

    asyncio.run(scenario())


def test_interrupt_terminal_copy_matches_auto_resume_allowlist(monkeypatch):
    import agent_loop
    import runtime_v2
    import webui

    monkeypatch.setattr(runtime_v2, "runtime_v2_primary", lambda: True)
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 0)
    monkeypatch.setattr(webui, "_session_was_manually_stopped", lambda _sid: False)

    def check(reason):
        class _Manager:
            def get_interrupt_reason(self, _sid):
                return reason

        monkeypatch.setattr(agent_loop, "session_manager", _Manager())
        text = agent_loop._interrupt_terminal_text("session")
        pending = webui._runtime_v2_auto_resume_pending(
            "session",
            snapshot={"runs": {"r1": {"status": "interrupted", "reason": reason, "finished_seq": 3}}},
        )
        return text, pending

    for non_resumable in ("plugin_disabled", "custom_fatal_abort"):
        text, pending = check(non_resumable)
        assert pending is False
        assert "服务恢复后会自动继续" not in text
        assert "重发" in text or "重新发送" in text

    for resumable in agent_loop.AUTO_RESUME_INTERRUPT_REASONS:
        text, pending = check(resumable)
        assert pending is True
        assert "服务恢复后会自动继续" in text

    i18n_src = (ROOT / "frontend/src/app/modules/i18n.js").read_text(encoding="utf-8")
    for non_resumable in ("plugin_disabled", "custom_fatal_abort"):
        text, _ = check(non_resumable)
        assert f"'{text}':" in i18n_src


def test_manual_stop_reasons_are_unified_across_loop_webui_and_control(composed, monkeypatch):
    import agent_loop
    import session_control.integration as integration
    import webui
    from session_lifecycle import MANUAL_STOP_INTERRUPT_REASONS

    for manual_reason in ("user_button", "user_cancelled", "remote_user", "control_stop", "manual_stop"):
        assert manual_reason in MANUAL_STOP_INTERRUPT_REASONS

        class _ManualManager:
            def is_interrupt_requested(self, _sid):
                return True

            def get_interrupt_reason(self, _sid):
                return manual_reason

        monkeypatch.setattr(agent_loop, "session_manager", _ManualManager())
        monkeypatch.setattr(webui, "session_manager", _ManualManager())
        assert agent_loop._interrupt_terminal_text("session") == "任务已由用户中断。"
        assert webui._session_was_manually_stopped("session") is True

    # session_stopped also respects the unified reason set (including user_cancelled).
    _wire_control(composed, monkeypatch)

    async def check_control_stop():
        sid = await new_session(composed)
        op = _seed_operation(composed, sid, status="queued", suffix="manual-stop")
        integration.session_stopped(composed.manager, sid, "user_cancelled")
        assert composed.store.get_operation(op["id"])["status"] == "cancelled"

    asyncio.run(check_control_stop())


def test_browser_use_prompt_guidance_forbids_self_reload_on_disconnect():
    from plugins import load_plugin
    import plugins.host as host

    plugin = load_plugin(ROOT / "plugins" / "browser-use")
    host_module = host._module(plugin)
    manager = host_module.BrowserManager(service=None)
    manager.catalog = [{"type": "function", "function": {"name": "browser_snapshot"}}]
    manager.enabled = lambda: True

    guidance = manager.prompt_guidance()
    assert "browser_disconnected" in guidance
    assert 'reload_plugin("browser-use")' in guidance
    assert "run_shell" in guidance
    assert "browser_*" in guidance


def test_system_tool_contract_guides_preferring_browser_use_over_run_shell():
    zh = (ROOT / "app" / "prompt.md").read_text(encoding="utf-8")
    en = (ROOT / "app" / "prompt.en.md").read_text(encoding="utf-8")
    assert "browser-use" in zh and "browser_*" in zh and "run_shell" in zh
    assert "browser-use" in en and "browser_*" in en and "run_shell" in en
