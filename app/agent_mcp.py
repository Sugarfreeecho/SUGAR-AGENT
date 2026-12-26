"""
MCP（Model Context Protocol）桥：支持 stdio / SSE / Streamable HTTP，配置变更热重载，
默认免注册确认（EXTENSION_REGISTRATION_APPROVAL_ENABLED=1 时启用摘要绑定的统一扩展注册审批），
工具调用走中央权限策略，结构化日志。

配置：`PROJECT_ROOT/.config/mcp_servers.json` 或 `MCP_SERVERS_JSON`；路径可用 `MCP_SERVERS_PATH`。
禁用：`MCP_ENABLED=0`；未安装 `mcp` 包时跳过。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar

import httpx

from agent_harness import PROJECT_ROOT
from config_paths import config_path
import log_safety
from tool_registry import ToolOutcome

logger = logging.getLogger(__name__)

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.sse import sse_client
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    _MCP_IMPORT_OK = True
except ImportError:
    ClientSession = None  # type: ignore
    StdioServerParameters = None  # type: ignore
    stdio_client = None  # type: ignore
    sse_client = None  # type: ignore
    streamable_http_client = None  # type: ignore
    create_mcp_http_client = None  # type: ignore
    _MCP_IMPORT_OK = False

_TOOL_NAME_SAFE = re.compile(r"[^a-zA-Z0-9_-]+")
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_STOP = object()

_fname_to_tool: Dict[str, Tuple[str, str]] = {}
_servers: Dict[str, Any] = {}
_defs_snapshot: List[Dict[str, Any]] = []
_tool_contracts: Dict[str, Dict[str, Any]] = {}
_tool_selections: Dict[str, Dict[str, frozenset[str]]] = {}
_server_start_errors: Dict[str, str] = {}
_server_config_signatures: Dict[str, str] = {}
_server_retry_state: Dict[str, Tuple[int, float]] = {}
_server_registration_descriptors: Dict[str, dict] = {}
_plugin_mcp_content_signatures: Dict[str, str] = {}


class _PluginServerConfig(dict):
    """Keep provenance out of the JSON supplied by MCP servers or project config."""

    def __init__(self, config, plugin_id: str):
        super().__init__(config)
        self.plugin_id = plugin_id


_start_lock = asyncio.Lock()
_host_reserved_servers: set[str] = set()
_host_server_views: Dict[str, Callable[[], Dict[str, Any]]] = {}
_loaded_signature: Optional[str] = None
_signature_cache: Optional[Tuple[float, str]] = None
_tool_catalog_generation = 0
_SIGNATURE_CACHE_TTL_SEC = 1.0
_last_config_error: Optional[str] = None

_MCP_TOOLS_STATE_PATH = config_path(PROJECT_ROOT, "mcp_tools_state.json")
_DEFAULT_MCP_TOOLS_STATE_PATH = _MCP_TOOLS_STATE_PATH
_LEGACY_MCP_TOOLS_STATE_PATH = PROJECT_ROOT / "mcp_tools_state.json"
_MCP_SERVERS_CONFIG_PATH = config_path(PROJECT_ROOT, "mcp_servers.json")
_LEGACY_MCP_SERVERS_CONFIG_PATH = PROJECT_ROOT / "mcp_servers.json"
_mcp_config_migration_lock = threading.Lock()
_mcp_tool_state_lock = threading.RLock()
_disabled_mcp_tools: set[str] = set()
_disabled_mcp_tools_loaded = False


def _migrate_legacy_state_path(new: Path, legacy: Path) -> None:
    """Move a legacy root-level state file into .config once."""
    if legacy.exists() and not new.exists():
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy), str(new))
            logger.info("Migrated %s -> %s", legacy, new)
        except OSError:
            logger.warning("Could not migrate %s to %s", legacy, new, exc_info=True)


_T = TypeVar("_T")
_mcp_loop: Optional[asyncio.AbstractEventLoop] = None
_mcp_loop_thread: Optional[threading.Thread] = None
_mcp_loop_init_lock = threading.Lock()


def _expand_env_references(value: str, *, field: str) -> str:
    """Resolve ${NAME} at connection time without persisting secret values."""
    if any(match.group(1).upper().startswith("MYAGENT_LIFECYCLE_") for match in _ENV_REFERENCE.finditer(value)):
        raise ValueError(f"{field} cannot reference protected supervisor credentials")
    missing = sorted(
        {
            match.group(1)
            for match in _ENV_REFERENCE.finditer(value)
            if match.group(1) not in os.environ
        }
    )
    if missing:
        raise ValueError(
            f"{field} references missing environment variable(s): {', '.join(missing)}"
        )
    return _ENV_REFERENCE.sub(lambda match: os.environ[match.group(1)], value)


def _headers_from_config(cfg: dict) -> Optional[Dict[str, str]]:
    headers_raw = cfg.get("headers")
    if not isinstance(headers_raw, dict):
        return None
    return {
        str(key): _expand_env_references(str(value), field=f"MCP header {key!s}")
        for key, value in headers_raw.items()
    }


def _get_mcp_loop() -> asyncio.AbstractEventLoop:
    """Return the one long-lived event loop that owns all MCP async state."""
    global _mcp_loop, _mcp_loop_thread

    loop = _mcp_loop
    thread = _mcp_loop_thread
    if loop is not None and loop.is_running() and thread is not None and thread.is_alive():
        return loop

    with _mcp_loop_init_lock:
        loop = _mcp_loop
        thread = _mcp_loop_thread
        if loop is not None and loop.is_running() and thread is not None and thread.is_alive():
            return loop

        ready = threading.Event()
        startup_error: List[BaseException] = []

        def _loop_worker() -> None:
            global _mcp_loop
            worker_loop: Optional[asyncio.AbstractEventLoop] = None
            try:
                worker_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(worker_loop)
                _mcp_loop = worker_loop
                # Signal only after run_forever has started processing callbacks.
                worker_loop.call_soon(ready.set)
                worker_loop.run_forever()
            except BaseException as exc:
                startup_error.append(exc)
                ready.set()
                logger.exception("MCP background event loop exited unexpectedly")
            finally:
                if worker_loop is not None:
                    pending = asyncio.all_tasks(worker_loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        worker_loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                    worker_loop.close()
                if _mcp_loop is worker_loop:
                    _mcp_loop = None

        thread = threading.Thread(
            target=_loop_worker,
            name="mcp-event-loop",
            daemon=True,
        )
        _mcp_loop_thread = thread
        thread.start()
        if not ready.wait(timeout=10.0):
            raise RuntimeError("MCP background event loop startup timed out")
        loop = _mcp_loop
        if startup_error or loop is None or not loop.is_running():
            detail = f": {startup_error[0]}" if startup_error else ""
            raise RuntimeError(f"MCP background event loop failed to start{detail}")
        return loop


async def _run_on_mcp_loop(awaitable: Awaitable[_T]) -> _T:
    """Await an MCP coroutine on the dedicated loop from any caller loop."""
    target_loop = _get_mcp_loop()
    try:
        caller_loop = asyncio.get_running_loop()
    except RuntimeError:
        caller_loop = None
    if caller_loop is target_loop:
        return await awaitable

    try:
        submitted = asyncio.run_coroutine_threadsafe(awaitable, target_loop)
    except BaseException:
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise
    try:
        return await asyncio.wrap_future(submitted)
    except asyncio.CancelledError:
        submitted.cancel()
        raise


def _load_disabled_mcp_tools() -> set[str]:
    """Load persisted per-tool disabled state (enabled is the default)."""
    global _disabled_mcp_tools, _disabled_mcp_tools_loaded
    if _disabled_mcp_tools_loaded:
        return _disabled_mcp_tools
    with _mcp_tool_state_lock:
        if _disabled_mcp_tools_loaded:
            return _disabled_mcp_tools
        if _MCP_TOOLS_STATE_PATH == _DEFAULT_MCP_TOOLS_STATE_PATH:
            _migrate_legacy_state_path(_DEFAULT_MCP_TOOLS_STATE_PATH, _LEGACY_MCP_TOOLS_STATE_PATH)
        try:
            data = json.loads(_MCP_TOOLS_STATE_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("tools", {}), dict):
                raise ValueError("invalid MCP tool state")
        except FileNotFoundError:
            if (_MCP_TOOLS_STATE_PATH == _DEFAULT_MCP_TOOLS_STATE_PATH
                    and _LEGACY_MCP_TOOLS_STATE_PATH.exists()):
                logger.warning("MCP tool state migration has not completed; retaining current state")
                return _disabled_mcp_tools
            data = {}
        except (OSError, ValueError, TypeError):
            logger.warning("Cannot read MCP tool state; retaining current state and retrying later", exc_info=True)
            return _disabled_mcp_tools
        disabled = set()
        raw = data.get("tools") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            for fname, value in raw.items():
                name = str(fname or "").strip()
                if name and isinstance(value, dict) and value.get("enabled") is False:
                    disabled.add(name)
        _disabled_mcp_tools = disabled
        _disabled_mcp_tools_loaded = True
    return _disabled_mcp_tools


def is_mcp_tool_enabled(function_name: str) -> bool:
    disabled = _load_disabled_mcp_tools()
    return _disabled_mcp_tools_loaded and str(function_name or "") not in disabled


def set_mcp_tool_enabled(function_name: str, enabled: bool) -> bool:
    """Persist whether a registered MCP tool is visible and callable."""
    name = str(function_name or "").strip()
    if not name or name not in _fname_to_tool:
        return False
    return _set_mcp_tools_enabled({name}, enabled)


def _set_mcp_tools_enabled(names: set[str], enabled: bool) -> bool:
    global _disabled_mcp_tools
    with _mcp_tool_state_lock:
        disabled = set(_load_disabled_mcp_tools())
        if not _disabled_mcp_tools_loaded:
            raise OSError("Cannot load MCP tool state; refusing to overwrite it")
        if enabled:
            disabled.difference_update(names)
        else:
            disabled.update(names)
        out = {
            "version": 1,
            "tools": {key: {"enabled": False} for key in sorted(disabled)},
        }
        _MCP_TOOLS_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _MCP_TOOLS_STATE_PATH.with_suffix(_MCP_TOOLS_STATE_PATH.suffix + ".tmp")
        tmp.write_text(
            json.dumps(out, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(_MCP_TOOLS_STATE_PATH)
        changed = disabled != _disabled_mcp_tools
        _disabled_mcp_tools = disabled
        if changed:
            _bump_tool_catalog_generation()
    return True


def set_mcp_server_tools_enabled(alias: str, enabled: bool) -> bool:
    """Atomically toggle all discovered tools of a user-managed server."""
    if alias in _host_reserved_servers:
        raise ValueError("Host-managed tools must be configured in their provider panel")
    names = {name for name, pair in tuple(_fname_to_tool.items()) if pair[0] == alias}
    return bool(names) and _set_mcp_tools_enabled(names, enabled)


def _parse_tool_selection(cfg: dict) -> Dict[str, frozenset[str]]:
    selection = cfg.get("tools", {})
    if not isinstance(selection, dict):
        raise ValueError("MCP tools selection must be an object")
    result = {}
    for key in ("include", "exclude", "pin"):
        raw = selection.get(key, [])
        if not isinstance(raw, list) or any(not isinstance(name, str) or not name.strip() for name in raw):
            raise ValueError("MCP tools." + key + " must be an array of non-empty tool names")
        result[key] = frozenset(name.strip() for name in raw)
    return result


def get_pinned_tool_names() -> frozenset[str]:
    return frozenset(name for name, (alias, original) in tuple(_fname_to_tool.items())
                     if {name, original} & _tool_selections.get(alias, {}).get("pin", frozenset()))


def _bump_tool_catalog_generation() -> None:
    global _tool_catalog_generation
    _tool_catalog_generation += 1


def _register_tools_globally(alias: str, tools: List[Any]) -> int:
    """Register a server's latest tools in the global OpenAI tool snapshots."""
    with _mcp_tool_state_lock:
        return _register_tools_unlocked(alias, tools)


