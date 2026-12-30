"""Host integration for Hooks, declarative resources, and Plugin API runtimes.

Executable plugin entrypoints are only loaded in isolated worker processes.
This module supplies one process-wide plugin registry plus one Hook manager per
asyncio event loop, so the main loop and its worker loop do not share loop-bound
locks.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import threading
import time
import weakref
from ui_metadata_cache import MetadataCache
from agent_local_timing import local_timed, local_step, mark_local
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Tuple

from myagent_plugin_sdk import parse_deferred_result, strip_deferred_result

try:  # Production launches with app/ on sys.path; package imports use the fallback.
    from hooks import HookDispatchResult, HookManager, HookSource, hooks_enabled
    from plugins import (
        DeferredTokenExpiredError,
        PluginLoadResult,
        PluginManager,
        PluginReloadResult,
        get_plugin_manager,
        get_plugin_runtime_registry,
        plugins_enabled,
    )
except ImportError:  # pragma: no cover - import style depends on the launcher
    from .hooks import HookDispatchResult, HookManager, HookSource, hooks_enabled
    from .plugins import (
        DeferredTokenExpiredError,
        PluginLoadResult,
        PluginManager,
        PluginReloadResult,
        get_plugin_manager,
        get_plugin_runtime_registry,
        plugins_enabled,
    )

logger = logging.getLogger(__name__)

try:  # Plugin product tiers are shared by runtime and desktop packaging.
    from plugins import tiers as plugin_tiers
except ImportError:  # pragma: no cover - package import style
    from .plugins import tiers as plugin_tiers

# The TTL is deliberately long because every supported mutation path (enable/
# disable, install, uninstall, settings change, extension env update) calls
# invalidate_extension_caches(); ambient drift is bounded by the TTL itself.
_CACHE_TTL_SECONDS = 30.0
_lock = threading.RLock()
# Serializes directory scans without blocking cache readers: _lock is only
# ever held for cache reads/writes, never while walking plugin trees.
_scan_lock = threading.Lock()
_plugin_cache: Optional[Tuple[float, tuple[Any, ...], PluginLoadResult]] = None
_extension_catalog_generation = 0
_management_snapshot_cache = MetadataCache(ttl=10.0, stale_while_revalidate=True)
_plugin_catalog_snapshot_cache = MetadataCache(ttl=10.0, stale_while_revalidate=True)
_hook_managers: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[str, HookManager]]" = (
    weakref.WeakKeyDictionary()
)


def _project_root() -> Path:
    from agent_harness import WORK_DIR

    return Path(WORK_DIR).expanduser().resolve()


def _bundled_plugins_root() -> Path:
    return Path(__file__).resolve().parents[1] / "plugins"


def _plugin_installer(plugin_id=""):
    """Keep lifecycle writes in a user/configured root, never bundled source."""

    try:
        from plugins import PluginInstaller
    except ImportError:  # pragma: no cover - package import style
        from .plugins import PluginInstaller

    discovery_dirs = tuple(plugin_manager().discovery_dirs)
    bundled = _bundled_plugins_root().resolve()
    from mac_profile import PACKAGED, CODE
    if PACKAGED:
        available = [p for p in discovery_dirs if not Path(p).resolve().is_relative_to(CODE.parents[2])]
        if not available:
            raise ValueError("没有可写的外置插件目录")
        owner = plugin_manager().plugin_root(plugin_id) if plugin_id else None
        writable = next((p for p in available if owner and Path(owner).resolve().parent == Path(p).resolve()),
                        available[-1])
        return PluginInstaller(discovery_dirs, install_root=writable)
    writable = next(
        (
            path
            for path in reversed(discovery_dirs)
            if Path(path).expanduser().resolve() != bundled
        ),
        discovery_dirs[0],
    )
    return PluginInstaller(discovery_dirs, install_root=writable)


def _is_bundled_system_plugin(plugin: Any) -> bool:
    """Hide only host-shipped system plugins, never a user plugin by declaration alone."""
    if not bool(getattr(plugin, "system_builtin", False)):
        return False
    if str(getattr(plugin, "source_format", "") or "").strip() != "native":
        return False
    try:
        Path(plugin.root).resolve().relative_to(_bundled_plugins_root().resolve())
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def hooks_config_path() -> Path:
    configured = str(os.getenv("HOOKS_PATH") or os.getenv("HOOKS_CONFIG_PATH") or "").strip()
    if configured:
        path = Path(configured).expanduser()
        return (path if path.is_absolute() else _project_root() / path).resolve()
    return (_project_root() / "hooks.json").resolve()


def plugin_manager() -> PluginManager:
    return get_plugin_manager()


def load_plugins(
    *, force: bool = False, refresh_loop: Optional[asyncio.AbstractEventLoop] = None,
) -> PluginLoadResult:
    """Return enabled plugin resources with a hot-path cache.

    Cache readers never block on a directory scan: a stale entry is served
    as-is and a single background refresh re-populates the cache (one scan
    runs at a time via _scan_lock, other callers reuse the stale entry).
    """

    global _plugin_cache
    now = time.monotonic()
    manager = plugin_manager()
    cache_key = (
        id(manager),
        plugins_enabled(),
        tuple(str(path) for path in manager.discovery_dirs),
        str(manager.state.path),
    )
    with _lock:
        generation = _extension_catalog_generation
    if not force:
        with _lock:
            if (
                _plugin_cache
                and _plugin_cache[1] == cache_key
                and now - _plugin_cache[0] <= _CACHE_TTL_SECONDS
            ):
                return _plugin_cache[2]
            cached_entry = _plugin_cache if _plugin_cache and _plugin_cache[1] == cache_key else None
            if cached_entry is not None:
                # Stale serve: don't block the caller on a rescan; schedule it.
                if _schedule_plugin_cache_refresh(manager, cache_key, loop=refresh_loop):
                    return cached_entry[2]
    with _scan_lock:
        # Re-check under the scan lock: another thread's refresh may have
        # already populated a fresh cache while we waited.
        if not force:
            with _lock:
                if (
                    _plugin_cache
                    and _plugin_cache[1] == cache_key
                    and time.monotonic() - _plugin_cache[0] <= _CACHE_TTL_SECONDS
                ):
                    return _plugin_cache[2]
        with local_step("plugin_catalog_sync_load"):
            loaded = manager.load_enabled()
        with _lock:
            if generation == _extension_catalog_generation:
                _plugin_cache = (time.monotonic(), cache_key, loaded)
        return loaded


_DISCOVERY_TTL_SECONDS = 10.0
_discovery_lock = threading.Lock()
_discovery_cache: Optional[Tuple[tuple[Any, ...], float, Tuple[Any, ...]]] = None


def plugin_definitions(*, refresh: bool = False) -> Tuple[Any, ...]:
    """Return every discovered plugin, enabled or not, from a short-lived cache.

    Read-only lookups (the availability check and the bundled settings
    fallback) must not rescan every plugin tree on each request: discovery
    signs every file in asset-heavy trees. Enable/disable, install and
    uninstall all call invalidate_extension_caches(), which bumps the catalog
    generation and makes the next call rebuild immediately.
    """

    global _discovery_cache
    manager = plugin_manager()
    key = (
        id(manager),
        extension_catalog_generation(),
        plugins_enabled(),
        tuple(str(path) for path in manager.discovery_dirs),
        str(manager.state.path),
    )
    if not refresh:
        with _discovery_lock:
            entry = _discovery_cache
            if entry is not None and entry[0] == key and time.monotonic() - entry[1] <= _DISCOVERY_TTL_SECONDS:
                return entry[2]
    with _scan_lock:
        if not refresh:
            with _discovery_lock:
                entry = _discovery_cache
                if entry is not None and entry[0] == key and time.monotonic() - entry[1] <= _DISCOVERY_TTL_SECONDS:
                    return entry[2]
        plugins = tuple(manager.discover_report().plugins)
        with _discovery_lock:
            _discovery_cache = (key, time.monotonic(), plugins)
        return plugins


def _schedule_plugin_cache_refresh(
    manager: PluginManager,
    cache_key: tuple[Any, ...],
    *, loop: Optional[asyncio.AbstractEventLoop] = None,
) -> bool:
    """Kick off one background plugin rescan; returns False if impossible.

    Must be called with _lock held and a stale cache entry present. Workers
    with an explicit owner loop hand scheduling back to it. Sync callers with
    no usable loop (the plugin HTTP gateway runs on a threadpool) refresh on a
    daemon thread and keep serving the stale entry instead of blocking the
    request on a full rescan. Only one background refresh is in flight at a
    time (process-wide); the caller rescans inline only when no cache exists.
    """

    global _swr_refresh_in_flight
    try:
        current_loop = asyncio.get_running_loop()
    except RuntimeError:
        current_loop = None
    if loop is None:
        loop = current_loop
    generation = _extension_catalog_generation
    if loop is not None and current_loop is not loop:
        def submit_on_owner_loop() -> None:
            with _lock:
                # A settings/inventory invalidation may have superseded the
                # entry, or another refresh may have completed while this
                # callback waited. Do not rescan a different or now-fresh key.
                cached = _plugin_cache
                if (generation == _extension_catalog_generation and cached
                        and cached[1] == cache_key
                        and time.monotonic() - cached[0] > _CACHE_TTL_SECONDS):
                    _schedule_plugin_cache_refresh(manager, cache_key, loop=loop)
        try:
            loop.call_soon_threadsafe(submit_on_owner_loop)
        except RuntimeError:
            if not loop.is_closed():
                raise
            return False
        return True
    if _swr_refresh_in_flight:
        return True
    _swr_refresh_in_flight = True
    _swr_work_begin()

    def _scan_and_publish() -> None:
        global _plugin_cache
        try:
            with _scan_lock:
                loaded = manager.load_enabled()
            with _lock:
                if generation == _extension_catalog_generation:
                    _plugin_cache = (time.monotonic(), cache_key, loaded)
        except Exception:
            logger.warning("Background plugin cache refresh failed", exc_info=True)

    def _finish() -> None:
        global _swr_refresh_in_flight
        with _lock:
            _swr_refresh_in_flight = False
        _swr_work_end()

    def _refresh() -> None:
        try:
            _scan_and_publish()
        finally:
            _finish()

    if loop is None or loop.is_closed():
        threading.Thread(
            target=_refresh,
            name="plugin-cache-refresh",
            daemon=True,
        ).start()
        return True

    try:
        task = loop.run_in_executor(None, _refresh)
    except BaseException:
        _finish()
        raise
    # Keep a reference so the task is not garbage-collected mid-scan.
    _SWR_REFRESH_TASKS.add(task)
    task.add_done_callback(_SWR_REFRESH_TASKS.discard)
    return True


_SWR_REFRESH_TASKS: set = set()
_swr_refresh_in_flight = False
_hook_manager_rebuild_in_flight = False
_swr_condition = threading.Condition()
_swr_active_count = 0


def plugin_skill_directories() -> Mapping[str, Path]:
    return dict(load_plugins().skill_directories)


def plugin_mcp_servers() -> Mapping[str, Mapping[str, Any]]:
    return dict(load_plugins().mcp_servers)


def plugin_instruction_resources() -> Mapping[str, Tuple[str, Path]]:
    """Expose declarative Agent/Prompt files through the host instruction registry."""

    loaded = load_plugins()
    out: Dict[str, Tuple[str, Path]] = {}
    out.update(
        {str(name): ("agent", Path(path)) for name, path in loaded.agent_directories.items()}
    )
    out.update(
        {str(name): ("prompt", Path(path)) for name, path in loaded.prompt_directories.items()}
    )
    return out


async def plugin_tool_definitions() -> list[Dict[str, Any]]:
    """Describe tools registered by enabled Plugin API v1 runtimes."""

    loaded = load_plugins()
    registry = get_plugin_runtime_registry()
    definitions = await asyncio.to_thread(registry.tool_definitions, loaded.plugins)
    for error in registry.errors:
        logger.warning("Plugin runtime registration failed: %s", error)
    return definitions


def bundled_host_tool_definitions(
    *, session_meta: Optional[Mapping[str, Any]] = None,
    loaded_plugins: Optional[Tuple[Any, ...]] = None,
) -> list[Dict[str, Any]]:
    """Describe trusted bundled tools without exposing host trust to manifests."""

    from plugins.host import bundled_host_tool_definitions as describe

    return describe(load_plugins().plugins if loaded_plugins is None else loaded_plugins,
                    session_meta=session_meta)


def activate_bundled_provider_extensions(registry: Any) -> None:
    from plugins.host import activate_bundled_provider_extensions as activate

    activate(load_plugins().plugins, registry)


def activate_bundled_search_provider_extensions(registry: Any) -> None:
    from plugins.host import activate_bundled_provider_extensions as activate

    activate(
        load_plugins().plugins,
        registry,
        registration_method="register_search_providers",
    )


async def plugin_tool_contracts() -> Dict[str, Dict[str, Any]]:
    """Return host-only execution contracts for the current plugin catalog."""

    registry = get_plugin_runtime_registry()
    return await asyncio.to_thread(registry.current_tool_contracts)


async def invoke_plugin_tool(
    function_name: str,
    arguments: Optional[Mapping[str, Any]] = None,
    *,
    work_dir: str = "",
    require_worktree_isolation: bool = False,
    session_id: str = "",
    run_id: str = "",
    cancellation_id: str = "",
    should_cancel: Optional[Callable[[], bool]] = None,
    publish_event: Optional[Callable[[Mapping[str, Any]], Any]] = None,
) -> Any:
    """Invoke one code-plugin tool through its worker process."""

    loaded = load_plugins(force=True)
    registry = get_plugin_runtime_registry()
    call_arguments = dict(arguments or {})
    # Session identity is host-owned metadata, never a model-controlled tool
    # argument. Strip legacy/spoofed values and pass the trusted value through
    # the worker's separate invocation context.
    for reserved_name in (
        "_session_id",
        "session_id",
        "run_id",
        "plugin_id",
        "workspace_root",
        "plugin_data_dir",
        "plugin_cache_dir",
        "plugin_temp_dir",
        "cancellation_id",
    ):
        call_arguments.pop(reserved_name, None)
    contract = await asyncio.to_thread(
        registry.tool_contract,
        function_name,
        loaded.plugins,
    )
    plugin_id = str(contract.get("plugin_id") or "").strip()
    plugin_definition = next(
        (
            plugin
            for plugin in loaded.plugins
            if str(getattr(plugin, "plugin_id", "") or "") == plugin_id
        ),
        None,
    )

    def _owned_session_state() -> Dict[str, Any]:
        """Read only this plugin's namespaces for the trusted session."""

        if not session_id or not plugin_id:
            return {}
        try:
            from agent_harness import session_manager
            from runtime_v2.event_log import SessionEventLog
            from runtime_v2.projector import RuntimeProjector
            from runtime_v2.snapshot_store import SnapshotStore

            root = session_manager.repository.sessions_dir
            resolver = getattr(session_manager, "_resolve_session_path", None)
            # The JSON round trip below isolates just this plugin's state.
            snapshot = SnapshotStore(root, path_resolver=resolver).read_consistent_view(
                str(session_id),
                SessionEventLog(root, path_resolver=resolver),
                RuntimeProjector(),
            )
            extensions = snapshot.get("extensions") if isinstance(snapshot, Mapping) else None
            state = extensions.get(plugin_id) if isinstance(extensions, Mapping) else None
            if not isinstance(state, Mapping):
                return {}
            return json.loads(json.dumps(state, ensure_ascii=False, allow_nan=False))
        except Exception:
            logger.debug(
                "Plugin session-state context unavailable for %s/%s",
                plugin_id,
                session_id,
                exc_info=True,
            )
            return {}

    async def _apply_host_actions(value: Any) -> Any:
        if not isinstance(value, Mapping) or "_host_actions" not in value:
            return value
        if plugin_definition is None:
            raise ValueError("Plugin host action owner could not be resolved")
        from plugin_host_services import execute_host_actions

        clean = dict(value)
        actions = clean.pop("_host_actions", None)
        results = await asyncio.to_thread(execute_host_actions,
            plugin_definition,
            actions,
            trusted_session_id=str(session_id or "").strip(),
            trusted_run_id=str(run_id or "").strip(),
        )
        if results:
            clean["_host_action_results"] = results
        if publish_event is not None:
            for item in results:
                service = str(item.get("service") or "")
                event_state = item.get("state")
                if not isinstance(event_state, Mapping):
                    continue
                if service == "session_events.append":
                    event = {
                        "type": "extension_event",
                        "plugin_id": str(event_state.get("plugin_id") or plugin_id),
                        "event_name": str(event_state.get("event_name") or ""),
                        "data": event_state.get("data"),
                        "created_at": event_state.get("timestamp"),
                        "runtime_seq": event_state.get("seq"),
                        "_runtime_v2_committed": True,
                    }
                elif service in {
                    "session_state.compare_and_set",
                    "session_state.set_latest",
                    "session_state.patch",
                }:
                    event = {
                        "type": "extension_state_changed",
                        "plugin_id": str(item.get("plugin_id") or plugin_id),
                        "namespace": str(item.get("namespace") or "default"),
                        "revision": int(event_state.get("revision") or 0),
                        "_runtime_v2_committed": True,
                    }
                else:
                    continue
                try:
                    pending = publish_event(event)
                    if asyncio.iscoroutine(pending):
                        await pending
                except Exception:
                    logger.warning(
                        "Plugin extension event live publication failed for %s",
                        plugin_id,
                        exc_info=True,
                    )
        return clean
    if require_worktree_isolation:
        if not contract.get("declared") or not contract.get("effect"):
            raise ValueError(
                f"Plugin tool {function_name!r} is blocked in a managed worktree "
                "because it does not declare an effect/resource isolation contract."
            )
        effect = str(contract.get("effect") or "")
        if effect == "workspace_write":
            if not contract.get("worktree_compatible"):
                raise ValueError(
                    f"Plugin tool {function_name!r} declares workspace writes but "
                    "does not declare worktree compatibility."
                )
            root_argument = str(contract.get("workspace_root_argument") or "")
            if not root_argument:
                raise ValueError(
                    f"Plugin tool {function_name!r} requires a "
                    "workspace_root_argument for worktree isolation."
                )
            call_arguments[root_argument] = str(Path(work_dir).resolve())
        elif effect not in {"read", "external_write"}:
            raise ValueError(
                f"Plugin tool {function_name!r} has unsupported effect "
                f"{effect!r} for worktree isolation."
            )
    if work_dir and contract.get("declared"):
        root = Path(work_dir).resolve()
        root_argument = str(contract.get("workspace_root_argument") or "")
        if root_argument:
            call_arguments[root_argument] = str(root)
        for argument_name in contract.get("path_arguments") or []:
            raw_path = str(call_arguments.get(argument_name) or "").strip()
            if not raw_path:
                continue
            from security.policy import canonical_path
            candidate = canonical_path(raw_path, root)
            if require_worktree_isolation:
                try:
                    candidate.relative_to(root)
                except ValueError as exc:
                    raise ValueError(
                        f"Plugin argument {argument_name!r} escapes the managed worktree."
                    ) from exc
            call_arguments[argument_name] = str(candidate)
    trusted_context = {
        "session_id": str(session_id or ""),
        "run_id": str(run_id or ""),
        "workspace_root": str(work_dir or ""),
        "cancellation_id": str(cancellation_id or ""),
        "session_state": await asyncio.to_thread(_owned_session_state),
    }
    result = await asyncio.to_thread(
        registry.invoke,
        function_name,
        call_arguments,
        loaded.plugins,
        context=trusted_context,
    )
    spec = parse_deferred_result(result)
    if spec is None:
        return await _apply_host_actions(result)

    # The opaque token is bound to this exact tool call and trusted context.
    # A poll response may tune the next interval but cannot rotate the token or
    # extend the original deadline indefinitely.
    opaque_token = spec.token
    remaining_lifetime = max(
        0.0,
        min(spec.timeout_seconds, spec.expires_at - time.time()),
    )
    deadline = time.monotonic() + remaining_lifetime
    latest = result

    async def _cancel(reason: str) -> Any:
        try:
            cancelled = await asyncio.to_thread(
                registry.cancel_deferred,
                function_name,
                opaque_token,
                reason,
                loaded.plugins,
                context=trusted_context,
            )
        except Exception:
            logger.warning(
                "Deferred plugin cleanup failed for %s",
                function_name,
                exc_info=True,
            )
            cancelled = None
        if cancelled is not None:
            return await _apply_host_actions(strip_deferred_result(cancelled))
        fallback = strip_deferred_result(latest)
        if isinstance(fallback, Mapping):
            fallback = dict(fallback)
            # Pending host actions are not implicitly authorized by a timeout
            # fallback. A plugin must return them explicitly from its cancel
            # handler if cancellation itself requires a host-side action.
            fallback.pop("_host_actions", None)
            fallback["wait_for_opponent"] = False
            fallback["timeout" if reason == "timeout" else "cancelled"] = True
            fallback.setdefault(
                "msg",
                "Deferred plugin result timed out."
                if reason == "timeout"
                else "Deferred plugin result was cancelled.",
            )
            return fallback
        return {
            "ok": False,
            "timeout" if reason == "timeout" else "cancelled": True,
        }

    try:
        while True:
            try:
                cancellation_requested = bool(should_cancel and should_cancel())
            except Exception:
                logger.debug("Deferred cancellation check failed", exc_info=True)
                cancellation_requested = False
            if cancellation_requested:
                return await _cancel("cancelled")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return await _cancel("timeout")
            wait_seconds = min(spec.poll_after_ms / 1000.0, remaining)
            # Keep cancellation responsive even when a plugin chooses a long
            # polling interval.
            waited = 0.0
            while waited < wait_seconds:
                interval = min(0.25, wait_seconds - waited)
                await asyncio.sleep(interval)
                waited += interval
                try:
                    if should_cancel and should_cancel():
                        return await _cancel("cancelled")
                except Exception:
                    logger.debug("Deferred cancellation check failed", exc_info=True)

            if time.monotonic() >= deadline:
                return await _cancel("timeout")

            try:
                latest = await asyncio.to_thread(
                    registry.poll_deferred,
                    function_name,
                    opaque_token,
                    loaded.plugins,
                    context=trusted_context,
                )
            except DeferredTokenExpiredError:
                # The plugin's lease can expire while a poll is crossing the
                # worker boundary, even though this loop began before its
                # deadline. Treat that race as a timeout and still run the
                # plugin's cleanup handler (which is allowed to see expired
                # leases), instead of leaking an unhandled runtime error.
                return await _cancel("timeout")
            next_spec = parse_deferred_result(latest)
            if next_spec is None:
                return await _apply_host_actions(strip_deferred_result(latest))
            if next_spec.token != opaque_token:
                await _cancel("protocol_error")
                raise ValueError("Deferred plugin result attempted to rotate its token")
            spec = next_spec
    except asyncio.CancelledError:
        await _cancel("cancelled")
        raise


