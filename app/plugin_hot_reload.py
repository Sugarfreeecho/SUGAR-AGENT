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
import inspect
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Mapping

try:  # Production launches with app/ on sys.path; package imports use the fallback.
    from plugins.host import _CrossLoopAsyncLock
except ImportError:  # pragma: no cover - import style depends on the launcher
    from .plugins.host import _CrossLoopAsyncLock

logger = logging.getLogger(__name__)

_LOCK: _CrossLoopAsyncLock = _CrossLoopAsyncLock()


def _reload_lock() -> _CrossLoopAsyncLock:
    """Return the process-wide reload lock safe across event loops and threads."""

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


def _forget_host_module(forget_fn: Any, plugin_id: str, plugin_root: Path | None) -> None:
    """Invoke ``forget_bundled_host_extension``, tolerating 1-arg test stubs."""

    try:
        sig = inspect.signature(forget_fn)
        if "plugin_root" in sig.parameters or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
        ):
            forget_fn(plugin_id, plugin_root=plugin_root)
            return
    except (TypeError, ValueError):
        pass
    forget_fn(plugin_id)


def _refresh_bundled_providers(active: Any) -> None:
    """Re-register bundled LLM/search providers if their registries are already live."""

    try:
        from plugins.host import activate_bundled_provider_extensions
    except ImportError:  # pragma: no cover - import style depends on the launcher
        from .plugins.host import activate_bundled_provider_extensions

    transport_mod = sys.modules.get("llm.transport")
    provider_registry = getattr(transport_mod, "provider_registry", None) if transport_mod is not None else None
    if provider_registry is not None:
        try:
            activate_bundled_provider_extensions([active], provider_registry)
        except Exception:
            logger.debug("LLM provider refresh failed during plugin reload", exc_info=True)

    search_mod = sys.modules.get("search_provider_registry")
    search_registry = getattr(search_mod, "search_provider_registry", None) if search_mod is not None else None
    if search_registry is not None:
        try:
            activate_bundled_provider_extensions(
                [active],
                search_registry,
                registration_method="register_search_providers",
            )
        except Exception:
            logger.debug("Search provider refresh failed during plugin reload", exc_info=True)


