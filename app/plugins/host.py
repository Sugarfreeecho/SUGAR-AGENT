"""Trusted in-process adapters for bundled workflow plugins.

Ordinary plugins always run out of process. A plugin physically shipped under
the repository's bundled ``plugins`` directory may additionally declare a
small host adapter for FastAPI routers and lifecycle callbacks that need core
service facades. The location check is host policy; a manifest alone cannot
grant this trust level.
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import asyncio
import hashlib
import importlib
import importlib.util
import inspect
import sys
import threading
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping, Sequence

from .models import PluginDefinition
from .security import PluginSecurityError, is_path_within


class _CrossLoopAsyncLock:
    """Process-wide async mutex safe across multiple event loops and threads."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locked = False
        self._waiters: deque[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = deque()

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        with self._guard:
            if not self._locked:
                self._locked = True
                return
            fut: asyncio.Future[None] = loop.create_future()
            self._waiters.append((loop, fut))
        try:
            await fut
        except BaseException:
            with self._guard:
                try:
                    self._waiters.remove((loop, fut))
                except ValueError:
                    pass
                handed_off = fut.done() and not fut.cancelled()
            if handed_off:
                self.release()
            raise

    def release(self) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        while True:
            with self._guard:
                if not self._waiters:
                    self._locked = False
                    return
                waiter_loop, fut = self._waiters.popleft()
            if waiter_loop.is_closed():
                continue
            if waiter_loop is running:
                if not fut.done():
                    fut.set_result(None)
                    return
                continue

            def _wake(target: asyncio.Future[None] = fut) -> None:
                if not target.done():
                    target.set_result(None)
                else:
                    self.release()

            try:
                waiter_loop.call_soon_threadsafe(_wake)
                return
            except RuntimeError:
                continue

    async def __aenter__(self) -> "_CrossLoopAsyncLock":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


_BUNDLED_ROOT = Path(__file__).resolve().parents[2] / "plugins"
_HOST_STATE_LOCK = threading.RLock()
_MODULES: dict[tuple[str, str], ModuleType] = {}
_MODULE_ROOTS: dict[str, Path] = {}
_INSTALLED: set[tuple[int, str, str]] = set()
_STARTED: list[tuple[PluginDefinition, ModuleType]] = []
_INSTALLED_ROUTES: dict[tuple[int, str], list[Any]] = {}
_LIFECYCLE_LOCK: Any = _CrossLoopAsyncLock()
_AVAILABILITY_SNAPSHOT: ContextVar[dict | None] = ContextVar("bundled_host_availability_snapshot", default=None)


@contextmanager
def bundled_host_availability_scope():
    """Use one live plugin-state read per catalog pass, never across requests."""
    token = _AVAILABILITY_SNAPSHOT.set({})
    try:
        yield
    finally:
        _AVAILABILITY_SNAPSHOT.reset(token)


def _trusted_host_root(plugin: PluginDefinition) -> Path:
    """Validate the physical boundary before every adapter lookup, even a hit."""
    if plugin.source_format != "native":
        raise ValueError("expected native plugin")
    snapshot = _AVAILABILITY_SNAPSHOT.get()
    bundled = snapshot.get("bundled_root") if snapshot is not None else None
    if bundled is None:
        bundled = _BUNDLED_ROOT.resolve(strict=True)
        if snapshot is not None:
            snapshot["bundled_root"] = bundled
    expected = _BUNDLED_ROOT / plugin.plugin_id
    root = plugin.root.resolve(strict=True)
    try:
        root.relative_to(bundled)
    except ValueError as exc:
        # On macOS a local release can pin the precise formerly bundled tree.
        # Do not derive host authority from the plugin's own manifest.
        from mac_profile import migrated_host
        if migrated_host(plugin.plugin_id, plugin.root):
            return root
        raise PluginSecurityError(
            f"Plugin {plugin.plugin_id!r} requested trusted_host outside the bundled root"
        ) from exc
    if not root.is_dir() or (
        str(plugin.root) != str(expected) and root != expected.resolve(strict=True)
    ):
        raise ValueError("unexpected host plugin location")
    return root


def is_bundled_trusted_host_plugin(plugin: PluginDefinition) -> bool:
    try:
        _trusted_host_root(plugin)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _host_entry(plugin: PluginDefinition) -> Path | None:
    manifest = getattr(plugin, "raw_manifest", None) or {}
    capabilities = manifest.get("capabilities") if isinstance(manifest, dict) else None
    raw = capabilities.get("trusted_host") if isinstance(capabilities, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    entry = str(raw.get("entry") or "").strip()
    if not entry:
        return None
    try:
        root = _trusted_host_root(plugin)
    except PluginSecurityError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise PluginSecurityError(
            f"Plugin {plugin.plugin_id!r} is not installed at "
            f"plugins/{plugin.plugin_id} under the bundled root"
        ) from exc
    candidate = (root / entry).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PluginSecurityError("trusted_host entry escapes the plugin root") from exc
    if candidate.suffix.lower() != ".py" or not candidate.is_file():
        raise PluginSecurityError("trusted_host entry must be an existing Python file")
    return candidate


def _module(plugin: PluginDefinition) -> ModuleType | None:
    entry = _host_entry(plugin)
    if entry is None:
        return None
    key = (plugin.plugin_id, plugin.content_signature)
    with _HOST_STATE_LOCK:
        cached = _MODULES.get(key)
        if cached is not None:
            return cached
        digest = hashlib.sha256(f"{entry}:{plugin.content_signature}".encode()).hexdigest()[:16]
        name = f"myagent_bundled_host_{digest}"
        # Give each adapter its own package namespace so implementation modules
        # can stay inside the plugin without adding its directory to sys.path.
        spec = importlib.util.spec_from_file_location(
            name, entry, submodule_search_locations=[str(entry.parent)]
        )
        if spec is None or spec.loader is None:
            raise PluginSecurityError(f"Cannot load trusted host entry: {entry}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            for module_name in list(sys.modules):
                if module_name == name or module_name.startswith(name + "."):
                    sys.modules.pop(module_name, None)
            raise
        _MODULES[key] = module
        try:
            _MODULE_ROOTS[plugin.plugin_id] = plugin.root.resolve()
        except OSError:
            _MODULE_ROOTS[plugin.plugin_id] = plugin.root
        return module


def bundled_host_plugin_enabled(plugin_id: str) -> bool:
    """Return live enablement for a bundled host extension."""

    try:
        from .manager import get_plugin_manager, plugins_enabled

        snapshot = _AVAILABILITY_SNAPSHOT.get()
        if snapshot is not None:
            if "plugins" not in snapshot:
                snapshot["enabled"] = plugins_enabled()
                snapshot["plugins"] = {}
            key = str(plugin_id or "")
            cached = snapshot["plugins"].get(key)
            if cached is None:
                # tier default + per-plugin environment override + persisted state
                try:
                    if "reader" not in snapshot:
                        manager = get_plugin_manager()
                        factory = getattr(manager, "catalog_enablement_reader", None)
                        snapshot["reader"] = factory() if factory else manager.is_enabled
                    cached = snapshot["reader"](key)
                except Exception:
                    # One failed read disables this plugin for this catalog
                    # pass; retry on the next pass or actual invocation.
                    cached = False
                snapshot["plugins"][key] = bool(cached)
            return bool(snapshot["enabled"] and cached)
        manager = get_plugin_manager()
        return bool(plugins_enabled() and manager.is_enabled(str(plugin_id or "")))
    except Exception:
        return False


def bundled_host_tool_definitions(
    plugins: Sequence[PluginDefinition],
    *,
    session_meta: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Activate and describe tools owned by enabled bundled extensions.

    The callable is accepted only from a physically bundled, host-validated
    module. Ordinary manifests cannot register in-process invokers.
    """

    rows: list[dict[str, Any]] = []
    context = {
        "is_enabled": bundled_host_plugin_enabled,
        "session_meta": dict(session_meta or {}),
    }
    for plugin in plugins:
        module = _module(plugin)
        describe = getattr(module, "tool_definitions", None) if module is not None else None
        if not callable(describe):
            continue
        definitions = describe(dict(context), plugin)
        if not isinstance(definitions, (list, tuple)):
            raise PluginSecurityError("trusted host tool_definitions must return a list")
        for definition in definitions:
            if not isinstance(definition, Mapping):
                raise PluginSecurityError("trusted host tool definition must be an object")
            rows.append(dict(definition))
    return rows


def activate_bundled_provider_extensions(
    plugins: Sequence[PluginDefinition],
    registry: Any,
    *,
    registration_method: str = "register_providers",
) -> None:
    """Let only physically bundled host adapters register hot-path providers."""

    method = str(registration_method or "").strip()
    if method not in {"register_providers", "register_search_providers"}:
        raise PluginSecurityError("unsupported bundled provider registration method")
    for plugin in plugins:
        module = _module(plugin)
        register = getattr(module, method, None) if module is not None else None
        if callable(register):
            register(registry, plugin)


def install_bundled_host_extensions(
    app: Any,
    plugins: Sequence[PluginDefinition],
    context: Mapping[str, Any],
) -> None:
    """Install enabled bundled routers before the ASGI app starts."""

    with _HOST_STATE_LOCK:
        for plugin in plugins:
            module = _module(plugin)
            install = getattr(module, "install", None) if module is not None else None
            key = (id(app), plugin.plugin_id, plugin.content_signature)
            if callable(install) and key not in _INSTALLED:
                import plugin_bus

                plugin_bus.note_plugin(plugin.plugin_id, plugin.permissions)
                _drop_installed_routes(app, plugin.plugin_id)
                routes = getattr(app, "routes", None)
                before_ids = {id(route) for route in routes} if routes is not None else set()
                install(app, dict(context), plugin)
                if routes is not None:
                    _INSTALLED_ROUTES[(id(app), plugin.plugin_id)] = [
                        route for route in app.routes if id(route) not in before_ids
                    ]
                if hasattr(app, "openapi_schema"):
                    app.openapi_schema = None
                _INSTALLED.add(key)


async def start_bundled_host_extensions(
    plugins: Sequence[PluginDefinition],
    context: Mapping[str, Any],
) -> None:
    """Reconcile changed extensions without interrupting unchanged services."""

    async with _LIFECYCLE_LOCK:
        desired = []
        for plugin in plugins:
            module = _module(plugin)
            if callable(getattr(module, "start", None)):
                desired.append((plugin, module))
        desired_keys = {(plugin.plugin_id, plugin.content_signature) for plugin, _ in desired}
        desired_ids = {plugin.plugin_id for plugin, _ in desired}
        for plugin, module in reversed(_STARTED):
            if (plugin.plugin_id, plugin.content_signature) not in desired_keys:
                # Replacing an enabled plugin with a new signature is a hot
                # upgrade rather than a disable: keep its source and operations
                # intact while recycling monitors and work-pool tasks.
                await _stop_bundled_host_extension(
                    plugin,
                    module,
                    context,
                    release_leases=plugin.plugin_id not in desired_ids,
                )
        started_keys = {(plugin.plugin_id, plugin.content_signature) for plugin, _ in _STARTED}
        for plugin, module in desired:
            key = (plugin.plugin_id, plugin.content_signature)
            if key in started_keys:
                continue
            import plugin_bus

            plugin_bus.note_plugin(plugin.plugin_id, plugin.permissions)
            value = module.start(dict(context), plugin)
            if inspect.isawaitable(value):
                await value
            # Track each successful start immediately so a later failure does
            # not orphan services or start them twice on the next refresh.
            _STARTED.append((plugin, module))
            started_keys.add(key)


async def _stop_bundled_host_extension(
    plugin,
    module,
    context,
    *,
    release_leases: bool = True,
) -> None:
    from session_control.integration import application
    control = application()
    if control is not None and control.service.manager is context.get("session_manager") and not control.service.closing:
        if release_leases:
            from plugin_host_services import release_plugin_leases
            release_plugin_leases(plugin.plugin_id)
        else:
            from plugin_host_services import release_plugin_leases_for_reload
            release_plugin_leases_for_reload(plugin.plugin_id)
    stop = getattr(module, "stop", None)
    if callable(stop):
        value = stop(dict(context), plugin)
        if inspect.isawaitable(value):
            await value
    _STARTED.remove((plugin, module))


async def stop_bundled_host_extension(
    plugin_id: str,
    context: Mapping[str, Any],
    *,
    release_leases: bool = True,
) -> None:
    """Stop one plugin's host adapter even if its signature did not change."""

    async with _LIFECYCLE_LOCK:
        for plugin, module in reversed(list(_STARTED)):
            if plugin.plugin_id == plugin_id:
                await _stop_bundled_host_extension(
                    plugin,
                    module,
                    context,
                    release_leases=release_leases,
                )


def _module_loaded_from_root(module: Any, root: Path) -> bool:
    """Return whether ``module`` came from files physically inside ``root``.

    Synthetic in-memory state holders (such as ``sugarstate`` with no
    ``__file__`` or ``__path__``) return False so intentional cross-reload
    state drawers remain intact while edited Python source modules reload.
    """

    candidates: list[str] = []
    mod_file = getattr(module, "__file__", None)
    if isinstance(mod_file, str) and mod_file:
        candidates.append(mod_file)
    mod_path = getattr(module, "__path__", None)
    if mod_path is not None:
        try:
            for item in mod_path:
                if isinstance(item, str) and item:
                    candidates.append(item)
        except TypeError:
            pass
    for raw in candidates:
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if is_path_within(resolved, root):
            return True
    return False


def forget_bundled_host_extension(
    plugin_id: str,
    *,
    plugin_root: Path | None = None,
) -> None:
    """Drop cached adapter modules and plugin-owned Python submodules."""

    with _HOST_STATE_LOCK:
        for key in [k for k in _MODULES if k[0] == plugin_id]:
            module = _MODULES.pop(key, None)
            name = getattr(module, "__name__", "")
            if name:
                sys.modules.pop(name, None)
                for child in [n for n in list(sys.modules) if n.startswith(name + ".")]:
                    sys.modules.pop(child, None)
        recorded_root = _MODULE_ROOTS.pop(plugin_id, None)
        target_root = plugin_root if plugin_root is not None else recorded_root
        if target_root is not None:
            try:
                resolved_root = Path(target_root).resolve()
            except OSError:
                resolved_root = None
            if resolved_root is not None:
                for mod_name, mod in list(sys.modules.items()):
                    if mod is not None and _module_loaded_from_root(mod, resolved_root):
                        sys.modules.pop(mod_name, None)
        importlib.invalidate_caches()


def forget_bundled_host_install(plugin_id: str) -> None:
    """Allow install() to run again for one plugin after a forced reload."""

    with _HOST_STATE_LOCK:
        for key in [k for k in _INSTALLED if k[1] == plugin_id]:
            _INSTALLED.discard(key)


def _drop_installed_routes(app: Any, plugin_id: str) -> bool:
    """Remove routes a previous install() added, so re-install replaces instead of stacking."""

    with _HOST_STATE_LOCK:
        routes = _INSTALLED_ROUTES.pop((id(app), plugin_id), [])
        if not routes:
            return False
        app_routes = getattr(app, "routes", None)
        if app_routes is not None:
            try:
                app_routes[:] = [route for route in app_routes if route not in routes]
            except Exception:
                for route in routes:
                    try:
                        app_routes.remove(route)
                    except ValueError:
                        pass
        if hasattr(app, "openapi_schema"):
            app.openapi_schema = None
        return True


def drop_bundled_host_routes(app: Any, plugin_id: str) -> bool:
    """Public helper to remove previously installed routes for ``plugin_id``."""

    return _drop_installed_routes(app, plugin_id)


async def stop_bundled_host_extensions(context: Mapping[str, Any]) -> None:
    async with _LIFECYCLE_LOCK:
        for plugin, module in reversed(_STARTED):
            await _stop_bundled_host_extension(plugin, module, context)


__all__ = [
    "is_bundled_trusted_host_plugin",
    "install_bundled_host_extensions",
    "bundled_host_plugin_enabled",
    "bundled_host_tool_definitions",
    "activate_bundled_provider_extensions",
    "start_bundled_host_extensions",
    "stop_bundled_host_extension",
    "stop_bundled_host_extensions",
    "forget_bundled_host_extension",
    "forget_bundled_host_install",
    "drop_bundled_host_routes",
]
