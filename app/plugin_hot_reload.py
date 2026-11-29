"""Targeted hot reload for one plugin, exposed as the ``reload_plugin`` tool.

A plugin has four moving parts: its on-disk definition (manifest, skills,
hooks, MCP declarations), its isolated runtime workers, its bundled host
adapter (FastAPI routes and lifecycle callbacks), and any published MCP
connections. This module rebuilds those parts for one plugin and leaves every
other plugin's workers alone: the runtime registry is invalidated with a
``plugin_id`` filter, so only the reloaded plugin's workers are dropped.

What is deliberately *not* claimed here: in-flight calls to the plugin's
worker fail when its worker is replaced, and dependency installation is not
part of a reload.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from typing import Any, Mapping

logger = logging.getLogger(__name__)

_LOCK: "asyncio.Lock | None" = None
_LOCK_LOOP: "asyncio.AbstractEventLoop | None" = None


def _reload_lock() -> asyncio.Lock:
    """Return one reload lock per running loop.

    ``asyncio.Lock`` binds to the loop that first awaits it, while tests and
    the desktop shell may create more than one loop in a single process.
    """

    global _LOCK, _LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _LOCK is None or _LOCK_LOOP is not loop:
        _LOCK = asyncio.Lock()
        _LOCK_LOOP = loop
    return _LOCK


def _components(plugin: Any) -> dict[str, int]:
    """Report what the reloaded definition actually contributes.

    ``PluginDefinition.skills`` holds declared skill *roots*; the useful number
    is how many ``SKILL.md`` files those roots expose, so enumerate them and
    fall back to the root count when the loader cannot be consulted.
    """

    try:
        from plugins import skill_resources

        skills = len(skill_resources(plugin))
    except Exception:
        skills = len(getattr(plugin, "skills", ()) or ())
    return {
        "skills": skills,
        "hook_files": len(getattr(plugin, "hooks", ()) or ()),
        "mcp_servers": len(getattr(plugin, "mcp_servers", {}) or {}),
        "agent_roots": len(getattr(plugin, "agents", ()) or ()),
        "prompt_roots": len(getattr(plugin, "prompts", ()) or ()),
    }


def _web_context() -> tuple[Any, dict[str, Any]]:
    """Return the live ASGI app plus the context bundled host adapters expect."""

    webui = sys.modules.get("webui")
    app = getattr(webui, "fastapi_app", None) if webui is not None else None
    if app is None:
        return None, {}
    manager = getattr(webui, "session_manager", None)
    return app, {
        "session_manager": manager,
        "project_root": getattr(webui, "PROJECT_ROOT", None),
        "work_dir": getattr(webui, "WORK_DIR", None),
        "app": app,
    }


async def reload_plugin(plugin_id: str, *, reason: str = "") -> dict[str, Any]:
    """Reload one plugin's definition, workers, routes and MCP connections."""

    from agent_extensions import (
        invalidate_extension_caches,
        plugin_manager,
        start_plugin_background_services,
    )

    try:  # Production launches with app/ on sys.path; package imports use the fallback.
        from plugins import PluginValidationError, normalize_namespace
    except ImportError:  # pragma: no cover - import style depends on the launcher
        from .plugins import PluginValidationError, normalize_namespace

    started = time.monotonic()
    namespace = normalize_namespace(plugin_id)
    manager = plugin_manager()
    known = {plugin.plugin_id for plugin in manager.discover()}
    if namespace not in known:
        raise PluginValidationError(f"Unknown plugin: {plugin_id}")

    async with _reload_lock():
        # discover() always reflects the current tree; the recorded baseline is
        # the only honest "before" once files have already been edited.
        recorded = getattr(manager, "loaded_signature", None)
        signature_before = recorded(namespace) if callable(recorded) else ""
        # 签名缓存按 (目录指纹) 命中，编辑后同一秒内可能读到旧值；
        # 热重载必须看到磁盘现状，先清掉再重新计算。
        try:
            try:
                from plugins.security import clear_signature_cache
            except ImportError:
                from .plugins.security import clear_signature_cache
            clear_signature_cache()
        except Exception:
            logger.debug("Plugin signature cache reset failed", exc_info=True)
        reloaded = await asyncio.to_thread(manager.reload_changed)
        changes = reloaded.changes
        loaded = reloaded.loaded
        still_enabled = bool(manager.is_enabled(namespace))
        # Targeted invalidation: only this plugin's workers, monitors and catalog
        # entries are dropped; enabled reloads keep host_sources and active/queued
        # operations intact instead of treating reload as plugin disable.
        await asyncio.to_thread(
            invalidate_extension_caches,
            plugin_id=namespace,
            for_reload=still_enabled,
        )
        try:
            from agent_tools import invalidate_skills_cache

            await asyncio.to_thread(invalidate_skills_cache)
        except Exception:  # pragma: no cover - cache invalidation is best effort
            logger.debug("Skill cache invalidation failed during plugin reload", exc_info=True)

        active = next((plugin for plugin in loaded.plugins if plugin.plugin_id == namespace), None)
        warnings: list[str] = []
        services: list[dict[str, Any]] = []
        routes_reinstalled = False
        mcp_refreshed = False

        if active is not None:
            rows = await start_plugin_background_services(loaded=loaded)
            services = [dict(row) for row in rows if row.get("plugin_id") == namespace]
            app, context = _web_context()
            if app is not None:
                try:
                    from plugins.host import (
                        forget_bundled_host_extension,
                        forget_bundled_host_install,
                        install_bundled_host_extensions,
                        stop_bundled_host_extension,
                        start_bundled_host_extensions,
                    )

                    # 即使签名没变，也要停掉旧适配器并丢掉模块与路由安装缓存，
                    # 否则插件里改的 Python 代码不会生效（只能重启宿主）。
                    await stop_bundled_host_extension(
                        namespace, context, release_leases=False
                    )
                    forget_bundled_host_extension(namespace)
                    forget_bundled_host_install(namespace)
                    await asyncio.to_thread(
                        install_bundled_host_extensions, app, loaded.plugins, context
                    )
                    agent_loop_mod = sys.modules.get("agent_loop")
                    if agent_loop_mod is not None:
                        try:
                            from workflow_extensions import activate_bundled_workflow_callbacks

                            await asyncio.to_thread(
                                activate_bundled_workflow_callbacks, agent_loop_mod, force=True
                            )
                        except Exception:
                            logger.debug("Workflow callback refresh failed during plugin reload", exc_info=True)
                    await start_bundled_host_extensions(loaded.plugins, context)
                    routes_reinstalled = True
                except Exception as exc:
                    warnings.append("Host 路由/生命周期重装失败：" + str(exc))
            else:
                warnings.append("当前进程没有 FastAPI 应用，已跳过分发路由与生命周期回调")
            if getattr(active, "mcp_servers", None):
                try:
                    import agent_mcp

                    await agent_mcp.reload_plugin(namespace)
                    mcp_refreshed = True
                except Exception as exc:
                    warnings.append("MCP 重新发现失败：" + str(exc))
        else:
            warnings.append(
                "插件当前未启用或装载失败：已清理该插件缓存与 worker，但没有重新装载"
                if not manager.is_enabled(namespace)
                else "插件重新装载失败，请查看 errors"
            )

        errors = [str(error) for error in loaded.errors if namespace in str(error)]
        payload = {
            "ok": True,
            "plugin_id": namespace,
            "reason": str(reason or "").strip()[:500],
            "enabled": manager.is_enabled(namespace),
            "active": active is not None,
            "changed": namespace in (*changes.added, *changes.changed, *changes.removed),
            "signature_before": signature_before,
            "signature_after": getattr(active, "content_signature", ""),
            "changes": changes.to_dict(),
            "components": _components(active) if active is not None else {},
            "background_services": services,
            "routes_reinstalled": routes_reinstalled,
            "mcp_refreshed": mcp_refreshed,
            "errors": errors,
            "warnings": warnings,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        return payload


def _origin_plugin_ids_for_run(
    session_id: str,
    run_id: str,
    normalize_namespace,
) -> frozenset[str]:
    """Return normalized plugin IDs that originated or own the calling run."""

    origins: set[str] = set()

    def _record_source(source: Any) -> None:
        if not isinstance(source, Mapping):
            return
        if str(source.get("kind") or "plugin").strip().lower() == "runtime":
            return
        raw_id = str(source.get("id") or "").strip()
        if not raw_id:
            return
        try:
            origins.add(normalize_namespace(raw_id))
        except Exception:
            origins.add(raw_id.lower())

    def _record_principal(principal: Any) -> None:
        ancestors = (
            principal.get("source_ancestors")
            if isinstance(principal, Mapping)
            else getattr(principal, "source_ancestors", None)
        )
        if isinstance(ancestors, (list, tuple)):
            for ancestor in ancestors:
                _record_source(ancestor)

    sid = str(session_id or "").strip()
    rid = str(run_id or "").strip()
    if sid and rid:
        try:
            from session_control.integration import application

            control_app = application()
            if control_app is not None:
                operation = control_app.store.operation_for_run(sid, rid)
                if isinstance(operation, Mapping):
                    request = operation.get("request")
                    if isinstance(request, Mapping):
                        _record_source(request.get("_source"))
                        _record_principal(request.get("_principal"))
        except Exception:
            logger.debug("Origin plugin lookup via control store failed", exc_info=True)

    try:
        from session_control.configuration import _principal_context

        active_principal = _principal_context.get()
        if active_principal is not None:
            _record_principal(active_principal)
    except Exception:
        logger.debug("Origin plugin lookup via active principal failed", exc_info=True)

    return frozenset(origins)


def _self_reload_denied_message(namespace: str) -> str:
    if namespace == "browser-use":
        return (
            "不能在由插件 'browser-use' 发起的当前运行中热重载该插件自身"
            "（会断开当前浏览器扩展连接并丢失页面绑定上下文）。"
            "如果遇到 browser_disconnected，热重载插件无法唤醒扩展，请先提示用户点击浏览器扩展图标唤醒或检查扩展连接；"
            "若需让代码改动生效，请在主窗口会话调用 reload_plugin，或在设置页停用后再启用。"
        )
    return (
        f"不能在由插件 '{namespace}' 发起的当前运行中热重载该插件自身"
        "（会重置该插件的运行时连接与上下文）。"
        "请在主窗口会话中调用 reload_plugin，或在设置页停用后再启用该插件。"
    )


async def invoke_reload_plugin(context, arguments):
    """Host invoker for the ``reload_plugin`` model tool."""

    from tool_registry import ToolOutcome

    try:
        from plugins import PluginValidationError, normalize_namespace
    except ImportError:  # pragma: no cover - import style depends on the launcher
        from .plugins import PluginValidationError, normalize_namespace

    args = arguments if isinstance(arguments, Mapping) else {}
    plugin_id = str(args.get("plugin_id") or "").strip()
    if not plugin_id:
        return ToolOutcome.failed("plugin_id_required", "请提供要热重载的插件 ID")
    try:
        from runtime_lifecycle import is_draining

        if is_draining():
            return ToolOutcome.failed("restart_in_progress", "服务正在重启，请等恢复后再热重载插件")
    except Exception:  # pragma: no cover - lifecycle module is optional in tests
        logger.debug("Lifecycle drain check unavailable", exc_info=True)
    try:
        namespace = normalize_namespace(plugin_id)
    except PluginValidationError as exc:
        return ToolOutcome.failed("unknown_plugin", str(exc))
    if context is not None:
        session_id = str(getattr(context, "session_id", "") or "").strip()
        run_id = str(getattr(context, "run_id", "") or "").strip()
        origins = _origin_plugin_ids_for_run(session_id, run_id, normalize_namespace)
        if namespace in origins:
            return ToolOutcome.failed(
                "plugin_self_reload_denied",
                _self_reload_denied_message(namespace),
            )
    try:
        payload = await reload_plugin(plugin_id, reason=str(args.get("reason") or ""))
    except Exception as exc:
        if isinstance(exc, PluginValidationError):
            return ToolOutcome.failed("unknown_plugin", str(exc))
        logger.exception("Plugin hot reload failed: %s", plugin_id)
        return ToolOutcome.failed("plugin_reload_failed", str(exc))
    return ToolOutcome.completed(json.dumps(payload, ensure_ascii=False))