def _register_tools_unlocked(alias: str, tools: List[Any]) -> int:
    global _defs_snapshot
    seen_original: set[str] = set()
    registered = 0
    selection = _tool_selections.get(alias, {})
    include = selection.get("include", frozenset())
    exclude = selection.get("exclude", frozenset())
    previous_contracts = dict(_tool_contracts)
    previous_mapping = dict(_fname_to_tool)
    previous_names = {pair: name for name, pair in previous_mapping.items()}
    # A refreshed tools/list is a replacement, including when it is empty.
    _remove_server_tools_unlocked(alias)
    for t in tools or []:
        orig_name = getattr(t, "name", "") or ""
        if not orig_name or orig_name in seen_original:
            continue
        seen_original.add(orig_name)
        desc = getattr(t, "description", "") or ""
        schema = getattr(t, "inputSchema", None)
        od = _openai_tool_def(alias, orig_name, desc, schema)
        legacy_name = od["function"]["name"]
        fname = previous_names.get((alias, orig_name), legacy_name)
        keys = {orig_name, legacy_name, fname}
        if (include and not keys & include) or keys & exclude:
            continue
        attempt = 0
        while fname in _fname_to_tool and _fname_to_tool[fname] != (alias, orig_name):
            digest = hashlib.sha256(json.dumps([alias, orig_name, attempt]).encode("utf-8")).hexdigest()[:10]
            fname = f"{legacy_name[:109]}_{digest}"
            attempt += 1
        od["function"]["name"] = fname
        _fname_to_tool[fname] = (alias, orig_name)
        if fname in previous_contracts and previous_mapping.get(fname) == (alias, orig_name):
            _tool_contracts[fname] = previous_contracts[fname]
        _defs_snapshot = [
            d
            for d in _defs_snapshot
            if d.get("function", {}).get("name") != fname
        ]
        _defs_snapshot.append(od)
        registered += 1
    if registered:
        _bump_tool_catalog_generation()
    return registered