def get_plugin_tool_contract(function_name: str) -> Dict[str, Any]:
    loaded = load_plugins()
    return get_plugin_runtime_registry().tool_contract(
        function_name,
        loaded.plugins,
    )


def plugin_runtime_errors() -> tuple[str, ...]:
    return get_plugin_runtime_registry().errors


async def start_plugin_background_services(*, loaded: PluginLoadResult | None = None) -> list[Dict[str, Any]]:
    """Start manifest-declared services by activating their isolated workers."""

    if loaded is None:
        loaded = await asyncio.to_thread(load_plugins, force=True)
    return await asyncio.to_thread(
        get_plugin_runtime_registry().background_status,
        loaded.plugins,
    )


async def stop_plugin_runtime() -> None:
    """Stop workers, deferred leases, Web handlers, and background services."""

    from plugin_host_services import release_all_plugin_leases

    await asyncio.to_thread(release_all_plugin_leases)
    await asyncio.to_thread(
        get_plugin_runtime_registry().close,
        preserve_deferred=True,
    )


def _plugin_command_catalog(
    loaded: PluginLoadResult,
    runtime_rows: Optional[list[Dict[str, Any]]] = None,
) -> list[Dict[str, Any]]:
    rows = []
    signatures = {
        plugin.plugin_id: plugin.content_signature for plugin in loaded.plugins
    }
    for command in loaded.command_definitions.values():
        rows.append(
            {
                "plugin_id": command.plugin_id,
                "plugin_signature": signatures.get(command.plugin_id, ""),
                "name": command.name,
                "qualified_name": command.qualified_name,
                "description": command.description,
                "usage": command.usage,
                "kind": "declarative",
                "source_path": str(command.source_path) if command.source_path else None,
            }
        )
    if runtime_rows is None:
        runtime_rows = get_plugin_runtime_registry().command_descriptions(loaded.plugins)
    rows.extend({**row, "kind": "runtime"} for row in runtime_rows)
    return sorted(
        rows,
        key=lambda row: (
            str(row.get("qualified_name") or ""),
            str(row.get("kind") or ""),
        ),
    )