async def reload_plugin(plugin_id: str, *, reason: str = "") -> dict[str, Any]:
    """Reload one plugin's definition, workers, routes and MCP connections."""

    import agent_extensions

    invalidate_extension_caches = agent_extensions.invalidate_extension_caches
    plugin_manager = agent_extensions.plugin_manager
    start_plugin_background_services = agent_extensions.start_plugin_background_services

    try:  # Production launches with app/ on sys.path; package imports use the fallback.
        from plugins import PluginValidationError, normalize_namespace
        from plugins.security import error_matches_plugin
    except ImportError:  # pragma: no cover - import style depends on the launcher
        from .plugins import PluginValidationError, normalize_namespace
        from .plugins.security import error_matches_plugin

    started = time.monotonic()
    namespace = normalize_namespace(plugin_id)
    manager = plugin_manager()

    async with _reload_lock():
        # discover() always reflects the current tree; the recorded baseline is
        # the only honest "before" once files have already been edited.
        recorded = getattr(manager, "loaded_signature", None)
        signature_before = recorded(namespace) if callable(recorded) else ""

        last_load = getattr(manager, "last_load", None)
        previous_plugins = getattr(last_load, "plugins", ()) if last_load is not None else ()
        previous_plugin = next(
            (plugin for plugin in previous_plugins if getattr(plugin, "plugin_id", "") == namespace),
            None,
        )
        had_mcp_before = bool(previous_plugin is not None and getattr(previous_plugin, "mcp_servers", None))
        if not had_mcp_before:
            mcp_mod = sys.modules.get("agent_mcp")
            has_servers = getattr(mcp_mod, "has_plugin_servers", None) if mcp_mod is not None else None
            if callable(has_servers):
                try:
                    had_mcp_before = bool(has_servers(namespace))
                except Exception:
                    logger.debug("MCP server probe failed during plugin reload", exc_info=True)

        previous_root = getattr(previous_plugin, "root", None) if previous_plugin is not None else None
        root_lookup = getattr(manager, "plugin_root", None)
        if previous_root is None and callable(root_lookup):
            try:
                previous_root = await asyncio.to_thread(root_lookup, namespace)
            except Exception:
                previous_root = None

        targeted_reload = getattr(manager, "reload_plugin", None)
        if callable(targeted_reload):
            reloaded = await asyncio.to_thread(targeted_reload, namespace)
        else:
            discovered = await asyncio.to_thread(manager.discover)
            known = {plugin.plugin_id for plugin in discovered}
            if namespace not in known and not signature_before:
                raise PluginValidationError(f"Unknown plugin: {plugin_id}")
            reloaded = await asyncio.to_thread(manager.reload_changed)

        changes = reloaded.changes
        loaded = reloaded.loaded
        still_enabled = bool(manager.is_enabled(namespace))
        active = next((plugin for plugin in loaded.plugins if plugin.plugin_id == namespace), None)
        target_root = getattr(active, "root", None) or previous_root

        # Targeted invalidation: only this plugin's workers, monitors and catalog
        # entries are dropped; enabled reloads keep host_sources and active/queued
        # operations intact instead of treating reload as plugin disable.
        await asyncio.to_thread(
            invalidate_extension_caches,
            plugin_id=namespace,
            for_reload=still_enabled,
        )
        if (
            callable(targeted_reload)
            and hasattr(manager, "discovery_dirs")
            and hasattr(manager, "state")
            and callable(getattr(agent_extensions, "publish_plugin_cache", None))
        ):
            try:
                await asyncio.to_thread(agent_extensions.publish_plugin_cache, manager, loaded)
            except Exception:
                logger.debug("Targeted plugin cache publish failed", exc_info=True)
        try:
            from agent_tools import invalidate_skills_cache

            await asyncio.to_thread(invalidate_skills_cache)
        except Exception:  # pragma: no cover - cache invalidation is best effort
            logger.debug("Skill cache invalidation failed during plugin reload", exc_info=True)

        warnings: list[str] = []
        services: list[dict[str, Any]] = []
        routes_reinstalled = False
        mcp_refreshed = False
        app, context = _web_context()

        if active is not None:
            rows = await start_plugin_background_services(loaded=loaded)
            services = [dict(row) for row in rows if row.get("plugin_id") == namespace]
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
                    _forget_host_module(forget_bundled_host_extension, namespace, target_root)
                    forget_bundled_host_install(namespace)
                    # Run route mutation on the event loop thread (matching
                    # webui.refresh_web_plugin_lifecycle) so live HTTP dispatch
                    # never races with a worker thread rewriting app.routes.
                    install_bundled_host_extensions(app, loaded.plugins, context)
                    await start_bundled_host_extensions(loaded.plugins, context)
                    routes_reinstalled = True
                except Exception as exc:
                    warnings.append("Host 路由/生命周期重装失败：" + str(exc))
            else:
                try:
                    from plugins.host import (
                        forget_bundled_host_extension,
                        forget_bundled_host_install,
                    )

                    _forget_host_module(forget_bundled_host_extension, namespace, target_root)
                    forget_bundled_host_install(namespace)
                except Exception:
                    logger.debug("Host module cache cleanup failed", exc_info=True)
                warnings.append("当前进程没有 FastAPI 应用，已跳过分发路由与生命周期回调")
            await asyncio.to_thread(_refresh_bundled_providers, active)
        else:
            # Disabled, deleted, or broken plugins must still tear down any
            # lingering host adapter, routes, and cached Python modules.
            try:
                from plugins.host import (
                    drop_bundled_host_routes,
                    forget_bundled_host_extension,
                    forget_bundled_host_install,
                    stop_bundled_host_extension,
                )

                if app is not None:
                    await stop_bundled_host_extension(
                        namespace, context, release_leases=not still_enabled
                    )
                _forget_host_module(forget_bundled_host_extension, namespace, target_root)
                forget_bundled_host_install(namespace)
                if app is not None:
                    drop_bundled_host_routes(app, namespace)
            except Exception as exc:
                warnings.append("Host 路由/生命周期清理失败：" + str(exc))
            warnings.append(
                "插件当前未启用或装载失败：已清理该插件缓存与 worker，但没有重新装载"
                if not still_enabled
                else "插件重新装载失败，请查看 errors"
            )

        # invalidate_extension_caches() clears bundled workflow callbacks
        # process-wide; always rebuild them for remaining active plugins even
        # when the target plugin became inactive or no FastAPI app is mounted.
        agent_loop_mod = sys.modules.get("agent_loop")
        if agent_loop_mod is not None:
            try:
                from workflow_extensions import activate_bundled_workflow_callbacks

                wf_kwargs: dict[str, Any] = {"force": True}
                try:
                    wf_sig = inspect.signature(activate_bundled_workflow_callbacks)
                    if "loaded_plugins" in wf_sig.parameters:
                        wf_kwargs["loaded_plugins"] = loaded.plugins
                except (TypeError, ValueError):
                    pass
                await asyncio.to_thread(
                    activate_bundled_workflow_callbacks, agent_loop_mod, **wf_kwargs
                )
            except Exception:
                logger.debug("Workflow callback refresh failed during plugin reload", exc_info=True)

        has_mcp_after = bool(getattr(active, "mcp_servers", None))
        if had_mcp_before or has_mcp_after:
            try:
                import agent_mcp

                await agent_mcp.reload_plugin(namespace)
                mcp_refreshed = True
            except Exception as exc:
                warnings.append("MCP 重新发现失败：" + str(exc))

        errors = [
            str(error)
            for error in loaded.errors
            if error_matches_plugin(error, namespace, target_root)
        ]
        payload = {
            "ok": True,
            "plugin_id": namespace,
            "reason": str(reason or "").strip()[:500],
            "enabled": still_enabled,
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
            from agent_subagent import subagent_registry

            if session_id and subagent_registry.is_running(session_id):
                return ToolOutcome.failed(
                    "reload_requires_parent",
                    "请由主 Agent 热重载插件，子 Agent 不能热重载宿主插件",
                )
        except Exception:  # pragma: no cover - subagent registry is optional in tests
            logger.debug("Subagent guard unavailable", exc_info=True)
    try:
        payload = await reload_plugin(plugin_id, reason=str(args.get("reason") or ""))
    except Exception as exc:
        if isinstance(exc, PluginValidationError):
            return ToolOutcome.failed("unknown_plugin", str(exc))
        logger.exception("Plugin hot reload failed: %s", plugin_id)
        return ToolOutcome.failed("plugin_reload_failed", str(exc))
    return ToolOutcome.completed(json.dumps(payload, ensure_ascii=False))