def _enabled_flag() -> bool:
    v = (os.getenv("MCP_ENABLED") or "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _config_path() -> Path:
    """配置路径：`MCP_SERVERS_PATH` 优先，否则 `.config/mcp_servers.json`。"""
    custom = (os.getenv("MCP_SERVERS_PATH") or "").strip()
    if custom:
        return Path(custom).expanduser()
    if _LEGACY_MCP_SERVERS_CONFIG_PATH.exists() and not _MCP_SERVERS_CONFIG_PATH.exists():
        with _mcp_config_migration_lock:
            _migrate_legacy_state_path(_MCP_SERVERS_CONFIG_PATH, _LEGACY_MCP_SERVERS_CONFIG_PATH)
    return _MCP_SERVERS_CONFIG_PATH.resolve()


def get_config_path() -> Path:
    """配置文件路径（供 Web UI 展示与保存）。"""
    return _config_path()


def _compute_config_signature() -> str:
    """配置签名：变更则触发关闭并重连。"""
    if not _enabled_flag():
        return "disabled"
    inline = (os.getenv("MCP_SERVERS_JSON") or "").strip()
    if inline:
        base = "inline:" + hashlib.sha256(inline.encode("utf-8")).hexdigest()
    else:
        path = _config_path()
        try:
            st = path.stat()
            base = f"file:{path.resolve()}:{st.st_mtime_ns}:{st.st_size}"
        except OSError:
            base = f"missing:{path.resolve()}"
    try:
        from agent_extensions import plugin_registry_signature

        plugin_sig = hashlib.sha256(
            plugin_registry_signature().encode("utf-8")
        ).hexdigest()
    except Exception as exc:
        logger.debug("MCP plugin signature unavailable: %s", exc)
        plugin_sig = "unavailable"
    return f"{base}|plugins:{plugin_sig}"


def _compute_config_signature_cached() -> str:
    global _signature_cache
    now = time.monotonic()
    cached = _signature_cache
    if cached and now - cached[0] <= _SIGNATURE_CACHE_TTL_SEC:
        return cached[1]
    sig = _compute_config_signature()
    _signature_cache = (now, sig)
    return sig


def _load_servers_dict_from_config() -> Tuple[Optional[dict], Optional[str]]:
    """返回 (servers dict | None, error reason | None)。"""
    global _last_config_error, _plugin_mcp_content_signatures
    _last_config_error = None
    if not _enabled_flag():
        return None, None
    try:
        from agent_extensions import load_plugins, plugin_mcp_servers

        plugins = load_plugins().plugins
        owners = {}
        for plugin in plugins:
            for alias in getattr(plugin, "mcp_servers", {}):
                # PluginManager keeps the first definition for duplicate aliases.
                owners.setdefault(alias, plugin.plugin_id)
        plugin_servers = {
            alias: _PluginServerConfig(cfg, owners[alias]) if alias in owners else cfg
            for alias, cfg in plugin_mcp_servers().items()
        }
        _plugin_mcp_content_signatures = {
            plugin.plugin_id: plugin.content_signature for plugin in plugins
        }
    except Exception as exc:
        logger.debug("MCP plugin resources unavailable: %s", exc)
        plugin_servers = {}
        _plugin_mcp_content_signatures = {}

    inline = (os.getenv("MCP_SERVERS_JSON") or "").strip()
    raw_obj: Any = None
    if inline:
        try:
            raw_obj = json.loads(inline)
        except json.JSONDecodeError as e:
            _last_config_error = f"MCP_SERVERS_JSON parse error: {e}"
            logger.warning(_last_config_error)
            return (plugin_servers or None), _last_config_error
    else:
        path = _config_path()
        if not path.is_file():
            raw_obj = None
        else:
            try:
                raw_obj = json.loads(path.read_text(encoding="utf-8"))
            except OSError as e:
                _last_config_error = f"read {path}: {e}"
                logger.warning(_last_config_error)
                return (plugin_servers or None), _last_config_error
            except json.JSONDecodeError as e:
                _last_config_error = f"{path}: {e}"
                logger.warning(_last_config_error)
                return (plugin_servers or None), _last_config_error

    if raw_obj is not None and not isinstance(raw_obj, dict):
        _last_config_error = "MCP config root must be an object"
        logger.warning(_last_config_error)
        return (plugin_servers or None), _last_config_error

    project_servers: Dict[str, Any] = {}
    if isinstance(raw_obj, dict) and raw_obj.get("enabled") is not False:
        servers = raw_obj.get("servers")
        if servers is None:
            servers = raw_obj.get("mcpServers")
        if isinstance(servers, dict):
            project_servers.update(servers)

    merged = dict(project_servers)
    for alias, config in plugin_servers.items():
        if alias in merged:
            logger.warning("MCP: plugin server `%s` conflicts with project config and was ignored", alias)
            continue
        merged[alias] = config
    return (merged or None), _last_config_error


def _resolve_transport(cfg: dict) -> str:
    t = (cfg.get("transport") or "").strip().lower()
    url = str(cfg.get("url") or "").strip()
    cmd = str(cfg.get("command") or "").strip()
    if t in ("stdio", "sse", "streamable-http", "streamable_http", "http"):
        if t in ("http", "streamable_http"):
            return "streamable-http"
        return t
    if cmd:
        return "stdio"
    if url:
        return "streamable-http"
    return ""


def get_tool_identity(function_name: str) -> Optional[Tuple[str, str]]:
    """Return the owning server and original name without parsing prefixes."""
    with _mcp_tool_state_lock:
        return _fname_to_tool.get(function_name)


def _safe_function_key(alias: str, tool_name: str) -> str:
    t = _TOOL_NAME_SAFE.sub("_", tool_name).strip("_").lower() or "tool"
    if "/" in alias:
        # plugin server: alias = "namespace/local_alias"
        namespace, local_alias = alias.split("/", 1)
        ns = _TOOL_NAME_SAFE.sub("_", namespace).strip("_").lower() or "plugin"
        la = _TOOL_NAME_SAFE.sub("_", local_alias).strip("_").lower() or "srv"
        base = f"mcp_{ns}_{la}_{t}"
    else:
        a = _TOOL_NAME_SAFE.sub("_", alias).strip("_").lower() or "srv"
        base = f"mcp_{a}_{t}"
    if len(base) > 120:
        base = base[:120].rstrip("_")
    return base


def _schema_to_parameters(schema: Any) -> Dict[str, Any]:
    if isinstance(schema, dict):
        return schema
    return {"type": "object", "properties": {}}


def _openai_tool_def(alias: str, name: str, description: str, input_schema: Any) -> Dict[str, Any]:
    fname = _safe_function_key(alias, name)
    desc = (description or "").strip() or name
    full_desc = f"[MCP server `{alias}`] {desc}"
    return {
        "type": "function",
        "function": {
            "name": fname,
            "description": full_desc[:4096],
            "parameters": _schema_to_parameters(input_schema),
        },
    }


def _tool_contract_from_config(cfg: dict, tool_name: str) -> Dict[str, Any]:
    contracts = cfg.get("tool_contracts", cfg.get("tools", {}))
    raw = contracts.get(tool_name) if isinstance(contracts, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    effect = str(
        raw.get("effect")
        or raw.get("write_semantics")
        or cfg.get("default_tool_effect")
        or ""
    ).strip().lower()
    aliases = {
        "readonly": "read",
        "read_only": "read",
        "filesystem_write": "workspace_write",
        "write": "workspace_write",
        "external": "external_write",
    }
    effect = aliases.get(effect, effect)
    path_arguments = raw.get("path_arguments") or []
    if isinstance(path_arguments, str):
        path_arguments = [path_arguments]
    resource_arguments = raw.get("resource_arguments") or []
    if isinstance(resource_arguments, str):
        resource_arguments = [resource_arguments]
    return {
        "declared": bool(raw or cfg.get("default_tool_effect")),
        "effect": effect,
        "network": _resolve_transport(cfg) in {"sse", "streamable-http"},
        "server_source": str(cfg.get("url") or "").strip(),
        "resource_arguments": [
            str(item) for item in resource_arguments if str(item).strip()
        ],
        "path_arguments": [
            str(item) for item in path_arguments if str(item).strip()
        ],
        "workspace_root_argument": str(
            raw.get("workspace_root_argument")
            or raw.get("worktree_root_argument")
            or ""
        ).strip(),
        "worktree_compatible": bool(
            raw.get("worktree_compatible")
            or raw.get("workspace_root_argument")
            or raw.get("worktree_root_argument")
        ),
    }


def get_tool_contract(function_name: str) -> Dict[str, Any]:
    return dict(_tool_contracts.get(str(function_name or ""), {}))


def get_tool_plugin_id(function_name: str) -> str:
    """Return the owning plugin ID (e.g. 'sugar-assistant') for a registered MCP tool, or ''."""
    with _mcp_tool_state_lock:
        pair = _fname_to_tool.get(str(function_name or ""))
        server = _servers.get(pair[0]) if pair else None
        return str(getattr(server, "_registered_plugin_id", "") or "")


def _serialize_call_tool_result_for_log(result: Any, max_len: int = 12000) -> str:
    from attachments.content import redact_image_payloads
    try:
        safe = redact_image_payloads(result)
        if not isinstance(safe, (dict, list, str, int, float, bool, type(None))):
            safe = {"content": [redact_image_payloads(vars(b)) for b in getattr(result, "content", [])]}
        text = json.dumps(safe, ensure_ascii=False, default=lambda _: "[unserializable MCP value]")
        return text if len(text) <= max_len else text[:max_len] + "…[truncated]"
    except Exception:
        return "[MCP result unavailable for logging]"


def _summarize_call_tool_result_for_log(result: Any) -> str:
    """计数型摘要：块数、文本字符数、媒体块数，不读取内容。"""
    if isinstance(result, dict):
        blocks = result.get("content")
        is_error = bool(result.get("isError"))
    else:
        blocks = getattr(result, "content", None)
        is_error = bool(getattr(result, "isError", False))
    if not isinstance(blocks, (list, tuple)):
        return f"type={type(result).__name__} is_error={is_error}"
    text_chars = 0
    media = 0
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            text_chars += len(text)
        if str(getattr(block, "type", "") or "") in {"image", "audio", "video"}:
            media += 1
    return f"blocks={len(blocks)} text_chars={text_chars} media={media} is_error={is_error}"


class _PersistentMcpServer:
    """通用持久会话：由 connect_cm 提供 (read, write) 流。"""

    def __init__(
        self,
        alias: str,
        transport_label: str,
        connect_cm: Callable[[], Any],
        call_timeout_sec: float = 120.0,
        register_tools: bool = True,
    ):
        self.alias = alias
        self.transport_label = transport_label
        self._connect_cm = connect_cm
        self.call_timeout_sec = max(1.0, float(call_timeout_sec or 120.0))
        self.register_tools = register_tools
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: Optional[asyncio.Task] = None
        self._ready = asyncio.Event()
        self._tools: List[Any] = []
        self._fatal: Optional[str] = None
        self._restart_lock = asyncio.Lock()

    def connection_status(self) -> Dict[str, Any]:
        return {
            "connected": bool(self._ready.is_set() and self._task is not None
                              and not self._task.done() and not self._fatal),
            "error": str(self._fatal or ""),
        }

    async def start(self, timeout_sec: float = 60.0) -> None:
        self._ready.clear()
        self._fatal = None
        self._task = asyncio.create_task(self._runner())
        try:
            await asyncio.wait_for(self._ready.wait(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            self._fatal = f"MCP `{self.alias}` ({self.transport_label}) startup timed out after {timeout_sec}s"
            raise RuntimeError(self._fatal) from None
        if self._fatal:
            raise RuntimeError(self._fatal)

    async def _runner(self) -> None:
        if not _MCP_IMPORT_OK or ClientSession is None:
            self._fatal = "Python package `mcp` is not installed"
            if not self._ready.is_set():
                self._ready.set()
            return
        try:
            async with self._connect_cm() as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self._tools = list(listed.tools)
                    mapped = _register_tools_globally(self.alias, self._tools) if self.register_tools else 0
                    if not self._ready.is_set():
                        self._ready.set()
                    logger.info(
                        "MCP server ready alias=%s transport=%s tools=%s mapped_tools=%s",
                        self.alias,
                        self.transport_label,
                        len(self._tools),
                        mapped,
                    )
                    while True:
                        req = await self._queue.get()
                        if req is _STOP:
                            break
                        fut: asyncio.Future = req[0]
                        tname: str = req[1]
                        targs: Dict[str, Any] = req[2]
                        meta = req[3] if len(req) > 3 else None
                        try:
                            result = await asyncio.wait_for(
                                session.call_tool(tname, targs, **({"meta": meta} if meta else {})),
                                timeout=self.call_timeout_sec,
                            )
                            if not fut.done():
                                fut.set_result(result)
                        except asyncio.TimeoutError:
                            if not fut.done():
                                fut.set_exception(
                                    TimeoutError(
                                        f"MCP tool `{self.alias}.{tname}` timed out after "
                                        f"{self.call_timeout_sec:g}s"
                                    )
                                )
                        except BaseException as e:
                            if not fut.done():
                                fut.set_exception(e)
        except asyncio.CancelledError:
            logger.info("MCP server `%s` (%s) runner cancelled", self.alias, self.transport_label)
        except BaseException as e:
            self._fatal = str(e)
            logger.exception("MCP server `%s` (%s) exited", self.alias, self.transport_label)
        finally:
            self._fail_queued_requests()
            if not self._ready.is_set():
                self._ready.set()

    def _fail_queued_requests(self) -> None:
        err = self._fatal or f"MCP server `{self.alias}` is not connected"
        while True:
            try:
                req = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if req is _STOP:
                continue
            try:
                fut = req[0]
                if not fut.done():
                    fut.set_exception(RuntimeError(err))
            except Exception:
                pass

    async def _restart(self, retries: int = 3) -> None:
        async with self._restart_lock:
            if self._task is not None and not self._task.done() and not self._fatal:
                return
            last_err: Optional[BaseException] = None
            for attempt in range(1, max(1, retries) + 1):
                self._fatal = None
                self._ready.clear()
                self._task = asyncio.create_task(self._runner())
                try:
                    await asyncio.wait_for(self._ready.wait(), timeout=60.0)
                    if not self._fatal:
                        logger.info(
                            "MCP server `%s` restarted attempt=%s",
                            self.alias,
                            attempt,
                        )
                        return
                    last_err = RuntimeError(self._fatal)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    last_err = e
                if self._task and not self._task.done():
                    self._task.cancel()
                await asyncio.sleep(min(0.5 * attempt, 2.0))
            if last_err:
                raise RuntimeError(f"MCP server `{self.alias}` restart failed: {last_err}") from last_err
            raise RuntimeError(f"MCP server `{self.alias}` restart failed")

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any], *, meta: Optional[dict] = None) -> Any:
        if self._task is None or self._task.done():
            await self._restart()
        if self._fatal:
            raise RuntimeError(self._fatal)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        await self._queue.put((fut, tool_name, dict(arguments or {}), meta))
        return await fut

    async def stop(self) -> None:
        if self._task is None:
            return
        await self._queue.put(_STOP)
        try:
            await asyncio.wait_for(self._task, timeout=20.0)
        except asyncio.TimeoutError:
            self._task.cancel()


def _resolve_stdio_cwd(cwd: Any) -> Optional[str]:
    if not cwd:
        return None
    raw = str(cwd).strip()
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return raw
    return str((PROJECT_ROOT / p).resolve())


def _enabled_plugin_roots() -> List[str]:
    """Read import roots from the current enabled-plugin registry."""
    try:
        from agent_extensions import load_plugins

        plugins = load_plugins().plugins
        roots: List[str] = []
        seen: set[str] = set()
        for plugin in plugins:
            root = str(Path(plugin.root).resolve())
            key = os.path.normcase(root)
            if key not in seen:
                seen.add(key)
                roots.append(root)
        return roots
    except Exception as exc:
        logger.debug("MCP plugin import roots unavailable: %s", exc)
        return []


def _bootstrap_plugin_stdio_args(
    alias: str, cmd: str, args: List[str], cwd: Optional[str]
) -> List[str]:
    """Make plugin modules importable even with an embedded Python ._pth."""
    executable = cmd.replace("\\", "/").rsplit("/", 1)[-1]
    if "/" not in alias or not re.fullmatch(
        r"pythonw?(?:\d+(?:\.\d+)*)?(?:\.exe)?", executable, re.IGNORECASE
    ):
        return args

    # Find the interpreter's -m, rather than a script/module argument named -m.
    module_index = 0
    while module_index < len(args):
        option = args[module_index]
        if option == "-m":
            break
        if option in ("-c", "-", "--") or not option.startswith("-"):
            return args
        module_index += 2 if option in ("-W", "-X", "--check-hash-based-pycs") else 1
    if module_index + 1 >= len(args) or not args[module_index + 1]:
        return args

    roots = _enabled_plugin_roots()
    if cwd:
        # Keep this server's working directory ahead of other plugins' roots.
        root = str(Path(cwd).resolve())
        roots = [root] + [
            item for item in roots if os.path.normcase(item) != os.path.normcase(root)
        ]
    if not roots:
        return args

    bootstrap = (
        "import runpy, sys; "
        f"sys.path[:0] = {roots!r}; "
        "sys.argv = sys.argv[1:]; "
        "runpy.run_module(sys.argv[0], run_name='__main__', alter_sys=True)"
    )
    return args[:module_index] + ["-c", bootstrap] + args[module_index + 1:]


def _make_stdio_connector(alias: str, cfg: dict, *, register_tools: bool = True) -> _PersistentMcpServer:
    cmd = str(cfg.get("command") or "").strip()
    args = cfg.get("args") or []
    if not isinstance(args, list):
        args = []
    args = [str(a) for a in args]
    from security.extensions import minimal_extension_environment

    env = cfg.get("env")
    explicit_env = (
        {str(k): str(v) for k, v in env.items()}
        if isinstance(env, dict)
        else {}
    )
    raw_allow = cfg.get("env_allowlist") or cfg.get("environmentAllowlist") or []
    allow_names = (
        [str(item) for item in raw_allow]
        if isinstance(raw_allow, (list, tuple))
        else []
    )
    env_d: Dict[str, str] = minimal_extension_environment(
        allow_names=allow_names,
        explicit=explicit_env,
    )
    cwd_s = _resolve_stdio_cwd(cfg.get("cwd") or cfg.get("workingDirectory"))
    args = _bootstrap_plugin_stdio_args(alias, cmd, args, cwd_s)
    params = StdioServerParameters(command=cmd, args=args, env=env_d, cwd=cwd_s or None)

    @asynccontextmanager
    async def _cm() -> AsyncIterator[Tuple[Any, Any]]:
        async with stdio_client(params) as rw:
            yield rw

    call_timeout = float(cfg.get("tool_timeout", cfg.get("call_timeout", cfg.get("callTimeout", 120))))
    server = _PersistentMcpServer(alias, "stdio", _cm, call_timeout_sec=call_timeout, register_tools=register_tools)
    server.host_context = cfg.get("host_context") is True
    return server


def _make_sse_connector(alias: str, cfg: dict) -> _PersistentMcpServer:
    url = str(cfg.get("url") or "").strip()
    headers = _headers_from_config(cfg)
    timeout = float(cfg.get("timeout", 30))
    sse_read = float(cfg.get("sse_read_timeout", cfg.get("sseReadTimeout", 300)))
    call_timeout = float(cfg.get("tool_timeout", cfg.get("call_timeout", cfg.get("callTimeout", 120))))
    verify = cfg.get("verify", True)
    skip_verify = verify is False

    @asynccontextmanager
    async def _cm() -> AsyncIterator[Tuple[Any, Any]]:
        httpx_client_factory = create_mcp_http_client
        if skip_verify:
            def _insecure_httpx_client_factory(
                headers: Optional[Dict[str, str]] = None,
                timeout: Optional[httpx.Timeout] = None,
                auth: Optional[httpx.Auth] = None,
            ) -> httpx.AsyncClient:
                return httpx.AsyncClient(
                    headers=headers,
                    timeout=timeout,
                    auth=auth,
                    verify=False,
                )

            httpx_client_factory = _insecure_httpx_client_factory
            logger.warning("MCP SSE `%s`: SSL certificate verification disabled by config", alias)
        async with sse_client(
            url,
            headers=headers if headers else None,
            timeout=timeout,
            sse_read_timeout=sse_read,
            httpx_client_factory=httpx_client_factory,
        ) as rw:
            yield rw

    return _PersistentMcpServer(alias, "sse", _cm, call_timeout_sec=call_timeout)


def _streamable_url(cfg: dict) -> str:
    """A bundled host endpoint follows the running backend's configured port."""
    path = cfg.get("host_path")
    if path is not None:
        from urllib.parse import urlsplit
        parsed = urlsplit(str(path))
        if (not str(path).startswith("/api/") or parsed.scheme or parsed.netloc
                or parsed.query or parsed.fragment or ".." in parsed.path.split("/")):
            raise ValueError("MCP host_path must be an absolute /api/ path")
        port = int(os.environ.get("MYAGENT_SERVER_PORT") or 8192)
        if not 1 <= port <= 65535:
            raise ValueError("Invalid MYAGENT_SERVER_PORT")
        return f"http://127.0.0.1:{port}{path}"
    return str(cfg.get("url") or "").strip()


def _make_streamable_connector(alias: str, cfg: dict, *, register_tools: bool = True) -> _PersistentMcpServer:
    url = _streamable_url(cfg)
    headers = _headers_from_config(cfg)
    timeout_sec = float(cfg.get("timeout", 30))
    read_sec = float(cfg.get("sse_read_timeout", cfg.get("read_timeout", 300)))
    call_timeout = float(cfg.get("tool_timeout", cfg.get("call_timeout", cfg.get("callTimeout", 120))))
    terminate = bool(cfg.get("terminate_on_close", True))

    @asynccontextmanager
    async def _cm() -> AsyncIterator[Tuple[Any, Any]]:
        to = httpx.Timeout(timeout_sec, read=read_sec)
        hc = create_mcp_http_client(headers=headers if headers else None, timeout=to)
        async with hc:
            async with streamable_http_client(url, http_client=hc, terminate_on_close=terminate) as streams:
                read, write, _ = streams
                yield (read, write)

    server = _PersistentMcpServer(alias, "streamable-http", _cm, call_timeout_sec=call_timeout, register_tools=register_tools)
    server.host_context = cfg.get("host_context") is True
    return server


class SessionMcpClient:
    """An explicitly owned MCP connection that never publishes global tools."""

    def __init__(self, server):
        self._server = server
        self.tools = tuple(server._tools)
        self._closed = False

    async def call(self, name: str, arguments: dict):
        if self._closed:
            raise RuntimeError("session MCP client is closed")
        return await _run_on_mcp_loop(self._server.call_tool(name, arguments))

    async def close(self):
        if not self._closed:
            self._closed = True
            try:
                await _run_on_mcp_loop(self._server.stop())
            except BaseException:
                self._closed = False
                raise


async def open_session_mcp_client(alias: str, config: dict) -> SessionMcpClient:
    """Connect one stdio/HTTP client after the existing registration policy gate.

    The caller owns close, session visibility and per-call authorization.
    Failure rolls back the unpublished connection on the MCP owner loop.
    """
    from security.extensions import mcp_descriptor, mcp_registration_is_approved

    if not mcp_registration_is_approved(mcp_descriptor(alias, config)):
        raise PermissionError("MCP registration approval is required")

    async def open_owned():
        transport = _resolve_transport(config)
        if transport == "stdio":
            server = _make_stdio_connector(alias, config, register_tools=False)
        elif transport == "streamable-http":
            server = _make_streamable_connector(alias, config, register_tools=False)
        else:
            raise ValueError("session MCP supports only stdio and Streamable HTTP")
        try:
            await server.start()
        except BaseException:
            await server.stop()
            raise
        return SessionMcpClient(server)

    return await _run_on_mcp_loop(open_owned())


async def _shutdown_servers_unlocked() -> None:
    global _fname_to_tool, _servers, _defs_snapshot, _tool_contracts
    had_tools = bool(_defs_snapshot or _fname_to_tool)
    for srv in list(_servers.values()):
        try:
            await srv.stop()
        except Exception:
            logger.exception("MCP stop failed for %s", getattr(srv, "alias", "?"))
    _servers.clear()
    _fname_to_tool.clear()
    _defs_snapshot.clear()
    _tool_contracts.clear()
    _tool_selections.clear()
    _server_config_signatures.clear()
    _server_retry_state.clear()
    _server_registration_descriptors.clear()
    if had_tools:
        _bump_tool_catalog_generation()


def _remove_server_tools_unlocked(alias: str) -> None:
    """Remove one server's tool mappings without disturbing other servers."""
    global _defs_snapshot
    names = {
        function_name
        for function_name, pair in _fname_to_tool.items()
        if pair[0] == alias
    }
    for function_name in names:
        _fname_to_tool.pop(function_name, None)
        _tool_contracts.pop(function_name, None)
    if names:
        _defs_snapshot = [
            item
            for item in _defs_snapshot
            if str((item.get("function") or {}).get("name") or "") not in names
        ]
        _bump_tool_catalog_generation()


async def _start_configured_server_unlocked(alias: str, cfg: dict) -> None:
    """Start one approved server and register its discovered tool contracts."""
    from security.extensions import mcp_descriptor, mcp_registration_is_approved

    if alias in _host_reserved_servers:
        return
    selection = _parse_tool_selection(cfg)

    registration_descriptor = mcp_descriptor(alias, cfg)
    if not mcp_registration_is_approved(registration_descriptor):
        raise PermissionError("registration approval is required")

    transport = _resolve_transport(cfg)
    if transport == "stdio":
        if not str(cfg.get("command") or "").strip():
            raise ValueError("stdio transport requires command")
        srv = _make_stdio_connector(alias, cfg)
    elif transport == "sse":
        if not str(cfg.get("url") or "").strip():
            raise ValueError("SSE transport requires url")
        srv = _make_sse_connector(alias, cfg)
    elif transport == "streamable-http":
        if not _streamable_url(cfg):
            raise ValueError("Streamable HTTP transport requires url")
        srv = _make_streamable_connector(alias, cfg)
    else:
        raise ValueError("unknown transport")

    _tool_selections[alias] = selection
    # Publish the connection, definitions and contracts together after discovery.
    # A reader on another thread must not observe tools without their connection.
    if hasattr(srv, "register_tools"):
        srv.register_tools = False
    try:
        await srv.start()
    except BaseException:
        _tool_selections.pop(alias, None)
        _remove_server_tools_unlocked(alias)
        await srv.stop()
        raise

    with _mcp_tool_state_lock:
        srv._registered_plugin_id = getattr(cfg, "plugin_id", "")
        _servers[alias] = srv
        _server_registration_descriptors[alias] = registration_descriptor
        if hasattr(srv, "_tools"):
            _register_tools_globally(alias, srv._tools)
        if hasattr(srv, "register_tools"):
            srv.register_tools = True
        for function_name, pair in list(_fname_to_tool.items()):
            if pair[0] == alias:
                _tool_contracts[function_name] = _tool_contract_from_config(cfg, pair[1])
    logger.info(
        "MCP: server `%s` OK transport=%s mapped_tools=%s",
        alias,
        getattr(srv, "transport_label", "?"),
        sum(1 for pair in _fname_to_tool.values() if pair[0] == alias),
    )


async def reserve_server_for_host(
    alias: str, reserved: bool, *, view: Optional[Callable[[], Dict[str, Any]]] = None,
) -> None:
    """Give a host provider exclusive transport/catalog ownership of one alias."""
    async def change():
        global _loaded_signature, _signature_cache
        async with _start_lock:
            if reserved:
                _host_reserved_servers.add(alias)
                if view is not None:
                    _host_server_views[alias] = view
                previous = _servers.pop(alias, None)
                if previous is not None:
                    await previous.stop()
                _remove_server_tools_unlocked(alias)
                _server_registration_descriptors.pop(alias, None)
            else:
                _host_reserved_servers.discard(alias)
                _host_server_views.pop(alias, None)
            _loaded_signature = None
            _signature_cache = None
    await _run_on_mcp_loop(change())


async def _force_reload_impl() -> None:
    """写入新配置后调用：关闭连接并于下次 ensure_started 重建。"""
    global _loaded_signature, _signature_cache
    async with _start_lock:
        await _shutdown_servers_unlocked()
        _loaded_signature = None
        _signature_cache = None


async def force_reload() -> None:
    await _run_on_mcp_loop(_force_reload_impl())


async def shutdown_mcp() -> None:
    """Close transports on their owning loop without starting a cold runtime."""
    if _mcp_loop is not None and _mcp_loop.is_running():
        await _run_on_mcp_loop(_force_reload_impl())


async def _reload_plugin_impl(plugin_id: str) -> None:
    """Invalidate one plugin's transports while retaining unrelated connections."""
    global _loaded_signature, _signature_cache
    prefix = plugin_id + "/"
    async with _start_lock:
        aliases = {alias for alias in (
            set(_servers) | set(_server_config_signatures) | set(_server_start_errors)
            | {pair[0] for pair in _fname_to_tool.values()}
        ) if alias.startswith(prefix)}
        stopped = []
        for alias in aliases:
            previous = _servers.pop(alias, None)
            with _mcp_tool_state_lock:
                _remove_server_tools_unlocked(alias)
            _server_config_signatures.pop(alias, None)
            _server_retry_state.pop(alias, None)
            _server_registration_descriptors.pop(alias, None)
            _server_start_errors.pop(alias, None)
            if previous is not None:
                stopped.append(previous.stop())
        _loaded_signature = None
        _signature_cache = None
        if stopped:
            results = await asyncio.gather(*stopped, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning("Plugin MCP stop failed id=%s: %s", plugin_id, result)


def has_plugin_servers(plugin_id: str) -> bool:
    """Return whether MCP runtime currently tracks any server for ``plugin_id``."""
    prefix = str(plugin_id or "").strip() + "/"
    if prefix == "/":
        return False
    with _mcp_tool_state_lock:
        tool_aliases = {pair[0] for pair in tuple(_fname_to_tool.values())}
    aliases = (
        set(tuple(_servers))
        | set(tuple(_server_config_signatures))
        | set(tuple(_server_start_errors))
        | tool_aliases
    )
    return any(alias.startswith(prefix) for alias in aliases)


async def reload_plugin(plugin_id: str) -> None:
    await _run_on_mcp_loop(_reload_plugin_impl(plugin_id))


def _server_configuration_signature(alias: str, cfg: Any) -> str:
    owner = getattr(cfg, "plugin_id", "")
    # Legacy aliases still participate in cache invalidation, never authorization.
    namespace = alias.split("/", 1)[0] if "/" in alias else ""
    owner_signature = _plugin_mcp_content_signatures.get(owner or namespace, "")
    return hashlib.sha256(json.dumps(
        {"config": cfg, "owner": owner, "owner_content": owner_signature}, sort_keys=True, default=str,
    ).encode("utf-8")).hexdigest()


async def _ensure_started_impl() -> None:
    from runtime_lifecycle import is_draining
    if is_draining():
        return
    global _loaded_signature
    if not _MCP_IMPORT_OK:
        return
    async with _start_lock:
        if _loaded_signature is None and not _servers:
            _server_retry_state.clear()
            _server_config_signatures.clear()
        sig = _compute_config_signature_cached()
        now = time.monotonic()
        retry_due = any(now >= retry_at for _attempts, retry_at in _server_retry_state.values())
        disconnected = any(
            callable(getattr(server, "connection_status", None))
            and not server.connection_status().get("connected")
            and alias not in _server_retry_state
            for alias, server in tuple(_servers.items())
        )
        if sig == _loaded_signature and not retry_due and not disconnected:
            return
        servers_cfg, err = _load_servers_dict_from_config()
        configured = {str(alias): cfg for alias, cfg in (servers_cfg or {}).items()}
        fingerprints = {
            alias: _server_configuration_signature(alias, cfg)
            for alias, cfg in configured.items()
        }
        # Plugin code changes can change the aggregate signature without changing
        # any MCP transport. Retain each unchanged connection and tool generation.
        stop = []
        for alias in set(_servers) | set(_server_config_signatures):
            if (alias not in configured or alias in _host_reserved_servers
                    or _server_config_signatures.get(alias) != fingerprints.get(alias)):
                previous = _servers.pop(alias, None)
                with _mcp_tool_state_lock:
                    _remove_server_tools_unlocked(alias)
                _server_start_errors.pop(alias, None)
                _server_config_signatures.pop(alias, None)
                _server_retry_state.pop(alias, None)
                _server_registration_descriptors.pop(alias, None)
                if previous is not None:
                    stop.append(previous.stop())
        if stop:
            await asyncio.gather(*stop, return_exceptions=True)
        if not configured:
            _loaded_signature = sig
            if err:
                logger.info("MCP: skipped (%s)", err)
            elif _last_config_error:
                logger.info("MCP: skipped (%s)", _last_config_error)
            else:
                logger.info("MCP: no config (`mcp_servers.json` / MCP_SERVERS_JSON)")
            return

        async def start_one(alias: str, cfg: Any) -> None:
            if alias in _host_reserved_servers:
                return
            fingerprint = fingerprints[alias]
            server = _servers.get(alias)
            status = getattr(server, "connection_status", None)
            if (server is not None and _server_config_signatures.get(alias) == fingerprint
                    and (not callable(status) or status().get("connected"))):
                return
            attempts, retry_at = _server_retry_state.get(alias, (0, 0.0))
            if _server_config_signatures.get(alias) == fingerprint and time.monotonic() < retry_at:
                return
            _server_config_signatures[alias] = fingerprint
            if not isinstance(cfg, dict):
                error = "server configuration must be an object"
                _server_start_errors[str(alias)] = error
                logger.warning("MCP: skip server `%s` (%s)", alias, error)
                return
            previous = _servers.pop(alias, None)
            if previous is not None:
                with _mcp_tool_state_lock:
                    _remove_server_tools_unlocked(alias)
                await previous.stop()
            try:
                await _start_configured_server_unlocked(str(alias), cfg)
                _server_start_errors.pop(alias, None)
                _server_retry_state.pop(alias, None)
            except Exception as e:
                _server_start_errors[str(alias)] = str(e)
                attempts += 1
                initial = max(0.1, float(os.getenv("MCP_RETRY_INITIAL_SECONDS", "1")))
                maximum = max(initial, float(os.getenv("MCP_RETRY_MAX_SECONDS", "60")))
                delay = min(maximum, initial * 2 ** min(attempts - 1, 16))
                _server_retry_state[alias] = (attempts, time.monotonic() + delay)
                logger.warning("MCP: failed to start `%s`: %s", alias, e)
        # A slow server does not delay discovery/publication of healthy siblings.
        await asyncio.gather(*(start_one(alias, cfg) for alias, cfg in configured.items()))
        _loaded_signature = sig


async def ensure_started() -> None:
    await _run_on_mcp_loop(_ensure_started_impl())


def mcp_started() -> bool:
    """True once configured servers finished their (re)discovery pass.

    Cheap, non-blocking check: callers that must not wait on stdio startup
    (which can take the full startup timeout) can use this to skip the MCP
    catalog section for one request; a later registration bump invalidates
    their caches through the normal revision path.
    """
    return _MCP_IMPORT_OK and _loaded_signature is not None


async def _register_server_impl(alias: str) -> Dict[str, Any]:
    if not _MCP_IMPORT_OK:
        raise RuntimeError("Python package `mcp` is not installed")
    async with _start_lock:
        servers_cfg, _ = _load_servers_dict_from_config()
        cfg = (servers_cfg or {}).get(alias) if isinstance(servers_cfg, dict) else None
        if not isinstance(cfg, dict):
            raise KeyError(alias)

        if alias in _host_reserved_servers:
            return next(row for row in list_configured_servers() if row["server"] == alias)

        previous = _servers.pop(alias, None)
        if previous is not None:
            await previous.stop()
        _remove_server_tools_unlocked(alias)
        _server_start_errors.pop(alias, None)
        try:
            await _start_configured_server_unlocked(alias, cfg)
            _server_config_signatures[alias] = _server_configuration_signature(alias, cfg)
            _server_retry_state.pop(alias, None)
        except Exception as exc:
            _server_start_errors[alias] = str(exc)
            logger.warning("MCP: manual registration failed `%s`: %s", alias, exc)

        rows = [row for row in list_configured_servers() if row["server"] == alias]
        return rows[0] if rows else {"server": alias, "connected": False, "discovered": False, "tool_count": 0}


async def register_server(alias: str) -> Dict[str, Any]:
    """Retry connection and tool registration for one configured MCP server."""
    name = str(alias or "").strip()
    if not name:
        raise ValueError("MCP server name is required")
    return await _run_on_mcp_loop(_register_server_impl(name))


async def get_tool_definitions() -> List[Dict[str, Any]]:
    await ensure_started()
    disabled = _load_disabled_mcp_tools()
    return [
        d
        for d in _defs_snapshot
        if str((d.get("function") or {}).get("name") or "") not in disabled
    ]


async def get_published_tool_definitions() -> List[Dict[str, Any]]:
    """Read a published catalog without waiting for startup or rediscovery."""
    if not _MCP_IMPORT_OK or not _enabled_flag():
        return []
    schedule_mcp_startup_refresh()
    unapproved = _unapproved_published_servers()
    with _mcp_tool_state_lock:
        disabled = _load_disabled_mcp_tools()
        if not _disabled_mcp_tools_loaded:
            return []
        return [d for d in _defs_snapshot
                if str((d.get("function") or {}).get("name") or "") not in disabled
                and _fname_to_tool.get(str((d.get("function") or {}).get("name") or ""), ("", ""))[0] not in unapproved]


def _unapproved_published_servers() -> frozenset[str]:
    """Check current trust decisions using already-hashed registration descriptors."""
    from security.extensions import extension_registration_approval_enabled, mcp_registration_is_approved

    if not extension_registration_approval_enabled():
        return frozenset()
    return frozenset(alias for alias, descriptor in tuple(_server_registration_descriptors.items())
                     if not mcp_registration_is_approved(descriptor))


async def get_tool_catalog_revision() -> tuple[int, str, tuple[str, ...]]:
    """Return the cheap revision used by the per-run combined registry cache.

    Deliberately non-blocking: it never waits for MCP server startup (a stdio
    server may take up to its full startup timeout, and the MCP loop may be
    busy with a hung server).  While servers have not finished starting, the
    revision reflects the current (possibly empty) catalog and a background
    startup refresh is scheduled; a late registration bumps the generation
    and invalidates caches through the normal path.
    """
    if not _MCP_IMPORT_OK:
        with _mcp_tool_state_lock:
            disabled = tuple(sorted(_load_disabled_mcp_tools()))
        return (0, "", disabled)
    schedule_mcp_startup_refresh()
    with _mcp_tool_state_lock:
        disabled = tuple(sorted(_load_disabled_mcp_tools()))
        state_available = _disabled_mcp_tools_loaded
    signature = (str(_loaded_signature or "") or ("starting" if _startup_refresh_scheduled else "")) if _enabled_flag() else "disabled"
    if not state_available:
        signature += "|tool-state-unavailable"
    unapproved = _unapproved_published_servers()
    if unapproved:
        signature += "|unapproved:" + hashlib.sha256("\n".join(sorted(unapproved)).encode("utf-8")).hexdigest()
    return int(_tool_catalog_generation), signature, disabled


_startup_refresh_scheduled = False
_startup_refresh_last_scheduled = float("-inf")


def catalog_refresh_pending() -> bool:
    with _mcp_tool_state_lock:
        return _startup_refresh_scheduled


def schedule_mcp_startup_refresh() -> None:
    """Fire-and-forget ensure_started on the MCP loop (never blocks callers)."""
    global _startup_refresh_scheduled, _startup_refresh_last_scheduled
    with _mcp_tool_state_lock:
        if _startup_refresh_scheduled:
            return
        now = time.monotonic()
        if _loaded_signature is not None and now - _startup_refresh_last_scheduled < _SIGNATURE_CACHE_TTL_SEC:
            return
        _startup_refresh_last_scheduled = now
        _startup_refresh_scheduled = True

    def _release(_future: Any = None) -> None:
        global _startup_refresh_scheduled
        with _mcp_tool_state_lock:
            _startup_refresh_scheduled = False
        if _future is not None and not _future.cancelled():
            try:
                _future.result()
            except Exception:
                logger.warning("MCP background catalog refresh failed", exc_info=True)

    try:
        loop = _get_mcp_loop()
        future = asyncio.run_coroutine_threadsafe(_ensure_started_impl(), loop)
        future.add_done_callback(_release)
    except Exception:
        _release()


def _host_mcp_views() -> Dict[str, Dict[str, Any]]:
    """Read host-owned connections for display without registering a second route."""
    views = {}
    for alias in tuple(_host_reserved_servers):
        reader = _host_server_views.get(alias)
        if reader is None:
            views[alias] = {"managed_by": "host"}
            continue
        try:
            views[alias] = dict(reader())
        except Exception as exc:
            views[alias] = {"managed_by": "host", "error": str(exc)}
    return views


def list_registered_tools() -> List[Dict[str, Any]]:
    """Return the currently registered MCP tools for UI display."""
    disabled = _load_disabled_mcp_tools()
    descriptions = {
        str(d.get("function", {}).get("name") or ""): str(
            d.get("function", {}).get("description") or ""
        )
        for d in _defs_snapshot
    }
    pinned = get_pinned_tool_names()
    with _mcp_tool_state_lock:
        registered = tuple(_fname_to_tool.items())
    tools = [
        {
            "function_name": fname,
            "server": alias,
            "tool_name": orig_name,
            "description": descriptions.get(fname, ""),
            "enabled": fname not in disabled,
            "pinned": fname in pinned,
        }
        for fname, (alias, orig_name) in registered
        if alias not in _host_reserved_servers
    ]
    for alias, view in _host_mcp_views().items():
        for tool in view.get("tools", ()):
            tools.append({**tool, "server": alias, "managed_by": view.get("managed_by", "host")})
    tools.sort(key=lambda item: (str(item["server"]).lower(), str(item["tool_name"]).lower()))
    return tools


def list_configured_servers() -> List[Dict[str, Any]]:
    """Return every configured MCP server, including ones with no discovered tools."""
    servers_cfg, _ = _load_servers_dict_from_config()
    configured = servers_cfg if isinstance(servers_cfg, dict) else {}
    tool_counts: Dict[str, int] = {}
    with _mcp_tool_state_lock:
        registered = tuple(_fname_to_tool.values())
    for alias, _tool_name in registered:
        tool_counts[alias] = tool_counts.get(alias, 0) + 1

    aliases = set(str(alias) for alias in configured)
    aliases.update(str(alias) for alias in _servers)
    aliases.update(tool_counts)
    host_views = _host_mcp_views()
    aliases.update(host_views)
    servers = []
    for alias in sorted(aliases, key=str.lower):
        cfg = configured.get(alias)
        tool_count = int(tool_counts.get(alias, 0))
        row = {
            "server": alias,
            "transport": _resolve_transport(cfg) if isinstance(cfg, dict) else "",
            "connected": alias in _servers,
            "discovered": tool_count > 0,
            "tool_count": tool_count,
            "error": str(_server_start_errors.get(alias) or ""),
        }
        if alias in host_views:
            view = host_views[alias]
            row.update({
                "managed_by": view.get("managed_by", "host"),
                "connected": bool(view.get("connected")),
                "discovered": bool(view.get("discovered")),
                "tool_count": int(view.get("tool_count", 0)),
                "error": str(view.get("error") or ""),
            })
        servers.append(row)
    return servers


def format_call_tool_result(result: Any, *, image_enabled: bool = False, model: str = "", attachment_store=None, image_source=None):
    from attachments import get_attachment_store, SaveImageAttachment, AttachmentError
    from attachments.encoding import decode_base64, encoded_base64_length
    from attachments.content import redact_image_payloads

    def field(obj, name, default=None):
        return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)

    if result is None:
        return ""
    parts, inputs, positions = [], [], []
    if field(result, "isError", False):
        parts.append({"type": "text", "text": "MCP tool returned an error."})
    admission_error = None
    store = attachment_store or get_attachment_store()
    for block in field(result, "content", []) or []:
        kind = field(block, "type")
        if kind == "text":
            parts.append({"type": "text", "text": redact_image_payloads(str(field(block, "text", "") or ""))})
        elif kind == "image":
            media = str(field(block, "mimeType", "") or "")
            positions.append(len(parts))
            if not image_enabled:
                parts.append({"type": "text", "text": f'[image unavailable: {media}; model "{model}" does not declare image input; raw image data remains available to programmatic callers]'})
                continue
            parts.append({"type": "text", "text": "[image unavailable]"})
            try:
                encoded = field(block, "data", "")
                if len(encoded) > encoded_base64_length(store.limits.max_image_bytes):
                    raise AttachmentError("Image exceeds byte limit", "IMAGES_TOO_LARGE")
                data = decode_base64(encoded)
                store.validate_image(data, media)
                inputs.append(SaveImageAttachment(data, media, source=image_source))
            except (AttachmentError, TypeError) as exc:
                admission_error = getattr(exc, "code", "UNSUPPORTED_IMAGE_TYPE")
        elif kind == "resource":
            resource = field(block, "resource")
            text = field(resource, "text") or f'[resource: {field(resource, "uri", "")}]'
            parts.append({"type": "text", "text": redact_image_payloads(str(text))})
        else:
            parts.append({"type": "text", "text": f"[MCP content: {kind or 'unknown'}]"})
    if image_enabled and positions:
        try:
            if admission_error:
                raise AttachmentError("Image batch rejected", admission_error)
            refs = store.save_images_sync(inputs)
            for position, ref in zip(positions, refs):
                parts[position] = {"type": "image", "attachment": ref}
        except Exception as exc:
            code = getattr(exc, "code", "ATTACHMENT_WRITE_FAILED")
            for position in positions:
                parts[position] = {"type": "text", "text": f"[image unavailable: {code}; entire image batch rejected]"}
    if any(p["type"] == "image" for p in parts):
        return parts
    return "\n".join(p["text"] for p in parts).strip()


async def invoke_tool_by_fname(
    function_name: str,
    arguments: Dict[str, Any],
    *,
    work_dir: str = "",
    require_worktree_isolation: bool = False,
    image_enabled: bool = False,
    model: str = "",
    return_outcome: bool = False,
    session_id: str = "",
    run_id: str = "",
    tool_call_id: str = "",
) -> Any:
    if function_name not in _fname_to_tool:
        await ensure_started()
    return await _run_on_mcp_loop(
        _invoke_tool_by_fname_impl(
            function_name,
            arguments,
            work_dir=work_dir,
            require_worktree_isolation=require_worktree_isolation,
            image_enabled=image_enabled,
            model=model,
            return_outcome=return_outcome,
            session_id=session_id, run_id=run_id, tool_call_id=tool_call_id,
        )
    )


async def _invoke_tool_by_fname_impl(
    function_name: str,
    arguments: Dict[str, Any],
    *,
    work_dir: str = "",
    require_worktree_isolation: bool = False,
    image_enabled: bool = False,
    model: str = "",
    return_outcome: bool = False,
    session_id: str = "",
    run_id: str = "",
    tool_call_id: str = "",
) -> Any:
    def failure(code, message, *, content=None, timed_out=False):
        return ToolOutcome.failed(code, message, content=message if content is None else content,
            metadata={"tool_status": {"source": "mcp_protocol", "timed_out": timed_out}}) if return_outcome else message

    if not _enabled_flag():
        return failure("mcp_disabled", "Error: MCP is disabled.")
    pair = _fname_to_tool.get(function_name)
    if not pair:
        return failure("mcp_unknown_tool", f"Error: unknown MCP tool `{function_name}`.")
    if not is_mcp_tool_enabled(function_name):
        return failure("mcp_tool_disabled", f"Error: MCP tool `{function_name}` is disabled.")
    alias, orig = pair
    if alias in _unapproved_published_servers():
        return failure("mcp_registration_unapproved", f"Error: MCP server `{alias}` registration approval is required.")
    contract = get_tool_contract(function_name)
    call_arguments = dict(arguments or {})
    if require_worktree_isolation:
        if not contract.get("declared") or not contract.get("effect"):
            return failure("mcp_isolation_contract_missing",
                f"Error: MCP tool `{function_name}` is blocked in a managed worktree "
                "because it does not declare an effect/resource isolation contract."
            )
        effect = str(contract.get("effect") or "")
        if effect == "workspace_write":
            if not contract.get("worktree_compatible"):
                return failure("mcp_worktree_incompatible",
                    f"Error: MCP tool `{function_name}` declares workspace writes but "
                    "does not declare worktree compatibility."
                )
            root_argument = str(contract.get("workspace_root_argument") or "")
            if not root_argument:
                return failure("mcp_workspace_argument_missing",
                    f"Error: MCP tool `{function_name}` requires a "
                    "workspace_root_argument for worktree isolation."
                )
            call_arguments[root_argument] = str(Path(work_dir).resolve())
        elif effect not in {"read", "external_write"}:
            return failure("mcp_unsupported_effect",
                f"Error: MCP tool `{function_name}` has unsupported effect "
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
                except ValueError:
                    return failure("mcp_path_outside_worktree",
                        f"Error: MCP argument `{argument_name}` escapes the managed "
                        "worktree."
                    )
            call_arguments[argument_name] = str(candidate)
    srv = _servers.get(alias)
    if srv is None:
        return failure("mcp_server_unavailable", f"Error: MCP server `{alias}` is not running.")
    if getattr(srv, "_task", None) is None or srv._task.done():
        try:
            await srv._restart()
        except Exception as e:
            return failure("mcp_reconnect_error", f"Error: MCP server `{alias}` reconnect failed: {e}")
    t0 = time.perf_counter()
    meta = None
    try:
        if getattr(srv, "host_context", False) is True:
            import mcp_host_context
            meta = mcp_host_context.issue(alias, orig, call_arguments,
                session_id=session_id, run_id=run_id, tool_call_id=tool_call_id)
        raw = await srv.call_tool(orig, call_arguments, **({"meta": meta} if meta else {}))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        raw_dump = (
            _serialize_call_tool_result_for_log(raw)
            if log_safety.payload_enabled()
            else _summarize_call_tool_result_for_log(raw)
        )
        is_error = raw.get("isError", False) if isinstance(raw, dict) else getattr(raw, "isError", False)
        logger.info(
            "MCP call_%s server=%s transport=%s tool=%s fname=%s elapsed_ms=%.2f raw=%s",
            "tool_error" if is_error else "ok",
            alias,
            getattr(srv, "transport_label", "?"),
            orig,
            function_name,
            elapsed_ms,
            raw_dump,
        )
        content = format_call_tool_result(raw, image_enabled=image_enabled, model=model)
        if not return_outcome:
            return content
        if is_error:
            return failure("mcp_tool_error", "MCP server reported isError=true", content=content)
        return ToolOutcome.completed(content, metadata={"tool_status": {"source": "mcp_protocol"}})
    except Exception as e:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        logger.warning(
            "MCP call_fail server=%s tool=%s fname=%s elapsed_ms=%.2f err=%s",
            alias,
            orig,
            function_name,
            elapsed_ms,
            log_safety.error_text(e),
        )
        timed_out = isinstance(e, TimeoutError)
        return failure("mcp_call_timed_out" if timed_out else "mcp_invocation_error",
            f"MCP tool error ({function_name}): {e}", timed_out=timed_out)
    finally:
        if meta:
            mcp_host_context.revoke(meta)