def _expand_declarative_command(template: str, arguments: str) -> str:
    expanded = str(template)
    raw_arguments = str(arguments or "")
    had_placeholder = "$ARGUMENTS" in expanded or "{{arguments}}" in expanded
    expanded = expanded.replace("$ARGUMENTS", raw_arguments)
    expanded = expanded.replace("{{arguments}}", raw_arguments)
    try:
        positional = shlex.split(raw_arguments, posix=os.name != "nt")
    except ValueError:
        positional = raw_arguments.split()
    for index in range(9, 0, -1):
        placeholder = f"${index}"
        if placeholder in expanded:
            had_placeholder = True
            value = positional[index - 1] if index <= len(positional) else ""
            expanded = expanded.replace(placeholder, value)
    if raw_arguments.strip() and not had_placeholder:
        expanded = f"{expanded.rstrip()}\n\nArguments: {raw_arguments.strip()}"
    return expanded


async def dispatch_plugin_command(
    user_input: str,
    context: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Expand a registered slash command into a prompt and optional context."""

    text = str(user_input or "")
    if not text.startswith("/") or text.startswith("//"):
        return {"matched": False}
    token, separator, arguments = text[1:].partition(" ")
    requested = token.strip()
    if not requested:
        return {"matched": False}

    loaded = load_plugins(force=True)
    registry = get_plugin_runtime_registry()
    runtime_rows = await asyncio.to_thread(
        registry.command_descriptions,
        loaded.plugins,
    )
    rows = _plugin_command_catalog(loaded, runtime_rows)
    local_counts: Dict[str, int] = {}
    for row in rows:
        local_name = str(row.get("name") or "")
        local_counts[local_name] = local_counts.get(local_name, 0) + 1
    matches = {
        str(row.get("qualified_name") or ""): row
        for row in rows
    }
    for row in rows:
        local_name = str(row.get("name") or "")
        if local_counts.get(local_name) == 1:
            matches.setdefault(local_name, row)
    selected = matches.get(requested)
    if selected is None:
        return {"matched": False}

    command_arguments = arguments if separator else ""
    if selected.get("kind") == "declarative":
        command = loaded.command_definitions.get(
            str(selected.get("qualified_name") or "")
        )
        if command is None:
            raise ValueError("Declarative plugin command changed before invocation")
        result = _expand_declarative_command(command.template, command_arguments)
    else:
        result = await asyncio.to_thread(
            registry.invoke_command,
            str(selected.get("plugin_id") or ""),
            str(selected.get("plugin_signature") or ""),
            str(selected.get("name") or ""),
            command_arguments,
            dict(context or {}),
            loaded.plugins,
        )
    if isinstance(result, str):
        prompt = result
        additional_context = ""
    elif isinstance(result, Mapping):
        prompt = result.get("prompt", result.get("user_input"))
        additional_context = str(result.get("additional_context") or "")
    else:
        raise ValueError("Plugin command must return a string or JSON object")
    if prompt is None or not str(prompt).strip():
        raise ValueError("Plugin command returned an empty prompt")
    return {
        "matched": True,
        "plugin_id": str(selected.get("plugin_id") or ""),
        "name": str(selected.get("name") or ""),
        "qualified_name": str(selected.get("qualified_name") or ""),
        "prompt": str(prompt),
        "additional_context": additional_context,
    }


def plugin_registry_signature() -> str:
    loaded = load_plugins()
    # This synchronous pass needs a consistent view. Recreate the reader on
    # every signature check so the next call sees state and environment edits.
    if loaded.plugins:
        manager = plugin_manager()
        factory = getattr(manager, "catalog_enablement_reader", None)
        enabled = factory() if factory else manager.is_enabled
    rows = [
        (
            plugin.plugin_id,
            plugin.content_signature,
            enabled(plugin.plugin_id),
        )
        for plugin in loaded.plugins
    ]
    return json.dumps(
        {
            "enabled": loaded.globally_enabled,
            "plugins": rows,
            "errors": list(loaded.errors),
        },
        sort_keys=True,
        ensure_ascii=True,
    )


def extension_catalog_generation() -> int:
    """Return the revision bumped by supported plugin mutation paths."""
    with _lock:
        return int(_extension_catalog_generation)


def _bump_extension_catalog_generation() -> None:
    global _extension_catalog_generation
    _extension_catalog_generation += 1


def _plugin_hook_sources(loaded: PluginLoadResult) -> tuple[HookSource, ...]:
    roots = {plugin.plugin_id: plugin.root for plugin in loaded.plugins}
    out = []
    for resource in loaded.hook_sources:
        root = roots.get(resource.plugin_id, resource.path.parent)
        out.append(
            HookSource(
                source_id=f"plugin:{resource.plugin_id}:{resource.local_name}",
                root=Path(root).resolve(),
                config_path=Path(resource.path).resolve(),
                plugin_id=resource.plugin_id,
            )
        )
    return tuple(out)


def _path_signature(path: Path) -> str:
    try:
        stat = path.stat()
        return f"{path}:{stat.st_mtime_ns}:{stat.st_size}"
    except OSError:
        return f"{path}:missing"


def _hook_signature(
    loaded: PluginLoadResult,
    runtime_definitions: tuple[Any, ...] = (),
) -> str:
    hook_rows = [
        (resource.plugin_id, str(resource.path), _path_signature(Path(resource.path)))
        for resource in loaded.hook_sources
    ]
    return json.dumps(
        {
            "hooks_enabled": hooks_enabled(),
            "plugins_enabled": plugins_enabled(),
            "project": _path_signature(hooks_config_path()),
            "plugin_hooks": hook_rows,
            "runtime_hooks": [
                (
                    item.plugin_id,
                    item.plugin_signature,
                    item.event,
                    item.id,
                    item.matcher,
                    item.priority,
                    item.failure_policy,
                    item.command.timeout_seconds,
                )
                for item in runtime_definitions
            ],
        },
        sort_keys=True,
    )


@local_timed("hook_runtime_definitions_worker")
def _runtime_hook_definitions(loaded: PluginLoadResult) -> tuple[Any, ...]:
    try:
        from plugins.host_hooks import runtime_hook_definitions
    except ImportError:  # pragma: no cover - package import style
        from .plugins.host_hooks import runtime_hook_definitions

    return runtime_hook_definitions(
        get_plugin_runtime_registry(),
        tuple(loaded.plugins),
    )


def _dispatch_hook_definitions(loaded: PluginLoadResult) -> tuple[Any, ...]:
    if not loaded.plugins:
        return _runtime_hook_definitions(loaded)
    return get_plugin_runtime_registry().hook_definitions_for_dispatch(
        loaded.plugins, lambda: _runtime_hook_definitions(loaded),
    )


def hook_manager_for_current_loop(
    *,
    force: bool = False,
    runtime_definitions: Optional[tuple[Any, ...]] = None,
    loaded: Optional[PluginLoadResult] = None,
) -> HookManager:
    """Return a manager whose asyncio locks belong to the current loop.

    Project and declarative config changes reuse the last manager during a
    background rebuild. Runtime hook changes apply immediately so a newly
    ready worker participates in the next event, and removed hooks stay out.
    """

    return _hook_manager_for_loop(
        asyncio.get_running_loop(), force=force,
        runtime_definitions=runtime_definitions, loaded=loaded,
    )


def _hook_manager_for_loop(
    loop: asyncio.AbstractEventLoop, *, force: bool = False,
    runtime_definitions: Optional[tuple[Any, ...]] = None,
    loaded: Optional[PluginLoadResult] = None,
) -> HookManager:
    """Prepare against the caller's loop; config I/O may run in a worker."""
    # dispatch_hook has already obtained this same catalog to derive runtime
    # hooks. Reuse it for the manager signature instead of resolving the plugin
    # manager and its directories a second time in the same dispatch.
    if loaded is None or force:
        loaded = load_plugins(force=force)
    if runtime_definitions is None:
        runtime_definitions = _runtime_hook_definitions(loaded) if force else _dispatch_hook_definitions(loaded)
    signature = _hook_signature(loaded, runtime_definitions)
    with _lock:
        cached = _hook_managers.get(loop)
        if (not force and cached is not None and cached[0] != signature
                and getattr(cached[1], "_runtime_definitions", ()) == runtime_definitions):
            # Stale-while-revalidate: serve the old manager, rebuild off path.
            _schedule_hook_manager_rebuild(loop, signature, loaded, runtime_definitions)
            return cached[1]
        if force or cached is None or cached[0] != signature:
            configured = str(os.getenv("HOOKS_PATH") or os.getenv("HOOKS_CONFIG_PATH") or "").strip()
            try:
                from plugins.host_hooks import PluginAwareHookExecutor
            except ImportError:  # pragma: no cover - package import style
                from .plugins.host_hooks import PluginAwareHookExecutor

            manager = HookManager(
                _project_root(),
                config_path=hooks_config_path() if configured else None,
                plugin_sources=_plugin_hook_sources(loaded) if plugins_enabled() else (),
                executor=PluginAwareHookExecutor(
                    _project_root(),
                    get_plugin_runtime_registry(),
                    lambda: tuple(load_plugins(force=True).plugins),
                ),
            )
            manager.extend_definitions(runtime_definitions)
            manager._runtime_definitions = runtime_definitions
            _hook_managers[loop] = (signature, manager)
            return manager
        return cached[1]


def _schedule_hook_manager_rebuild(
    loop: asyncio.AbstractEventLoop,
    signature: str,
    loaded: PluginLoadResult,
    runtime_definitions: tuple[Any, ...],
) -> None:
    """Rebuild this loop's hook manager off the critical path (deduplicated)."""

    try:
        on_owner_loop = asyncio.get_running_loop() is loop
    except RuntimeError:
        on_owner_loop = False
    if not on_owner_loop:
        # Preparation may now run in a thread. Task/future bookkeeping belongs
        # to the original loop, including the in-flight deduplication check.
        if not loop.is_closed():
            try:
                loop.call_soon_threadsafe(
                    _schedule_hook_manager_rebuild, loop, signature, loaded, runtime_definitions,
                )
            except RuntimeError:
                if not loop.is_closed():
                    raise
        return

    global _hook_manager_rebuild_in_flight
    if _hook_manager_rebuild_in_flight:
        return
    _hook_manager_rebuild_in_flight = True
    generation = _extension_catalog_generation
    _swr_work_begin()

    def _rebuild() -> None:
        global _hook_manager_rebuild_in_flight
        try:
            manager = _build_hook_manager(loaded, runtime_definitions)
            with _lock:
                if generation == _extension_catalog_generation:
                    _hook_managers[loop] = (signature, manager)
        except Exception:
            logger.warning("Background hook manager rebuild failed", exc_info=True)
        finally:
            _hook_manager_rebuild_in_flight = False
            _swr_work_end()

    task = loop.run_in_executor(None, _rebuild)
    _SWR_REFRESH_TASKS.add(task)
    task.add_done_callback(_SWR_REFRESH_TASKS.discard)


def _build_hook_manager(
    loaded: PluginLoadResult,
    runtime_definitions: tuple[Any, ...],
) -> HookManager:
    configured = str(os.getenv("HOOKS_PATH") or os.getenv("HOOKS_CONFIG_PATH") or "").strip()
    try:
        from plugins.host_hooks import PluginAwareHookExecutor
    except ImportError:  # pragma: no cover - package import style
        from .plugins.host_hooks import PluginAwareHookExecutor

    manager = HookManager(
        _project_root(),
        config_path=hooks_config_path() if configured else None,
        plugin_sources=_plugin_hook_sources(loaded) if plugins_enabled() else (),
        executor=PluginAwareHookExecutor(
            _project_root(),
            get_plugin_runtime_registry(),
            lambda: tuple(load_plugins(force=True).plugins),
        ),
    )
    manager.extend_definitions(runtime_definitions)
    manager._runtime_definitions = runtime_definitions
    return manager


def hook_snapshot() -> Dict[str, Any]:
    """Build a synchronous management snapshot without retaining loop locks."""

    loaded = load_plugins()
    configured = str(os.getenv("HOOKS_PATH") or os.getenv("HOOKS_CONFIG_PATH") or "").strip()
    runtime_definitions = _runtime_hook_definitions(loaded)
    try:
        from plugins.host_hooks import PluginAwareHookExecutor
    except ImportError:  # pragma: no cover - package import style
        from .plugins.host_hooks import PluginAwareHookExecutor

    manager = HookManager(
        _project_root(),
        config_path=hooks_config_path() if configured else None,
        plugin_sources=_plugin_hook_sources(loaded) if plugins_enabled() else (),
        executor=PluginAwareHookExecutor(
            _project_root(),
            get_plugin_runtime_registry(),
            lambda: tuple(load_plugins(force=True).plugins),
        ),
    )
    manager.extend_definitions(runtime_definitions)
    definitions = []
    for item in manager.definitions:
        definitions.append(
            {
                "id": item.id,
                "event": item.event,
                "matcher": item.matcher,
                "source_id": item.source_id,
                "plugin_id": item.plugin_id,
                "failure_policy": item.failure_policy,
                "priority": item.priority,
                "timeout_seconds": item.command.timeout_seconds,
                "handler_type": item.handler_type,
            }
        )
    return {
        "enabled": manager.enabled,
        "path": str(hooks_config_path()),
        "definitions": definitions,
        "errors": list(manager.config_errors),
        "loaded_sources": list(manager.loaded_sources),
    }


def _invalidate_workflow_callbacks_best_effort() -> None:
    try:
        from workflow_extensions import invalidate_bundled_workflow_callbacks

        invalidate_bundled_workflow_callbacks()
    except Exception:
        logger.debug("Workflow callback cache cleanup failed", exc_info=True)


def _invalidate_skills_cache_best_effort() -> None:
    try:
        from agent_tools import invalidate_skills_cache

        invalidate_skills_cache()
    except Exception:
        logger.debug("Unable to invalidate the skill cache", exc_info=True)


def publish_plugin_cache(manager: PluginManager, loaded: PluginLoadResult) -> None:
    """Publish a targeted reload snapshot into the hot-path plugin cache.

    Targeted single-plugin reloads invalidate catalog generations and caches
    for the target plugin without scanning unrelated plugins; publishing the
    updated snapshot keeps subsequent ``load_plugins()`` calls aligned with the
    targeted baseline instead of immediately dragging unrelated disk edits in.
    """

    global _plugin_cache
    cache_key = (
        id(manager),
        plugins_enabled(),
        tuple(str(path) for path in manager.discovery_dirs),
        str(manager.state.path),
    )
    with _lock:
        _plugin_cache = (time.monotonic(), cache_key, loaded)


def invalidate_extension_caches(
    *,
    plugin_id: str | None = None,
    for_reload: bool = False,
) -> None:
    global _plugin_cache
    with _lock:
        _plugin_cache = None
        _hook_managers.clear()
        _bump_extension_catalog_generation()
    # Background refreshes publish only into their original generation. A
    # targeted toggle must not wait up to 60 seconds for unrelated rebuilds.
    if plugin_id is None:
        _drain_background_refreshes()
    try:
        from plugin_host_services import (
            release_all_plugin_leases,
            release_plugin_leases,
            release_plugin_leases_for_reload,
        )

        if plugin_id is None:
            release_all_plugin_leases()
        elif for_reload:
            release_plugin_leases_for_reload(plugin_id)
        else:
            release_plugin_leases(plugin_id)
    except Exception:
        logger.debug("Plugin host-service lease cleanup failed", exc_info=True)
    _invalidate_workflow_callbacks_best_effort()
    registry = get_plugin_runtime_registry()
    if plugin_id is None:
        registry.invalidate()
    else:
        registry.invalidate(plugin_id=plugin_id)


def _drain_background_refreshes() -> None:
    """Block until in-flight SWR refresh/rebuild work settles (bounded).

    Uses a thread condition because invalidation may run on sync threads
    with no event loop, while the refreshes run on executor threads.
    """

    deadline = time.monotonic() + 60.0
    with _swr_condition:
        while _swr_active_count > 0:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("SWR background refresh drain timed out")
                return
            _swr_condition.wait(remaining)


def _swr_work_begin() -> None:
    global _swr_active_count
    with _swr_condition:
        _swr_active_count += 1


def _swr_work_end() -> None:
    global _swr_active_count
    with _swr_condition:
        _swr_active_count -= 1
        _swr_condition.notify_all()


def reload_extensions(*, release_disabled_leases: bool = False) -> PluginReloadResult:
    """Rediscover plugins and invalidate Hook/Skill/MCP integration caches."""

    global _plugin_cache
    try:
        from plugins.security import clear_signature_cache

        clear_signature_cache()
    except Exception:
        logger.debug("Plugin signature cache reset failed", exc_info=True)
    with _lock:
        manager = plugin_manager()
        result = manager.reload_changed()
        cache_key = (
            id(manager),
            plugins_enabled(),
            tuple(str(path) for path in manager.discovery_dirs),
            str(manager.state.path),
        )
        _plugin_cache = (time.monotonic(), cache_key, result.loaded)
        _hook_managers.clear()
        _bump_extension_catalog_generation()
    if release_disabled_leases:
        _drain_background_refreshes()
        try:
            from plugin_host_services import release_all_plugin_leases

            release_all_plugin_leases()
        except Exception:
            logger.debug("Plugin host-service lease cleanup failed", exc_info=True)
    get_plugin_runtime_registry().invalidate()
    _invalidate_workflow_callbacks_best_effort()
    _invalidate_skills_cache_best_effort()
    return result


def set_plugin_enabled(plugin_id: str, enabled: bool) -> Mapping[str, object]:
    from plugins import normalize_namespace

    plugin_id = normalize_namespace(plugin_id)
    state = plugin_manager().set_enabled(plugin_id, enabled)
    invalidate_extension_caches(plugin_id=plugin_id)
    _invalidate_skills_cache_best_effort()
    return state


def _discovered_plugin(plugin_id: str):
    try:
        from plugins import PluginValidationError, normalize_namespace
    except ImportError:  # pragma: no cover - package import style
        from .plugins import PluginValidationError, normalize_namespace

    namespace = normalize_namespace(plugin_id)
    plugin = next(
        (item for item in plugin_manager().discover() if item.plugin_id == namespace),
        None,
    )
    if plugin is None:
        raise PluginValidationError(f"Unknown plugin: {plugin_id}")
    return plugin


def plugin_settings_snapshot(plugin_id: str) -> Dict[str, Any]:
    """Return a secret-free, host-renderable settings view for one plugin."""

    try:
        from plugins import public_plugin_settings
    except ImportError:  # pragma: no cover - package import style
        from .plugins import public_plugin_settings

    plugin = _discovered_plugin(plugin_id)
    settings = public_plugin_settings(plugin)
    if settings is None:
        raise ValueError(f"Plugin {plugin.plugin_id!r} has no settings schema")
    return {"ok": True, "settings": settings}


def update_plugin_settings(plugin_id: str, changes: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate and atomically update non-secret plugin settings."""

    try:
        from plugins import PluginSettingsStore, public_plugin_settings
    except ImportError:  # pragma: no cover - package import style
        from .plugins import PluginSettingsStore, public_plugin_settings

    plugin = _discovered_plugin(plugin_id)
    store = PluginSettingsStore()
    store.update(plugin, changes)
    runtime = get_plugin_runtime_registry()
    # Settings are immutable per worker invocation. Restart workers so Web and
    # background capabilities also observe the new snapshot; deferred leases
    # remain bound and can resume against the replacement worker.
    runtime.invalidate(preserve_deferred=True)
    loaded = load_plugins(force=True)
    runtime.background_status(loaded.plugins)
    settings = public_plugin_settings(plugin, store=store)
    return {"ok": True, "settings": settings}


def install_plugin(
    source: str,
    *,
    replace: bool = False,
    ref: str = "",
    install_dependencies: bool = False,
) -> Dict[str, Any]:
    get_plugin_runtime_registry().invalidate()
    installer = _plugin_installer()
    result = installer.install(
        source,
        replace=replace,
        ref=ref,
        install_dependencies=install_dependencies,
    )
    reload_extensions(release_disabled_leases=True)
    return result


def uninstall_plugin(plugin_id: str) -> Dict[str, Any]:
    get_plugin_runtime_registry().invalidate()
    installer = _plugin_installer(plugin_id)
    result = installer.uninstall(plugin_id)
    reload_extensions(release_disabled_leases=True)
    return result


def install_plugin_dependencies(plugin_id: str) -> Dict[str, Any]:
    get_plugin_runtime_registry().invalidate()
    installer = _plugin_installer(plugin_id)
    result = installer.install_dependencies(plugin_id)
    invalidate_extension_caches()
    return result


def _runtime_v2_enabled() -> bool:
    return str(os.getenv("RUNTIME_VERSION", "2")).strip().lower() in {"2", "v2", "runtime_v2"}


def _history_ops(session_manager: Any):
    from runtime_v2 import runtime_v2_react_transaction_timeout_seconds
    from runtime_v2.history_ops import RuntimeHistoryOps

    return RuntimeHistoryOps(
        session_manager.sessions_dir,
        path_resolver=getattr(session_manager, "_resolve_session_path", None),
        transaction_timeout_seconds=runtime_v2_react_transaction_timeout_seconds(),
    )


def _audit_hook_result(
    session_manager: Any,
    session_id: str,
    run_id: str,
    result: HookDispatchResult,
) -> None:
    if not _runtime_v2_enabled() or not session_id or not result.enabled:
        return
    try:
        ops = _history_ops(session_manager)
        aggregate_id = f"dispatch:{result.event}"
        for item in result.results:
            event_type = "hook_finished"
            if item.outcome == "timed_out" or "timed out" in str(item.error).lower():
                event_type = "hook_timed_out"
            elif item.decision == "deny" or item.outcome == "blocked":
                event_type = "hook_blocked"
            elif not item.success:
                event_type = "hook_failed"
            ops.append_hook_event(
                session_id,
                event_type,
                {
                    "hook_id": item.hook_id,
                    "hook_event": item.event,
                    "plugin_id": item.plugin_id,
                    "source_id": item.source_id,
                    "success": item.success,
                    "outcome": item.outcome,
                    "decision": item.decision,
                    "reason": item.reason,
                    "error": item.error,
                    "duration_ms": item.duration_ms,
                    "exit_code": item.exit_code,
                    "failure_policy": item.failure_policy,
                },
                run_id=run_id or None,
            )
        if result.input_modified:
            ops.append_hook_event(
                session_id,
                "hook_input_modified",
                {
                    "hook_id": aggregate_id,
                    "hook_event": result.event,
                    "input_modified": True,
                },
                run_id=run_id or None,
            )
        ops.append_hook_event(
            session_id,
            "hook_finished",
            {
                "hook_id": aggregate_id,
                "hook_event": result.event,
                "status": "finished",
                "success": not result.blocked and not result.should_pause,
                "decision": result.decision,
                "duration_ms": result.duration_ms,
                "input_modified": result.input_modified,
            },
            run_id=run_id or None,
        )
    except Exception:
        logger.debug("Hook audit append failed", exc_info=True)


def _audit_hook_started(
    session_manager: Any,
    session_id: str,
    run_id: str,
    event: str,
) -> None:
    if not _runtime_v2_enabled() or not session_id or not hooks_enabled():
        return
    try:
        _history_ops(session_manager).append_hook_event(
            session_id,
            "hook_started",
            {
                "hook_id": f"dispatch:{event}",
                "hook_event": event,
                "status": "started",
            },
            run_id=run_id or None,
        )
    except Exception:
        logger.debug("Hook started audit append failed", exc_info=True)


def _audit_hook_dispatch_failure(
    session_manager: Any,
    session_id: str,
    run_id: str,
    event: str,
    error: str,
) -> None:
    if not _runtime_v2_enabled() or not session_id or not hooks_enabled():
        return
    try:
        _history_ops(session_manager).append_hook_event(
            session_id,
            "hook_failed",
            {
                "hook_id": f"dispatch:{event}",
                "hook_event": event,
                "status": "failed",
                "success": False,
                "error": str(error),
            },
            run_id=run_id or None,
        )
    except Exception:
        logger.debug("Hook failure audit append failed", exc_info=True)


async def warm_hook_pipeline() -> None:
    """Pre-build the plugin scan + hook manager off the message path.

    On a cold or recently-invalidated cache this costs seconds of disk
    work; doing it at startup (background) keeps the first user message
    from paying it inside its request.
    """
    await _prepare_hook_dispatch_async()


def _prepare_hook_dispatch(loop: asyncio.AbstractEventLoop):
    """One awaited worker for catalog, definitions and manager path/config I/O."""
    mark_local("hook_prepare_worker_entered")
    try:
        with local_step("hook_load_plugins"):
            loaded = load_plugins(refresh_loop=loop)
        loaded_at = time.perf_counter()
        with local_step("hook_runtime_definitions"):
            runtime_definitions = _dispatch_hook_definitions(loaded)
        definitions_at = time.perf_counter()
        with local_step("hook_manager"):
            manager = _hook_manager_for_loop(
                loop, runtime_definitions=runtime_definitions, loaded=loaded,
            )
        return manager, loaded_at, definitions_at, time.perf_counter()
    finally:
        mark_local("hook_prepare_worker_finished")


async def _prepare_hook_dispatch_async():
    loop = asyncio.get_running_loop()
    mark_local("hook_prepare_submitted")
    try:
        with local_step("hook_prepare_await"):
            return await asyncio.to_thread(_prepare_hook_dispatch, loop)
    finally:
        # This records resumption/cancellation on the owner loop. It is not a
        # claim that the worker future was ready at exactly the same instant.
        mark_local("hook_prepare_resumed")


async def dispatch_hook(
    event: str,
    payload: Optional[Mapping[str, Any]] = None,
    *,
    session_manager: Any = None,
    session_id: str = "",
    run_id: str = "",
    prepare_payload: Optional[Callable[[], Awaitable[Mapping[str, Any]]]] = None,
) -> HookDispatchResult:
    _t0 = time.perf_counter()
    manager, _t_loaded, _t_defs, _t_manager = await _prepare_hook_dispatch_async()
    event_hooks = tuple(manager.hooks_for(event) or ()) if manager.enabled else ()
    audit_enabled = bool(manager.enabled and event_hooks)

    async def start_audit():
        await asyncio.to_thread(
            _audit_hook_started,
            session_manager,
            str(session_id or ""),
            str(run_id or ""),
            event,
        )

    if session_manager is not None and audit_enabled:
        await start_audit()
    try:
        with local_step("hook_execute"):
            if prepare_payload is None:
                result = await manager.dispatch(event, payload or {})
            else:
                async def prepare_for_execution():
                    nonlocal audit_enabled
                    # A definition may have been registered while queued
                    # for the event lock. Audit it before authorization.
                    if session_manager is not None and not audit_enabled:
                        await start_audit()
                        audit_enabled = True
                    return await prepare_payload()

                result = await manager.dispatch(event, payload or {}, prepare_payload=prepare_for_execution)
    except Exception as exc:
        if session_manager is not None and audit_enabled:
            await asyncio.to_thread(
                _audit_hook_dispatch_failure,
                session_manager,
                str(session_id or ""),
                str(run_id or ""),
                event,
                str(exc),
            )
        raise
    if session_manager is not None and audit_enabled:
        await asyncio.to_thread(
            _audit_hook_result,
            session_manager,
            str(session_id or ""),
            str(run_id or ""),
            result,
        )
    total_ms = int(max(0.0, (time.perf_counter() - _t0) * 1000))
    record = logger.info if total_ms >= 500 else logger.debug
    record(
        "hook_dispatch_timing event=%s total=%dms load_plugins=%dms "
        "runtime_defs=%dms manager=%dms hooks=%d session=%s run=%s",
        event,
        total_ms,
        int((_t_loaded - _t0) * 1000),
        int((_t_defs - _t_loaded) * 1000),
        int((_t_manager - _t_defs) * 1000),
        len(event_hooks),
        str(session_id or ""),
        str(run_id or ""),
    )
    return result


def audit_plugin_inventory(
    session_manager: Any,
    session_id: str,
    run_id: str = "",
    *,
    event_type: str = "plugin_state_changed",
    reuse_catalog: bool = False,
) -> None:
    if not _runtime_v2_enabled() or not session_id:
        return
    try:
        ops = _history_ops(session_manager)
        manager = plugin_manager()
        report = manager.last_discovery if reuse_catalog else manager.discover_report()
        loaded = manager.last_load if reuse_catalog else load_plugins(force=True)
        loaded_ids = {plugin.plugin_id for plugin in loaded.plugins}
        states = manager.state.read().get("plugins", {})
        snapshot = ops.snapshots.read(session_id)
        previous_plugins = snapshot.get("plugins") if isinstance(snapshot, dict) else {}
        if not isinstance(previous_plugins, dict):
            previous_plugins = {}
        seen_ids = set()
        for plugin in report.plugins:
            seen_ids.add(plugin.plugin_id)
            state = {
                "installed": True,
                "enabled": bool(states.get(plugin.plugin_id, {}).get("enabled", True)) and plugins_enabled(),
                "loaded": plugin.plugin_id in loaded_ids,
                "name": plugin.name,
                "version": plugin.version,
                "source_format": plugin.source_format,
                "compatibility": plugin.compatibility.status,
                "content_signature": plugin.content_signature,
            }
            previous = previous_plugins.get(plugin.plugin_id)
            previous = previous if isinstance(previous, dict) else {}
            tracked = {key: previous.get(key) for key in state}
            if tracked == state:
                continue
            actual_event_type = event_type
            if (
                event_type == "plugin_state_changed"
                and previous.get("content_signature")
                and previous.get("content_signature") != plugin.content_signature
            ):
                actual_event_type = "plugin_reloaded"
            ops.update_plugin_state(
                session_id,
                plugin.plugin_id,
                state,
                event_type=actual_event_type,
                run_id=run_id or None,
            )
        for removed_id in sorted(set(previous_plugins) - seen_ids):
            previous = previous_plugins.get(removed_id)
            if isinstance(previous, dict) and previous.get("installed") is False:
                continue
            ops.update_plugin_state(
                session_id,
                removed_id,
                {"installed": False, "enabled": False, "loaded": False},
                event_type=event_type,
                run_id=run_id or None,
            )
    except Exception:
        logger.debug("Plugin inventory audit failed", exc_info=True)


def extensions_snapshot() -> Dict[str, Any]:
    manager = plugin_manager()

    def stamp(path: Path) -> tuple:
        try:
            stat = path.stat()
            return (str(path), stat.st_mtime_ns, stat.st_size)
        except OSError:
            return (str(path), None, None)

    key = (id(manager), extension_catalog_generation(), plugins_enabled(), hooks_enabled(),
           stamp(Path(manager.state.path)), stamp(hooks_config_path()))
    return _management_snapshot_cache.get(key, _build_extensions_snapshot)


def plugin_catalog_snapshot(*, refresh_loop=None) -> Dict[str, Any]:
    """Display inventory and validated UI declarations without worker RPCs.

    Settings navigation must not wait for command discovery, an executing
    worker's registry lock, or Hook configuration. Execution still resolves
    current enablement and trust through its normal authoritative paths.
    """
    manager = plugin_manager()
    try:
        stat = manager.state.path.stat()
        state_stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        state_stamp = (None, None)
    key = (id(manager), extension_catalog_generation(), plugins_enabled(), state_stamp)
    return _plugin_catalog_snapshot_cache.get(
        key, lambda: _plugin_catalog_data(manager, load_plugins(refresh_loop=refresh_loop)))


def _plugin_catalog_data(manager, loaded) -> Dict[str, Any]:
    try:
        from plugins.ui import plugin_ui_contributions
        from plugins.web import bundled_setup_page
    except ImportError:  # pragma: no cover - package import style
        from .plugins.ui import plugin_ui_contributions
        from .plugins.web import bundled_setup_page

    # load_enabled already discovers all plugins, including disabled ones.
    with _lock:
        reuse_report = bool(_plugin_cache and _plugin_cache[1][0] == id(manager)
                            and _plugin_cache[2] is loaded and plugins_enabled())
    report = manager.last_discovery if reuse_report else manager.discover_report()
    loaded_ids = {plugin.plugin_id for plugin in loaded.plugins}
    plugin_rows = []
    ui_contributions = []
    for plugin in report.plugins:
        row = plugin.to_dict()
        bundled_system = _is_bundled_system_plugin(plugin)
        tier = plugin_tiers.tier_of(plugin.plugin_id)
        # 分级表是唯一口径：system 隐藏；未登记的老式内置插件沿用“隐藏”以保持兼容；
        # system-external / extension 一律可见（可在设置页开关）。
        hidden = bundled_system and tier in {"system", plugin_tiers.UNCLASSIFIED_TIER}
        row["tier"] = tier
        row["env_var"] = plugin_tiers.env_var_name(plugin.plugin_id)
        row["env_override"] = plugin_tiers.env_override(plugin.plugin_id)
        row["configured_enabled"] = manager.is_enabled(plugin.plugin_id)
        row["enabled"] = row["configured_enabled"] and plugins_enabled()
        row["loaded"] = plugin.plugin_id in loaded_ids
        row["ui"] = []
        if row["loaded"]:
            row["ui"] = list(plugin_ui_contributions(plugin))
            ui_contributions.extend(row["ui"])
        elif bundled_setup_page(plugin):
            row["ui"] = [item for item in plugin_ui_contributions(plugin)
                         if item.get("slot") == "settings.section" and item.get("target") in {"plugin-page", "renderer"}]
            ui_contributions.extend(row["ui"])
        elif hidden:
            # Trusted settings remain available so a disabled bundled capability can be enabled again.
            row["ui"] = [item for item in plugin_ui_contributions(plugin)
                         if item.get("slot") == "settings.section" and item.get("target") == "renderer"]
            ui_contributions.extend(row["ui"])
        if not hidden:
            plugin_rows.append(row)
    ui_contributions.sort(
        key=lambda item: (
            0 if item.get("slot") == "navigation" else 100,
            int(item.get("order") or 0),
            str(item.get("label") or item.get("title") or "").casefold(),
            str(item.get("plugin_id") or ""),
            str(item.get("id") or ""),
        )
    )
    return {
        "ok": True,
        "enabled": {"plugins": plugins_enabled()},
        "plugins": plugin_rows,
        "ui_contributions": ui_contributions,
        "plugin_errors": list(report.errors) + list(loaded.errors),
        "plugin_warnings": list(report.warnings) + list(loaded.warnings),
    }


def _build_extensions_snapshot() -> Dict[str, Any]:
    manager = plugin_manager()
    loaded = load_plugins()
    catalog = _plugin_catalog_data(manager, loaded)
    runtime_registry = get_plugin_runtime_registry()
    command_rows = _plugin_command_catalog(loaded, runtime_registry.command_descriptions(loaded.plugins))
    hook_data = hook_snapshot()
    return {
        **catalog,
        "enabled": {"hooks": hooks_enabled(), "plugins": plugins_enabled()},
        "paths": {
            "hooks": hook_data["path"],
            "plugins": [str(path.resolve()) for path in manager.discovery_dirs],
            "plugin_state": str(manager.state.path.resolve()),
        },
        "plugin_runtime_errors": list(plugin_runtime_errors()),
        "plugin_runtime": runtime_registry.snapshot(),
        "plugin_commands": command_rows,
        "hooks": hook_data["definitions"],
        "hook_errors": hook_data["errors"],
        "hook_sources": hook_data["loaded_sources"],
    }


def plugin_session_ui_snapshot(
    session_ids: list[str] | tuple[str, ...],
    *,
    snapshot_reader: Callable[[str], Mapping[str, Any]],
) -> Dict[str, Any]:
    """Return field-whitelisted UI projections for loaded plugin state."""

    try:
        from plugins.ui import project_plugin_session_ui
    except ImportError:  # pragma: no cover - package import style
        from .plugins.ui import project_plugin_session_ui

    loaded = load_plugins()
    return {
        "ok": True,
        "sessions": project_plugin_session_ui(
            loaded.plugins,
            session_ids,
            snapshot_reader,
        ),
    }


def plugin_session_action(plugin_id: str, action_id: str) -> Optional[Dict[str, Any]]:
    """Resolve one enabled manifest-declared session action."""

    try:
        from plugins.ui import plugin_session_action_definition
    except ImportError:  # pragma: no cover - package import style
        from .plugins.ui import plugin_session_action_definition

    loaded = load_plugins()
    return plugin_session_action_definition(loaded.plugins, plugin_id, action_id)
