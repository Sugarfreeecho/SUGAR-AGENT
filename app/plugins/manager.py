"""Lifecycle manager for discovered plugin packages."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import stat
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional
from config_paths import config_path
from agent_local_timing import local_step

from .loader import (
    HERMES_MANIFEST_NAMES,
    MANIFEST_MARKERS,
    OPENCODE_MANIFEST_NAME,
    _manifest_candidates,
    discover_plugins,
    load_plugin,
    path_resources,
    skill_resources,
)
from . import tiers
from .models import (
    PluginChangeSet,
    PluginDefinition,
    PluginDiscoveryResult,
    PluginLoadResult,
    PluginReloadResult,
    PluginResource,
)
from .security import (
    PluginError,
    PluginSecurityError,
    PluginValidationError,
    clear_signature_cache,
    error_matches_plugin,
    iter_safe_plugin_files,
    normalize_namespace,
    safe_plugin_path,
)
from .state import PluginStateStore


logger = logging.getLogger(__name__)
_FALSE_VALUES = {"0", "false", "no", "off"}
_plugin_migration_lock = threading.Lock()


def _migrate_legacy_path(new: Path, legacy: Path) -> Path:
    """Move a legacy ``.myagent`` state path to ``.config`` once."""
    if not legacy.exists():
        return new
    # Migration may move data. Serialize only this rare side effect, with a
    # second check for another caller that completed it while we waited.
    with _plugin_migration_lock:
        if legacy.exists() and not new.exists():
            try:
                new.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(legacy), str(new))
                logger.info("Migrated %s -> %s", legacy, new)
            except OSError:
                logger.warning(
                    "Could not migrate %s to %s; keeping the legacy path",
                    legacy,
                    new,
                    exc_info=True,
                )
                return legacy
    return new


def _user_data_root() -> Path:
    """Single per-user data root shared by all SugarAgent state."""
    if os.name == "nt":
        return (
            Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
            / "SugarAgent"
        )
    return (
        Path(os.getenv("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
        / "sugaragent"
    )


def _user_plugins_dir() -> Path:
    target = _user_data_root() / "plugins"
    for legacy in (
        Path.home() / ".myagent" / "plugins",
        Path.home() / ".sugaragent" / "plugins",
    ):
        selected = _migrate_legacy_path(target, legacy)
        if selected != target:
            return selected
    return target


def plugins_enabled() -> bool:
    """Global feature switch.  Plugins are enabled by default."""

    return os.getenv("PLUGINS_ENABLED", "1").strip().lower() not in _FALSE_VALUES


def default_discovery_dirs() -> tuple[Path, ...]:
    """Resolve configurable project and user plugin search roots."""

    project_root = Path(__file__).resolve().parents[2]
    from mac_profile import DATA, PACKAGED, remap
    def resolve(raw: str) -> Path:
        value = Path(raw.strip()).expanduser()
        if PACKAGED and (value == Path("plugins") or value == project_root / "plugins"):
            return project_root / "plugins"
        if PACKAGED:
            return remap(value).resolve()
        return (value if value.is_absolute() else project_root / value).resolve()
    def expand(items):
        roots = []
        for item in items:
            roots.append(item)
            if PACKAGED and item == project_root / "plugins":
                roots.append(DATA / "plugins")
        return tuple(dict.fromkeys(roots))
    configured = os.getenv("PLUGINS_DIRS", "").strip()
    if configured:
        return expand(
            resolve(item)
            for item in configured.split(os.pathsep)
            if item.strip()
        )
    single = os.getenv("PLUGINS_DIR", "").strip()
    if single:
        return expand([resolve(single)])
    if PACKAGED:
        return (project_root / "plugins", DATA / "plugins", _user_plugins_dir())
    return (project_root / "plugins", _user_plugins_dir())


def default_state_path() -> Path:
    configured = os.getenv("PLUGINS_STATE_PATH", "").strip()
    if configured:
        path = Path(configured).expanduser()
        return (path if path.is_absolute() else Path(__file__).resolve().parents[2] / path).resolve()
    from mac_profile import DATA
    project_root = DATA
    return _migrate_legacy_path(
        config_path(project_root, "plugins-state.json"),
        project_root / ".myagent" / "plugins-state.json",
    )


class PluginManager:
    """Discovers, enables, merges, and hot-reloads plugin resources.

    This class remains discovery/state-only and never imports plugin code in
    the host process. Hook, MCP, and executable workers are separate runtime
    boundaries.
    """

    def __init__(
        self,
        discovery_dirs: Optional[Iterable[Path | str] | Path | str] = None,
        state_path: Optional[Path | str] = None,
        *,
        enabled: Optional[bool] = None,
    ):
        configured_dirs = default_discovery_dirs() if discovery_dirs is None else discovery_dirs
        if isinstance(configured_dirs, (str, Path)):
            configured_dirs = (configured_dirs,)
        self.discovery_dirs = tuple(Path(item).expanduser() for item in configured_dirs)
        self.state = PluginStateStore(default_state_path() if state_path is None else state_path)
        self._enabled_override = enabled
        self._lock = threading.RLock()
        self._loaded_signatures: Dict[str, str] = {}
        self._last_discovery = PluginDiscoveryResult()
        self._last_load = PluginLoadResult(globally_enabled=self._is_globally_enabled())
        self._has_loaded = False

    def _is_globally_enabled(self) -> bool:
        return plugins_enabled() if self._enabled_override is None else bool(self._enabled_override)

    @property
    def globally_enabled(self) -> bool:
        return self._is_globally_enabled()

    @property
    def last_discovery(self) -> PluginDiscoveryResult:
        return self._last_discovery

    @property
    def last_load(self) -> PluginLoadResult:
        return self._last_load

    def discover_report(self) -> PluginDiscoveryResult:
        report = discover_plugins(self.discovery_dirs)
        self._last_discovery = report
        return report

    def discover(self) -> tuple[PluginDefinition, ...]:
        """Return valid discovered definitions; details stay in last_discovery."""

        return self.discover_report().plugins

    def loaded_signature(self, plugin_id: str) -> str:
        """Return the content signature recorded by the last load.

        ``discover()`` always reflects the current on-disk tree, so it cannot
        answer "what did we run before this reload". Callers that report
        changes use this recorded baseline instead.
        """

        with self._lock:
            return self._loaded_signatures.get(normalize_namespace(plugin_id), "")

    def plugin_root(self, plugin_id: str) -> Optional[Path]:
        """Return the known on-disk root directory for ``plugin_id``, if any."""

        namespace = normalize_namespace(plugin_id)
        with self._lock:
            return self._find_target_root(namespace)

    @staticmethod
    def _candidate_matches_namespace(candidate: Path, namespace: str) -> bool:
        """Identify whether ``candidate`` represents ``namespace`` without hashing its tree."""

        try:
            if normalize_namespace(candidate.name) == namespace:
                return True
        except PluginValidationError:
            pass
        json_manifests = [
            candidate / marker / "plugin.json" for marker, _ in MANIFEST_MARKERS
        ] + [candidate / OPENCODE_MANIFEST_NAME]
        for manifest_path in json_manifests:
            if not manifest_path.is_file():
                continue
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict):
                declared = raw.get("name") or raw.get("id")
                if declared:
                    try:
                        if normalize_namespace(declared) == namespace:
                            return True
                    except PluginValidationError:
                        pass
        for yaml_name in HERMES_MANIFEST_NAMES:
            yaml_path = candidate / yaml_name
            if not yaml_path.is_file():
                continue
            try:
                text = yaml_path.read_text(encoding="utf-8")
            except OSError:
                continue
            for match in re.finditer(
                r"^\s*(?:name|id)\s*:\s*['\"]?([^'\"#\r\n]+?)['\"]?\s*(?:#.*)?$",
                text,
                flags=re.MULTILINE,
            ):
                try:
                    if normalize_namespace(match.group(1)) == namespace:
                        return True
                except PluginValidationError:
                    pass
        return False

    def _find_target_root(self, namespace: str) -> Optional[Path]:
        for collection in (self._last_load.plugins, self._last_discovery.plugins):
            for plugin in collection:
                if plugin.plugin_id == namespace and plugin.root.exists():
                    return plugin.root
        seen: set[str] = set()
        for discovery_dir in self.discovery_dirs:
            for candidate in _manifest_candidates(Path(discovery_dir)):
                key = str(candidate).casefold()
                if key in seen:
                    continue
                seen.add(key)
                if self._candidate_matches_namespace(candidate, namespace):
                    return candidate
        return None

    def is_enabled(self, plugin_id: str) -> bool:
        namespace = normalize_namespace(plugin_id)
        override = tiers.env_override(namespace)
        if override is not None:
            return override
        return self.state.is_enabled(namespace, default=tiers.default_enabled(namespace))

    def catalog_enablement_reader(self):
        """One lazy, consistent state snapshot for a synchronous catalog pass."""
        entries = None

        def enabled(plugin_id: str) -> bool:
            nonlocal entries
            namespace = normalize_namespace(plugin_id)
            override = tiers.env_override(namespace)
            if override is not None:
                return override
            if entries is None:
                try:
                    entries = self.state.read()["plugins"]
                except Exception:
                    # Fail closed for the rest of this pass. Invocation and the
                    # next revision check both read the live state again.
                    entries = False
                    raise
            if entries is False:
                return False
            entry = entries.get(namespace)
            return bool(entry["enabled"]) if entry else tiers.default_enabled(namespace)

        return enabled

    def set_enabled(self, plugin_id: str, enabled: bool) -> Mapping[str, object]:
        namespace = normalize_namespace(plugin_id)
        known = {plugin.plugin_id for plugin in self.discover()}
        if namespace not in known:
            raise PluginValidationError(f"Unknown plugin: {plugin_id}")
        return self.state.set_enabled(namespace, enabled)

    def enable(self, plugin_id: str) -> Mapping[str, object]:
        return self.set_enabled(plugin_id, True)

    def disable(self, plugin_id: str) -> Mapping[str, object]:
        return self.set_enabled(plugin_id, False)

    enable_plugin = enable
    disable_plugin = disable
    set_plugin_enabled = set_enabled

    def _enabled_definitions(
        self, report: PluginDiscoveryResult
    ) -> tuple[list[PluginDefinition], list[str]]:
        enabled: List[PluginDefinition] = []
        errors: List[str] = []
        try:
            states = self.state.read().get("plugins", {})
        except PluginError as exc:
            # Fail closed if enablement state is corrupt; silently treating all
            # third-party code as enabled would violate the user's choices.
            return [], [str(exc)]
        for plugin in report.plugins:
            state = states.get(plugin.plugin_id)
            # Same precedence as is_enabled(): environment override, persisted
            # state, then the tier default. Reading the raw state here used to
            # default to "enabled", so a standalone plugin showed as disabled in
            # the catalog while still loading its tools and UI contributions.
            override = tiers.env_override(plugin.plugin_id)
            if override is not None:
                is_enabled = override
            elif isinstance(state, dict):
                is_enabled = bool(state.get("enabled"))
            else:
                is_enabled = tiers.default_enabled(plugin.plugin_id)
            if not is_enabled:
                continue
            if plugin.compatibility.status == "unsupported":
                errors.append(
                    f"Plugin {plugin.plugin_id!r} is unsupported and was not loaded"
                )
                continue
            enabled.append(plugin)
        return enabled, errors

    @staticmethod
    def _component_resources(
        plugin: PluginDefinition, kind: str, configured_paths: Iterable[Path]
    ) -> tuple[PluginResource, ...]:
        """Namespace agent/prompt files, retaining empty roots as resources."""

        candidates: List[Path] = []
        seen_paths: set[str] = set()
        for configured in configured_paths:
            configured = safe_plugin_path(plugin.root, configured)
            if configured.is_file():
                configured_candidates = [configured]
            else:
                configured_candidates = []
                for item in iter_safe_plugin_files(configured, boundary_root=plugin.root):
                    if item.suffix.lower() in {".md", ".json", ".txt"}:
                        configured_candidates.append(item)
                configured_candidates.sort(key=lambda item: item.as_posix())
                if not configured_candidates:
                    configured_candidates = [configured]
            for candidate in configured_candidates:
                path_key = str(candidate).casefold()
                if path_key in seen_paths:
                    continue
                seen_paths.add(path_key)
                candidates.append(candidate)
        return path_resources(plugin, kind, candidates)

    def _assemble_from_plugins(
        self,
        enabled_plugins: Iterable[PluginDefinition],
        *,
        base_errors: Iterable[str] = (),
        base_warnings: Iterable[str] = (),
    ) -> PluginLoadResult:
        loaded_plugins: List[PluginDefinition] = []
        skill_dirs: Dict[str, Path] = {}
        hook_sources: List[PluginResource] = []
        mcp_servers: Dict[str, Mapping[str, object]] = {}
        agent_dirs: Dict[str, Path] = {}
        prompt_dirs: Dict[str, Path] = {}
        commands = {}
        errors = list(base_errors)
        warnings = list(base_warnings)

        for plugin in enabled_plugins:
            # Build each plugin off to the side so a resource changed into an
            # escaping symlink cannot leave a half-merged plugin behind.
            try:
                plugin_skills = skill_resources(plugin)
                plugin_hooks = path_resources(plugin, "hook", plugin.hooks)
                plugin_agents = self._component_resources(plugin, "agent", plugin.agents)
                plugin_prompts = self._component_resources(plugin, "prompt", plugin.prompts)
            except (PluginValidationError, PluginSecurityError, OSError) as exc:
                errors.append(f"Plugin {plugin.plugin_id!r} failed safe loading: {exc}")
                continue

            loaded_plugins.append(plugin)
            warnings.extend(plugin.compatibility.warnings)
            for resource in plugin_skills:
                if resource.qualified_name in skill_dirs:
                    warnings.append(f"Duplicate skill {resource.qualified_name!r} ignored")
                    continue
                skill_dirs[resource.qualified_name] = resource.path
            hook_sources.extend(plugin_hooks)
            for name, config in plugin.mcp_servers.items():
                if name in mcp_servers:
                    warnings.append(f"Duplicate MCP server {name!r} ignored")
                    continue
                mcp_servers[name] = copy.deepcopy(config)
            for resource in plugin_agents:
                if resource.qualified_name in agent_dirs:
                    warnings.append(f"Duplicate agent {resource.qualified_name!r} ignored")
                    continue
                agent_dirs[resource.qualified_name] = resource.path
            for resource in plugin_prompts:
                if resource.qualified_name in prompt_dirs:
                    warnings.append(f"Duplicate prompt {resource.qualified_name!r} ignored")
                    continue
                prompt_dirs[resource.qualified_name] = resource.path
            for name, command in plugin.commands.items():
                if name in commands:
                    warnings.append(f"Duplicate command {name!r} ignored")
                    continue
                commands[name] = command

        return PluginLoadResult(
            plugins=tuple(loaded_plugins),
            skill_directories=skill_dirs,
            hook_sources=tuple(hook_sources),
            mcp_servers=mcp_servers,
            agent_directories=agent_dirs,
            prompt_directories=prompt_dirs,
            command_definitions=commands,
            errors=tuple(dict.fromkeys(errors)),
            warnings=tuple(dict.fromkeys(warnings)),
            globally_enabled=True,
        )

    def _assemble(self, update_signatures: bool) -> PluginLoadResult:
        if not self._is_globally_enabled():
            result = PluginLoadResult(globally_enabled=False)
            if update_signatures:
                self._loaded_signatures = {}
                self._last_load = result
                self._has_loaded = True
            return result

        report = self.discover_report()
        enabled_plugins, state_errors = self._enabled_definitions(report)
        result = self._assemble_from_plugins(
            enabled_plugins,
            base_errors=list(report.errors) + state_errors,
            base_warnings=list(report.warnings),
        )
        if update_signatures:
            self._loaded_signatures = {
                plugin.plugin_id: plugin.content_signature for plugin in result.plugins
            }
            self._last_load = result
            self._has_loaded = True
        return result

    def load_enabled(self) -> PluginLoadResult:
        with self._lock:
            return self._assemble(update_signatures=True)

    load = load_enabled

    def _changes_for(self, current: PluginLoadResult) -> PluginChangeSet:
        current_signatures = {
            plugin.plugin_id: plugin.content_signature for plugin in current.plugins
        }
        previous_ids = set(self._loaded_signatures)
        current_ids = set(current_signatures)
        return PluginChangeSet(
            added=tuple(sorted(current_ids - previous_ids)),
            changed=tuple(
                sorted(
                    plugin_id
                    for plugin_id in current_ids & previous_ids
                    if current_signatures[plugin_id] != self._loaded_signatures[plugin_id]
                )
            ),
            removed=tuple(sorted(previous_ids - current_ids)),
        )

    def detect_changes(self) -> PluginChangeSet:
        """Compare current enabled plugin signatures without updating baseline."""

        with self._lock:
            return self._changes_for(self._assemble(update_signatures=False))

    def has_changes(self) -> bool:
        return self.detect_changes().has_changes

    def reload_changed(self) -> PluginReloadResult:
        with self._lock:
            loaded = self._assemble(update_signatures=False)
            changes = self._changes_for(loaded)
            self._loaded_signatures = {
                plugin.plugin_id: plugin.content_signature for plugin in loaded.plugins
            }
            self._last_load = loaded
            self._has_loaded = True
            return PluginReloadResult(changes=changes, loaded=loaded)

    def reload_plugin(self, plugin_id: str) -> PluginReloadResult:
        """Re-read and update only ``plugin_id``, preserving every other plugin's baseline.

        Unrelated plugins keep their existing ``PluginDefinition`` and recorded
        content signature so editing two plugins and reloading one neither
        restarts the other nor erases its pending change baseline.
        """

        namespace = normalize_namespace(plugin_id)
        with self._lock:
            known_previously = (
                namespace in self._loaded_signatures
                or any(p.plugin_id == namespace for p in self._last_load.plugins)
                or any(p.plugin_id == namespace for p in self._last_discovery.plugins)
            )
            target_root = self._find_target_root(namespace)
            if target_root is None and not known_previously:
                raise PluginValidationError(f"Unknown plugin: {plugin_id}")

            if target_root is not None:
                clear_signature_cache(target_root)

            previous_sig = self._loaded_signatures.get(namespace, "")

            if not self._has_loaded or self._last_load.globally_enabled != self._is_globally_enabled():
                loaded = self._assemble(update_signatures=False)
                active = next((p for p in loaded.plugins if p.plugin_id == namespace), None)
                new_sig = active.content_signature if active is not None else ""
                self._loaded_signatures = {
                    plugin.plugin_id: plugin.content_signature for plugin in loaded.plugins
                }
                self._last_load = loaded
                self._has_loaded = True
                changes = PluginChangeSet(
                    added=(namespace,) if (not previous_sig and new_sig) else (),
                    changed=(namespace,) if (previous_sig and new_sig and previous_sig != new_sig) else (),
                    removed=(namespace,) if (previous_sig and not new_sig) else (),
                )
                return PluginReloadResult(changes=changes, loaded=loaded)

            if not self._is_globally_enabled():
                result = PluginLoadResult(globally_enabled=False)
                self._loaded_signatures = {}
                self._last_load = result
                changes = PluginChangeSet(removed=(namespace,) if previous_sig else ())
                return PluginReloadResult(changes=changes, loaded=result)

            target_plugin: Optional[PluginDefinition] = None
            target_errors: List[str] = []
            if target_root is not None:
                try:
                    candidate_plugin = load_plugin(target_root)
                    if candidate_plugin.plugin_id == namespace:
                        target_plugin = candidate_plugin
                    else:
                        target_errors.append(
                            f"{target_root}: Plugin namespace changed from "
                            f"{namespace!r} to {candidate_plugin.plugin_id!r}"
                        )
                except (PluginValidationError, PluginSecurityError) as exc:
                    target_errors.append(f"{target_root}: {exc}")

            enabled_target: Optional[PluginDefinition] = None
            if target_plugin is not None:
                try:
                    states = self.state.read().get("plugins", {})
                except PluginError as exc:
                    target_errors.append(str(exc))
                else:
                    state = states.get(namespace)
                    override = tiers.env_override(namespace)
                    if override is not None:
                        target_enabled = override
                    elif isinstance(state, dict):
                        target_enabled = bool(state.get("enabled"))
                    else:
                        target_enabled = tiers.default_enabled(namespace)
                    if target_enabled:
                        if target_plugin.compatibility.status == "unsupported":
                            target_errors.append(
                                f"Plugin {namespace!r} is unsupported and was not loaded"
                            )
                        else:
                            enabled_target = target_plugin

            preserved = [p for p in self._last_load.plugins if p.plugin_id != namespace]
            combined = list(preserved)
            if enabled_target is not None:
                combined.append(enabled_target)
            combined.sort(key=lambda item: (item.plugin_id, str(item.root).casefold()))

            base_errors = [
                err for err in self._last_load.errors
                if not error_matches_plugin(err, namespace, target_root)
            ] + target_errors
            base_warnings = [
                warn for warn in self._last_load.warnings
                if not error_matches_plugin(warn, namespace, target_root)
            ]

            loaded = self._assemble_from_plugins(
                combined,
                base_errors=base_errors,
                base_warnings=base_warnings,
            )

            active = next((p for p in loaded.plugins if p.plugin_id == namespace), None)
            new_sig = active.content_signature if active is not None else ""
            if active is not None:
                self._loaded_signatures[namespace] = new_sig
            else:
                self._loaded_signatures.pop(namespace, None)
            self._last_load = loaded

            disc_plugins = [p for p in self._last_discovery.plugins if p.plugin_id != namespace]
            if target_plugin is not None:
                disc_plugins.append(target_plugin)
                disc_plugins.sort(key=lambda item: (item.plugin_id, str(item.root).casefold()))
            disc_errors = [
                err for err in self._last_discovery.errors
                if not error_matches_plugin(err, namespace, target_root)
            ] + target_errors
            self._last_discovery = PluginDiscoveryResult(
                plugins=tuple(disc_plugins),
                errors=tuple(dict.fromkeys(disc_errors)),
                warnings=self._last_discovery.warnings,
            )

            changes = PluginChangeSet(
                added=(namespace,) if (not previous_sig and new_sig) else (),
                changed=(namespace,) if (previous_sig and new_sig and previous_sig != new_sig) else (),
                removed=(namespace,) if (previous_sig and not new_sig) else (),
            )
            return PluginReloadResult(changes=changes, loaded=loaded)


_default_manager: Optional[PluginManager] = None
_default_manager_config: Optional[tuple[tuple[str, ...], str]] = None
_default_manager_lock = threading.Lock()
_canonical_manager_paths: OrderedDict = OrderedDict()
_canonical_manager_paths_lock = threading.Lock()
_CANONICAL_MANAGER_PATH_LIMIT = 32


def _manager_path_identity(path: Path):
    """Guard a canonical spelling without opening the file for name resolution."""
    try:
        try:
            source = path.lstat()
        except FileNotFoundError:
            source_identity = ("missing",)
        else:
            if (not source.st_ino or stat.S_ISLNK(source.st_mode)
                    or getattr(source, "st_file_attributes", 0) & 0x400):
                return None
            source_identity = (source.st_dev, source.st_ino, source.st_ctime_ns,
                               stat.S_IFMT(source.st_mode))
        parent = path.parent.stat()
        if not parent.st_ino or not stat.S_ISDIR(parent.st_mode):
            return None
        return (source_identity, parent.st_dev, parent.st_ino, parent.st_ctime_ns)
    except OSError:
        return None


def _canonical_manager_path(path: Path) -> str:
    """Reuse only an unchanged, already canonical name.

    Aliases, reparse points, unknown identities and missing parents keep live
    resolution. Only names are reused: plugin state and trust remain live.
    """
    absolute = Path(os.path.abspath(path.expanduser()))
    key = os.path.normcase(str(absolute))
    identity = _manager_path_identity(absolute)
    with _canonical_manager_paths_lock:
        cached = _canonical_manager_paths.get(key)
        if identity is not None and cached and cached[0] == identity:
            _canonical_manager_paths.move_to_end(key)
            return cached[1]
        _canonical_manager_paths.pop(key, None)
    resolved = str(absolute.resolve())
    if (identity is not None and os.path.normcase(resolved) == key
            and _manager_path_identity(absolute) == identity):
        with _canonical_manager_paths_lock:
            _canonical_manager_paths[key] = (identity, resolved)
            while len(_canonical_manager_paths) > _CANONICAL_MANAGER_PATH_LIMIT:
                _canonical_manager_paths.popitem(last=False)
    return resolved


def _manager_configuration_token() -> tuple:
    """Memory-only guard against publishing a lookup from an older config."""
    return (
        default_discovery_dirs, default_state_path, PluginManager,
        tuple(os.environ.get(name) for name in (
            "PLUGINS_DIRS", "PLUGINS_DIR", "PLUGINS_STATE_PATH",
            "LOCALAPPDATA", "XDG_STATE_HOME", "HOME", "USERPROFILE",
            "HOMEDRIVE", "HOMEPATH",
        )),
    )


def get_plugin_manager() -> PluginManager:
    """Return the lazy process-wide manager used by host integrations."""

    global _default_manager, _default_manager_config
    while True:
        token = _manager_configuration_token()
        with local_step("plugin_manager_paths", min_ms=5):
            dirs = default_discovery_dirs()
            state_path = default_state_path()
        with local_step("plugin_manager_canonical", min_ms=5):
            config = (
                tuple(_canonical_manager_path(path) for path in dirs),
                _canonical_manager_path(state_path),
            )
        with local_step("plugin_manager_lock", min_ms=5):
            _default_manager_lock.acquire()
        try:
            if token != _manager_configuration_token():
                continue
            if _default_manager is not None and _default_manager_config == config:
                return _default_manager
        finally:
            _default_manager_lock.release()

        # Construction with explicit paths has no discovery/state writes. Allow
        # duplicate private candidates rather than blocking all other lookups.
        with local_step("plugin_manager_construct", min_ms=5):
            candidate = PluginManager(dirs, state_path)
        with local_step("plugin_manager_lock", min_ms=5):
            _default_manager_lock.acquire()
        try:
            if token != _manager_configuration_token():
                continue
            if _default_manager is None or _default_manager_config != config:
                _default_manager = candidate
                _default_manager_config = config
            return _default_manager
        finally:
            _default_manager_lock.release()


def load_enabled_plugins() -> PluginLoadResult:
    return get_plugin_manager().load_enabled()
