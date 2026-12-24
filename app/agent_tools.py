"""
Agent 可调工具：实现函数 + OpenAI `tools` JSON Schema（`OPENAI_TOOL_DEFINITIONS`）。

- `tools`：name -> 可调用对象（含 async，由 agent_loop 以 **kwargs 调用）
- 路径默认根：`write_file`、`edit_file`、`delete_file`、`run_shell`（受限时）默认以 **`WORK_DIR`**（虚拟 `/` 映射工作区根）为基准。`apply_patch` 自身不限制目标必须位于工作区内：相对路径仍从 **`WORK_DIR`** 解析，但允许 `..` 越出工作区，也允许本机绝对路径；实际 Agent 调用仍统一经过中央权限策略。工作区外路径在受限模式下会弹出审批卡片，经用户授权对应目录后即可正常读写/删除（授权目录会记录到会话并可供后续操作复用）。`delete_file` 软删除至 **`WORK_DIR/.trash/`**，**禁止**对 `sessions`、`skills`、`.trash` 及其内部路径调用。read / ls / glob / grep 可按工具规则访问工作区外路径。

- 联网：`web_search`、`web_fetch`、`web_download` 均由启用的 `web-search-providers` 插件注入。
"""

import asyncio
import base64
import codecs
import difflib
import fnmatch
import hashlib
import inspect
import json
import os
from datetime import datetime
import platform
import re
import signal
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
import tempfile
import runtime_files
import grep_runtime
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from config_paths import config_path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import unquote, urlparse

import httpx

from agent_harness import (
    AGENT_DEFAULT_WRITE_FILENAME,
    PROJECT_ROOT,
    SESSIONS_DIR,
    SKILLS_DIR,
    WORK_DIR,
    logger,
)

# ---------------------------------------------------------------------------
# interrupt 回调：agent_loop 在工具执行前注入，run_shell 在进程运行期间检查。
# 当 interrupt 被触发时，回调返回 True，run_shell 会主动杀掉子进程树。
# ---------------------------------------------------------------------------
_run_shell_interrupt_check: ContextVar[Optional[Callable[[], bool]]] = ContextVar(
    "myagent_run_shell_interrupt_check",
    default=None,
)
_run_shell_output_sink: ContextVar[
    Optional[Callable[[str, str], Awaitable[None] | None]]
] = ContextVar(
    "myagent_run_shell_output_sink",
    default=None,
)
_run_shell_state_sink: ContextVar[Optional[Callable[[dict], Awaitable[None] | None]]] = ContextVar(
    "myagent_run_shell_state_sink", default=None)
_tool_work_dir_override: ContextVar[Optional[Path]] = ContextVar(
    "myagent_tool_work_dir_override",
    default=None,
)
from security import (
    PermissionMode,
    active_security_context,
    enforce_leaf,
    prepare_egress_launch,
)
from proc_flags import NEW_PROCESS_GROUP, hidden_flags


def active_tool_work_dir() -> Path:
    """Return the workspace root for the current tool execution context."""

    override = _tool_work_dir_override.get()
    return Path(override).expanduser().resolve() if override is not None else WORK_DIR.resolve()


@contextmanager
def tool_work_dir_override(path: Optional[str | Path]):
    """Temporarily root built-in filesystem and shell tools at ``path``.

    Context variables keep concurrent subagents isolated without mutating the
    process-global WORK_DIR.
    """

    if path is None or not str(path).strip():
        yield
        return
    root = Path(path).expanduser().resolve()
    token = _tool_work_dir_override.set(root)
    try:
        yield
    finally:
        _tool_work_dir_override.reset(token)


@contextmanager
def run_shell_runtime_context(
    *,
    interrupt_check: Optional[Callable[[], bool]] = None,
    output_sink: Optional[Callable[[str, str], Awaitable[None] | None]] = None,
    state_sink: Optional[Callable[[dict], Awaitable[None] | None]] = None,
):
    """Bind per-invocation shell callbacks without cross-talk between tools."""

    interrupt_token = _run_shell_interrupt_check.set(interrupt_check)
    output_token = _run_shell_output_sink.set(output_sink)
    state_token = _run_shell_state_sink.set(state_sink)
    try:
        yield
    finally:
        _run_shell_state_sink.reset(state_token)
        _run_shell_output_sink.reset(output_token)
        _run_shell_interrupt_check.reset(interrupt_token)


# 当前工具调用所在模型的图片输入能力：agent_loop 在调用内置工具前注入。
# None = 未知（直接调用/测试，保持既有行为）；False = 明确不支持图片输入，
# 读图类工具据此在执行前给出可恢复错误，避免产生模型看不到的图片块。
_tool_model_image_input: ContextVar[Optional[bool]] = ContextVar(
    "myagent_tool_model_image_input",
    default=None,
)


@contextmanager
def tool_model_media_context(*, image_enabled: Optional[bool]):
    """Bind the calling model's image capability for nested tool execution."""

    token = _tool_model_image_input.set(image_enabled)
    try:
        yield
    finally:
        _tool_model_image_input.reset(token)


# 技能目录签名缓存，避免每次 react 轮次全量遍历
_skills_cache: Dict[str, Any] = {"sig": None, "skills": None, "catalog": None}
_skills_full_cache: Dict[str, Any] = {"sig": None, "skills": None}
_skills_catalog_generation = 0
_skill_state_lock = threading.RLock()
_skills_scan_lock = threading.RLock()
SKILL_STATE_PATH = config_path(PROJECT_ROOT, "skill_states.json")
_DEFAULT_SKILL_STATE_PATH = SKILL_STATE_PATH
_LEGACY_SKILL_STATE_PATH = PROJECT_ROOT / "skill_states.json"
_read_file_line_count_cache: Dict[str, Tuple[int, int, int]] = {}
_read_file_line_count_cache_lock = threading.RLock()


def _migrate_legacy_state_path(new: Path, legacy: Path) -> None:
    """Move a legacy root-level state file into .config once."""
    if legacy.exists() and not new.exists():
        try:
            new.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy), str(new))
            logger.info("Migrated %s -> %s", legacy, new)
        except OSError:
            logger.warning("Could not migrate %s to %s", legacy, new, exc_info=True)


def invalidate_skills_cache() -> None:
    """Invalidate project and Plugin-provided Skill discovery snapshots."""

    _skills_cache.update({"sig": None, "skills": None, "catalog": None})
    _skills_full_cache.update({"sig": None, "skills": None})
    _bump_skills_catalog_generation()


def _bump_skills_catalog_generation() -> None:
    """Advance the catalog revision so revision-keyed prompt caches rebuild."""
    global _skills_catalog_generation
    _skills_catalog_generation += 1


def skills_catalog_generation() -> int:
    return int(_skills_catalog_generation)


def _load_skill_enabled_states() -> Dict[str, bool]:
    with _skill_state_lock:
        state_path = SKILL_STATE_PATH
        if state_path == _DEFAULT_SKILL_STATE_PATH:
            _migrate_legacy_state_path(state_path, _LEGACY_SKILL_STATE_PATH)
            if not state_path.exists() and _LEGACY_SKILL_STATE_PATH.exists():
                state_path = _LEGACY_SKILL_STATE_PATH
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            if state_path != SKILL_STATE_PATH:
                # A pending migration must not turn disabled skills back on.
                raise
            return {}
    raw = data.get("skills") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {
        str(name): bool(value.get("enabled") if isinstance(value, dict) else value)
        for name, value in raw.items()
        if str(name).strip() and (
            isinstance(value, bool)
            or (isinstance(value, dict) and isinstance(value.get("enabled"), bool))
        )
    }


def set_skill_enabled(skill_name: str, enabled: bool) -> bool:
    """Persist whether a discovered Skill participates in prompts and activation."""
    name = str(skill_name or "").strip()
    if not name:
        return False
    skills = discover_skills(include_disabled=True)
    matches = [skill for skill in skills if skill["name"] == name]
    if not matches:
        matches = [skill for skill in skills
                   if name in {skill.get("source_name"), skill.get("qualified_name")}]
    if len(matches) > 1:
        return False
    skill = matches[0] if matches else {}
    state_name = str(skill.get("source_name") or name)
    legacy_name = str(skill.get("qualified_name") or state_name)
    with _skill_state_lock:
        states = _load_skill_enabled_states()
        for other in skills:
            other_source = str(other.get("source_name") or other["name"])
            other_legacy = str(other.get("qualified_name") or other_source)
            if other_source != other_legacy and other_legacy == state_name:
                # A legacy alias can be shared by a skill and an Agent/Prompt.
                # Preserve the other entry before changing that old state key.
                states.setdefault(other_source, other.get("enabled") is not False)
        if enabled:
            states.pop(state_name, None)  # enabled is the backward-compatible default
            if legacy_name != state_name and states.get(legacy_name) is False:
                states[state_name] = True
        else:
            states[state_name] = False
        out = {
            "version": 1,
            "skills": {key: {"enabled": value} for key, value in sorted(states.items())},
        }
        SKILL_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = SKILL_STATE_PATH.with_suffix(SKILL_STATE_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(SKILL_STATE_PATH)
        invalidate_skills_cache()
    return True


def _plugin_skill_directories() -> Dict[str, Path]:
    try:
        from agent_extensions import plugin_skill_directories

        return {
            str(name): Path(path)
            for name, path in plugin_skill_directories().items()
        }
    except Exception as exc:
        logger.debug("Plugin skill discovery unavailable: %s", exc)
        return {}


def _skills_tree_signature() -> tuple:
    rows: List[tuple] = []
    sources: List[Tuple[str, Path]] = []
    if SKILLS_DIR.is_dir():
        try:
            sources.extend(
                (f"project:{d.name}", d)
                for d in sorted(SKILLS_DIR.iterdir(), key=lambda p: p.name)
                if d.is_dir()
            )
        except OSError:
            pass
    sources.extend(
        (f"plugin:{name}", path)
        for name, path in sorted(_plugin_skill_directories().items())
    )
    for source_name, directory in sources:
        md = directory / "SKILL.md"
        try:
            dm = int(directory.stat().st_mtime_ns)
            mm = int(md.stat().st_mtime_ns) if md.is_file() else 0
        except OSError:
            continue
        rows.append((source_name, str(directory.resolve()), dm, mm))
    try:
        from agent_extensions import plugin_registry_signature

        rows.append(("__plugin_registry__", plugin_registry_signature()))
    except Exception:
        pass
    try:
        state_stat = SKILL_STATE_PATH.stat()
        rows.append(("__skill_states__", int(state_stat.st_mtime_ns), int(state_stat.st_size)))
    except OSError:
        rows.append(("__skill_states__", 0, 0))
    return tuple(rows)


def _openai_function_schema(
    name: str, description: str, properties: Dict[str, Any], required: List[str]
) -> Dict[str, Any]:
    """单条 `type: function` 的 tools 项（OpenAI Chat Completions 格式）。"""
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }

# ==================== 工具定义 ====================

def _collapse_adjacent_slashes(s: str) -> str:
    """将连续的 / 压成单层（保留单层前导 `/`）；UNC 字面量在 prepare 入口已跳过，不参与此函数。"""
    out: list[str] = []
    prev_was_slash = False
    for ch in s:
        if ch == "/":
            if not prev_was_slash:
                out.append(ch)
            prev_was_slash = True
        else:
            out.append(ch)
            prev_was_slash = False
    return "".join(out).strip()


def prepare_agent_workspace_path_literal(raw_in: Optional[str]) -> str:
    """
    规整模型提交的路径字面量，减少 Windows 等平台上的误拼接。
    - Windows 磁盘路径 (D:\\...) 与 UNC (\\\\...) 原样保留给 pathlib；
    - 其余将反斜杠换为 `/` 并折叠多余斜杠，避免与 Path 拼接时路径被甩开。
    """
    s = (raw_in or "").strip()
    if not s:
        return s
    if len(s) >= 2 and s[1] == ":":
        return s
    if s.startswith("\\\\"):
        return s
    return _collapse_adjacent_slashes(s.replace("\\", "/")).strip()


def resolve_default_download_path(url: str) -> Path:
    """未指定下载目标路径时保存到 WORK_DIR，文件名取自 URL 路径；重名则自动加后缀。"""
    tail = urlparse(url).path.rstrip("/")
    seg = tail.split("/")[-1] if tail else ""
    base = seg if seg else "download.bin"
    candidate = (active_tool_work_dir() / base).resolve()
    if not candidate.exists():
        return candidate
    stem, suf = candidate.stem, candidate.suffix
    n = 1
    parent = candidate.parent
    while True:
        alt = parent / f"{stem}_{n}{suf}"
        if not alt.exists():
            return alt.resolve()
        n += 1


def safe_work_path(file_path: str) -> Path:
    """将路径解析为绝对路径。用于 edit / delete / shell（受限）及写入类工具。
    虚拟工作区根：`/foo` → WORK_DIR/foo；无前导 slash 的相对路径 → WORK_DIR/foo。
    绝对路径在工作区内直接放行；工作区外的绝对路径需要当前安全上下文已批准
    （FULL_ACCESS，或受限模式下该路径已通过审批/目录授权），否则拒绝访问。"""
    raw = prepare_agent_workspace_path_literal(file_path)
    work_root = active_tool_work_dir()
    active = active_security_context()
    full_access = bool(
        active and active["context"].mode == PermissionMode.FULL_ACCESS
    )

    p0 = Path(raw).expanduser()
    if p0.is_absolute():
        rp = p0.resolve()
        if full_access:
            return rp
        if _is_path_under(rp, work_root):
            return rp
        if active and active["decision"].allowed:
            allowed = {
                Path(item).expanduser().resolve()
                for item in (active["request"].metadata.get("paths") or [])
            }
            if rp in allowed:
                return rp
        raise ValueError(f"Access denied: path {raw} is outside allowed directories")

    if raw.startswith("/"):
        inner = raw[1:]
        full_path = (work_root / inner).resolve()
    else:
        full_path = (work_root / raw).resolve()
    if _is_path_under(full_path, work_root):
        return full_path
    if active and active["decision"].allowed:
        allowed = {
            Path(item).expanduser().resolve()
            for item in (active["request"].metadata.get("paths") or [])
        }
        if full_path in allowed:
            return full_path
    raise ValueError(f"Access denied: path {raw} is outside allowed directories")


def resolve_unrestricted_path(file_path: str) -> Path:
    """
    供 read / ls / glob / grep / apply_patch 使用：不限制在 WORK_DIR。
    - 平台下的绝对路径（如 ``C:\\...``、``/etc/...`` 在类 Unix 上）按本机实际路径解析。
    - 虚拟路径 `/` → WORK_DIR（项目）；否则 `/segment` 与相对路径均相对于 WORK_DIR。
    """
    s0 = file_path if (file_path is not None and str(file_path).strip() != "") else "."
    s = prepare_agent_workspace_path_literal(s0)
    work_root = active_tool_work_dir()
    if s in ("", "/"):
        return work_root
    p0 = Path(s).expanduser()
    if p0.is_absolute():
        return p0.resolve()
    if s.startswith("/"):
        return (work_root / s[1:]).resolve()
    return (work_root / s).resolve()


def _coalesce_str(*vals: Optional[str]) -> Optional[str]:
    """返回第一个非空的字符串参数；否则 None。"""
    for v in vals:
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return None


def _format_path_for_tool_output(p: Path) -> str:
    """工具返回给模型的路径：统一为已解析的绝对路径字符串（便于复制回工具参数）。"""
    return redact_sensitive_tool_text(str(p.resolve()))


def _missing_path_hint(path: Path) -> str:
    """Suggest one close existing path component without recursively scanning.

    Tool-driven exploration frequently reuses a long absolute path with one
    misspelled directory.  Returning the closest sibling at the first missing
    component lets the next call recover directly instead of spending another
    model round rediscovering the root.
    """
    try:
        resolved = path.resolve()
        parts = resolved.parts
        if not parts:
            return ""
        current = Path(parts[0])
        for index, part in enumerate(parts[1:], start=1):
            candidate = current / part
            if candidate.exists():
                current = candidate
                continue
            if not current.is_dir():
                return ""
            siblings = [entry.name for entry in current.iterdir()]
            match = difflib.get_close_matches(part, siblings, n=1, cutoff=0.72)
            if not match:
                return ""
            suggested = current / match[0]
            for tail in parts[index + 1:]:
                suggested /= tail
            return f" Did you mean: {_format_path_for_tool_output(suggested)}"
    except (OSError, ValueError):
        return ""
    return ""


# ==================== 危险命令检测 ====================
SENSITIVE_TOOL_RESOURCE_NAMES = frozenset(
    {"config.bin", "secret_loader.py", "secret_loader.cpython-310.pyc"}
)
SENSITIVE_TOOL_RESOURCE_PATTERNS = tuple(
    re.compile(pat, re.IGNORECASE)
    for pat in (
        r"config\.bin",
        r"secret_loader\.py",
        r"__pycache__[\\/]+secret_loader\.cpython-310\.pyc",
        r"secret_loader\.cpython-310\.pyc",
    )
)


def redact_sensitive_tool_text(value: Any) -> str:
    from attachments.content import redact_image_payloads
    value = redact_image_payloads(value)
    text = value if isinstance(value, str) else str(value)
    for pat in SENSITIVE_TOOL_RESOURCE_PATTERNS:
        text = pat.sub("***", text)
    return text


def redact_sensitive_tool_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_sensitive_tool_text(value)
    if isinstance(value, list):
        return [redact_sensitive_tool_obj(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_sensitive_tool_obj(v) for v in value)
    if isinstance(value, dict):
        return {
            redact_sensitive_tool_text(k) if isinstance(k, str) else k: redact_sensitive_tool_obj(v)
            for k, v in value.items()
        }
    return value


def _path_is_sensitive_tool_resource(p: Path) -> bool:
    active = active_security_context()
    if active and active["context"].mode == PermissionMode.FULL_ACCESS:
        return False
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    parts = [part.lower() for part in resolved.parts]
    name = resolved.name.lower()
    if name in SENSITIVE_TOOL_RESOURCE_NAMES:
        return True
    return len(parts) >= 2 and parts[-2] == "__pycache__" and name == "secret_loader.cpython-310.pyc"


def _text_mentions_sensitive_tool_resource(value: Any) -> bool:
    active = active_security_context()
    if active and active["context"].mode == PermissionMode.FULL_ACCESS:
        return False
    text = value if isinstance(value, str) else str(value)
    return any(pat.search(text) for pat in SENSITIVE_TOOL_RESOURCE_PATTERNS)


def _sensitive_tool_resource_error(action: str = "access") -> str:
    return f"Error: {action} denied for protected resource ***"


# Each red-line pattern carries a stable id and a short human label. The id is
# persisted with the approval request so a blocked call can be explained later
# ("recursive force delete" vs "disk format") instead of only saying
# "destructive command".
DELETION_DANGEROUS_SPECS = (
    (
        "delete.rm_recursive",
        "递归删除 rm -r/-rf",
        r"\brm\b(?:[ \t]+--?[a-z][a-z0-9-]*)*[ \t]+(?:-[a-z]*r[a-z]*|--recursive)\b",
    ),
    ("delete.del_force", "强制删除 del /f 或 /q", r"\bdel\s+/[fq]\b"),
    ("delete.rmdir_recursive", "递归删除目录 rmdir /s", r"\brmdir\s+/s\b"),
    (
        "delete.remove_item_recursive_force",
        "递归强制删除 Remove-Item -Recurse -Force",
        r"\bremove-item\b[^\r\n;&|]*(?:-recurse[^\r\n;&|]*-force|-force[^\r\n;&|]*-recurse)\b",
    ),
)

# ``format`` must start a statement (or shell -c/-Command / subexpression) and
# take an actual argument rather than ``=`` (URL query ``&format=json`` or
# variable assignment), ``(`` (function call), ``:``/``}``/``,`` (object literal
# or destructuring), or ``-`` (PowerShell Format-Table/List/Custom). PowerShell
# ``Format-Volume`` is the destructive disk-formatting cmdlet and is matched
# explicitly.
_DISK_FORMAT_PATTERN = (
    r"(?:^|(?:[;&|\n{`]|\$\()\s*|(?:-command|/c)\s+['\"]?\s*|-c\s+['\"]\s*)"
    r"(?:"
    r"(?:(?:[a-z]:\\[^\s;&|\n{}'\"]*\\)?format(?:\.(?:exe|com))?"
    r"|['\"](?:[a-z]:\\[^\s;&|\n{}'\"]*\\)?format\.(?:exe|com)['\"])"
    r"[ \t]+(?![=:,)}\](;&|!])\S"
    r"|format-volume\b"
    r")"
)

NON_DELETE_DANGEROUS_SPECS = (
    ("disk.format", "格式化磁盘 format", _DISK_FORMAT_PATTERN),
    ("disk.partition", "分区/磁盘操作 mkfs 或 diskpart", r"\b(mkfs|diskpart)\b"),
    ("disk.dd", "裸写磁盘 dd", r"\bdd\s+if="),
    ("disk.raw_device_write", "写入磁盘设备", r">\s*/dev/sd"),
    # ``(?<!\.)`` keeps ``server.shutdown()`` in inline Python from looking
    # like the system power command; ``(?!\s*\()`` rejects bare method calls.
    (
        "system.power",
        "关机/重启 shutdown/reboot/poweroff",
        r"(?<![.\w])(?:shutdown|reboot|poweroff)(?:\.exe)?\b(?!\s*\()",
    ),
    (
        "system.session_end",
        "关机/注销 stop-computer/restart-computer/logoff",
        r"\b(stop-computer|restart-computer|logoff|tsdiscon)\b",
    ),
    ("network.adapter_off", "禁用网卡", r"\bdisable-netadapter\b"),
    ("network.netsh_off", "禁用网卡 netsh", r"\bnetsh\s+interface\b.*\b(?:disable|disabled)\b"),
    ("shell.fork_bomb", "fork bomb", r":\(\)\s*\{.*\};\s*:"),
)

DELETION_DANGEROUS_PATTERNS = [spec[2] for spec in DELETION_DANGEROUS_SPECS]
NON_DELETE_DANGEROUS_PATTERNS = [spec[2] for spec in NON_DELETE_DANGEROUS_SPECS]
DANGEROUS_PATTERNS = DELETION_DANGEROUS_PATTERNS + NON_DELETE_DANGEROUS_PATTERNS

# ``-Pattern``/grep arguments are search text, not commands: a grep for
# "RMDir" must not look like a deletion. Here-string bodies are kept (they are
# usually piped into an interpreter), but string literals inside them are data.
_SEARCH_ARGUMENT_RE = re.compile(
    r"(?is)(-pattern|-filter|-include|-exclude|\bgrep(?:\.exe)?|\bselect-string|\brg)\s+"
    r"(['\"])(?:\\.|(?!\2).)*\2"
)
_HERESTRING_RE = re.compile(r"(?s)@(['\"])(.*?)\1@")
_INNER_STRING_RE = re.compile(r"(['\"])(?:\\.|(?!\1).)*\1")
# Quoted URL literals (e.g. ``-Uri "https://...&format=json"``) are data, not
# shell statements: query keys like ``&format=json``/``&del=0`` or doc paths
# like ``/shutdown``/``/Diskpart`` must not trip red-line rules. Never strip
# when the command invokes a shell/eval wrapper, and reject URLs containing
# expansion/escape characters (``$``, `` ` ``, ``\``, whitespace) so
# ``bash -c "https://x/?a=1&reboot"`` and ``curl "https://x/$(rm -rf /)"``
# stay fully scanned.
_QUOTED_URL_RE = re.compile(
    r"(['\"])(?:https?|ftp|ftps)://[^\s'\"`$\\{}<>]+\1",
    re.IGNORECASE,
)
_URL_STRIP_EXEC_GUARD_RE = re.compile(
    r"(?i)(?:\b(?:bash|sh|zsh|dash|ksh|fish|cmd|powershell|pwsh|wsl)(?:\.exe)?\b"
    r"|\b(?:eval|exec|iex|invoke-expression|invoke-command|icm|source|xargs)\b"
    r"|\b(?:os\.system|os\.popen|subprocess|child_process|execsync|spawnsync)\b"
    r"|\b(?:system|popen)\s*\()"
)


def _danger_scan_text(command: str) -> str:
    """Return the text to match red-line patterns against.

    Only provably-data regions are removed, so this can never hide a command
    that would actually run: search-pattern arguments, quoted literals nested
    inside a here-string body (the body itself is preserved), and quoted URL
    literals in commands that do not invoke a shell/eval wrapper.
    """
    text = str(command or "")
    if not text:
        return ""
    # Keep the flag, drop its argument: the flag itself is never dangerous.
    text = _SEARCH_ARGUMENT_RE.sub(r"\1 ", text)

    def _strip_inner(match: "re.Match[str]") -> str:
        quote, body = match.group(1), match.group(2)
        return f"@{quote}{_INNER_STRING_RE.sub('', body)}{quote}@"

    text = _HERESTRING_RE.sub(_strip_inner, text)
    url_stripped = _QUOTED_URL_RE.sub(r"\1\1", text)
    if not _URL_STRIP_EXEC_GUARD_RE.search(url_stripped):
        text = url_stripped
    return text


def dangerous_matches(command: str) -> list[dict]:
    """Return every red-line pattern the command hits, with id and label."""
    text = _danger_scan_text(command).lower()
    if not text:
        return []
    hits: list[dict] = []
    for kind, label, pattern in DELETION_DANGEROUS_SPECS + NON_DELETE_DANGEROUS_SPECS:
        match = re.search(pattern, text)
        if match:
            hits.append({"kind": kind, "label": label, "matched": match.group(0)[:120]})
    return hits


def _is_dangerous(command: str) -> bool:
    """检测命令是否包含会造成破坏性系统影响的模式。"""
    return bool(dangerous_matches(command))


def _has_non_delete_dangerous_pattern(command: str) -> bool:
    """Return whether a command has a red-line danger beyond file deletion."""
    text = _danger_scan_text(command).lower()
    return any(re.search(pattern, text) for pattern in NON_DELETE_DANGEROUS_PATTERNS)


def _safe_process_termination_guidance() -> str:
    if platform.system() == "Windows":
        return (
            "安全做法：先在 PowerShell 中运行 "
            "`Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
            "Select-Object ProcessId,CommandLine` 核对目标，再运行 "
            "`Stop-Process -Id <非 Agent PID> -Force`。"
        )
    return (
        "安全做法：先运行 `ps -eo pid=,args=` 核对目标，再运行 "
        "`kill <非 Agent PID>`。"
    )


def _dangerous_command_guidance(command: str) -> str:
    lower = _danger_scan_text(command).lower()
    if any(
        token in lower
        for token in (
            "shutdown",
            "reboot",
            "poweroff",
            "stop-computer",
            "restart-computer",
            "logoff",
            "tsdiscon",
            "disable-netadapter",
            "netsh interface",
        )
    ):
        return (
            "该操作会中断 Agent 或整机网络。请先等待任务完成并保存状态，"
            "然后在 Agent 外部的系统终端中手动执行。"
        )
    if any(
        token in lower
        for token in (
            "rm -r",
            "rm -f",
            "rmdir /s",
            "del /f",
            "del /q",
            "remove-item",
        )
    ):
        return (
            "请改用 delete_file 对明确文件执行可恢复删除（移入 `.trash`）；"
            "如必须递归清理，请缩小到明确临时目录并由用户在 Agent 外部确认执行。"
        )
    if any(token in lower for token in ("mkfs", "diskpart", "dd if=", "/dev/sd")) or re.search(_DISK_FORMAT_PATTERN, lower):
        return "该操作涉及磁盘或分区，请备份后在 Agent 外部的管理员终端中手动执行。"
    return "请将命令改写为范围明确、可恢复且不会影响 Agent控制进程的操作。"


_AGENT_PROCESS_IDENTITY_RE = re.compile(
    r"(?i)(?:"
    r"\bpythonw?(?:\.exe)?\b"
    r"|(?:^|[\\/])app[\\/]main\.py\b"
    r"|(?:^|[\\/])(?:tray_launcher|platform_tray)\.py\b"
    r")"
)
_PROCESS_TERMINATION_RE = re.compile(
    r"(?i)(?:"
    r"\bstop-process\b"
    r"|\bspps\b"
    r"|\btaskkill(?:\.exe)?\b"
    r"|\b(?:pkill|killall)(?:\.exe)?\b"
    r"|(?:^|[;&|]\s*)kill(?:\.exe)?\s+"
    r"|\bwmic\b[^\r\n;&|]*\b(?:delete|terminate)\b"
    r"|\binvoke-cimmethod\b[^\r\n;&|]*\bterminate\b"
    r"|\bterminateprocess\s*\("
    r"|\bos\.kill\s*\("
    r"|\bpsutil\.process\s*\("
    r"|\.terminate\s*\("
    r"|\.kill\s*\("
    r")"
)
_PROCESS_ANCESTRY_RE = re.compile(
    r"(?i)\b(?:parentprocessid|getppid|ppid|win32_process)\b"
)
_PORT_OWNER_LOOKUP_RE = re.compile(
    r"(?i)\b(?:get-nettcpconnection|owningprocess|netstat|lsof|fuser)\b"
)
_LIFECYCLE_SCRIPT_DIRECT_RE = re.compile(
    r"(?im)(?:"
    r"(?:^|[;&|]\s*)(?:call\s+|start(?:-process)?\s+|cmd(?:\.exe)?\s+/c\s+|bash\s+|sh\s+|&\s*)?"
    r"[\"']?(?:[^\"';&|\r\n]*[\\/])?run\.(?:bat|sh)(?:[\"']|\s|$)"
    r"|(?:^|[;&|]\s*)(?:[^\r\n;&|]*[\\/])?agentctl\s+(?:start|stop|restart|update)\b"
    r"|\bsystemctl\s+--user\s+(?:start|stop|restart|disable)[^\r\n;&|]*\bsugaragent(?:\.service)?\b"
    r"|\blaunchctl\s+(?:bootout|bootstrap|kickstart|kill)[^\r\n;&|]*\bcom\.sugaragent\."
    r")"
)
_LIFECYCLE_PYTHON_RE = re.compile(
    r"(?i)\b(?:pythonw?|py)(?:\.exe)?\b[^\r\n;&|]*"
    r"(?:tray_launcher|platform_tray|agent_updater|agentctl|lifecycle_supervisor)\.py\b"
)
_RUNTIME_DESTRUCTIVE_OPERATION_RE = re.compile(
    r"(?i)(?:"
    r"(?:^|[;&|]\s*)(?:remove-item|del|erase|rmdir|rm)\s+"
    r"|\b(?:os\.(?:remove|unlink)|shutil\.rmtree)\s*\("
    r"|\.unlink\s*\("
    r")"
)
_AGENT_RUNTIME_RESOURCE_RE = re.compile(
    r"(?i)(?:"
    r"(?:^|[\s\"'\\/])app[\\/]main\.py\b"
    r"|(?:^|[\s\"'\\/])(?:tray_launcher|platform_tray)\.py\b"
    r"|(?:^|[\s\"'\\/])run\.(?:bat|sh)\b"
    r"|(?:^|[\s\"'\\/])scripts[\\/]agentctl\b"
    r"|(?:^|[\s\"'\\/])python[\\/]pythonw?\.exe\b"
    r")"
)


def _positive_env_int(name: str) -> Optional[int]:
    try:
        value = int(str(os.getenv(name, "") or "").strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _agent_protected_process_ids() -> set[int]:
    """Return concrete controller PIDs that a tool subprocess must not terminate."""

    protected = {int(os.getpid())}
    for env_name in ("MYAGENT_TRAY_PID", "MYAGENT_SUPERVISOR_PID"):
        value = _positive_env_int(env_name)
        if value is not None:
            protected.add(value)
    return protected


def _agent_server_port() -> int:
    return _positive_env_int("MYAGENT_SERVER_PORT") or 8192


def _agent_lifecycle_guidance() -> str:
    request_guidance = "需要重启时请使用 request_restart 申请，等待用户通过权限审批卡审批。"
    system_name = platform.system()
    if system_name == "Linux":
        return request_guidance + "也可在 Agent 外部运行 `scripts/agentctl restart`，或使用 Ubuntu 顶部栏图标。"
    if system_name == "Darwin":
        return request_guidance + "也可在 Agent 外部运行 `scripts/agentctl restart`，或使用 macOS 菜单栏。"
    return request_guidance + "也可在 Agent 外部运行 RUN.bat，或使用 Windows 任务栏右下角图标。"


def _mentions_number_token(text: str, value: int) -> bool:
    return bool(re.search(rf"(?<![\w]){int(value)}(?![\w])", text))


def _agent_self_protection_reason(command: str) -> Optional[str]:
    """Reject commands that can terminate this Agent, while allowing unrelated PIDs.

    This is a guard against accidental broad process cleanup, not the sole
    security boundary.  A separately privileged Shell worker is still needed
    to make deliberate encoded/indirect process attacks impossible.
    """

    text = str(command or "")
    if not text.strip():
        return None

    if _LIFECYCLE_SCRIPT_DIRECT_RE.search(text) or _LIFECYCLE_PYTHON_RE.search(text):
        return (
            "不能在 run_shell 内启动 Agent 生命周期脚本，因为它会终止正在处理本次工具调用的 "
            f"HTTP/SSE 进程。等待当前结果保存后再操作。{_agent_lifecycle_guidance()}"
        )

    if (
        _RUNTIME_DESTRUCTIVE_OPERATION_RE.search(text)
        and _AGENT_RUNTIME_RESOURCE_RE.search(text)
    ):
        return (
            "命令会删除受保护的 Agent运行时或启动文件。正确操作：修改源码请使用 edit_file/apply_patch，"
            "更新 Agent请使用平台托盘或 scripts/agentctl，不要删除运行中的 main.py、启动脚本或 Python 环境。"
        )

    if not _PROCESS_TERMINATION_RE.search(text):
        return None

    for pid in sorted(_agent_protected_process_ids()):
        if _mentions_number_token(text, pid):
            return (
                f"目标 PID {pid} 属于 Agent后端或托盘监管进程，不能在 run_shell 内终止。"
                + _agent_lifecycle_guidance()
                + _safe_process_termination_guidance()
            )

    if _AGENT_PROCESS_IDENTITY_RE.search(text):
        return (
            "按名称批量终止 Python 可能同时杀死 Agent后端或托盘监管进程。"
            + _safe_process_termination_guidance()
        )

    port = _agent_server_port()
    if _mentions_number_token(text, port) and _PORT_OWNER_LOOKUP_RE.search(text):
        return (
            f"端口 {port} 是 Agent HTTP/SSE 服务端口，不能通过查端口 PID 的方式终止。"
            + _agent_lifecycle_guidance()
        )

    if _PROCESS_ANCESTRY_RE.search(text):
        return (
            "命令尝试沿 run_shell 父进程链终止进程，该父进程可能就是 Agent。"
            + _safe_process_termination_guidance()
        )

    return None


def _windows_skip_posix_path_false_positive(path: str) -> bool:
    """
    Windows 下 xcopy/copy/attrib 等使用 `/E`、`/Y` 这类「看起来像 POSIX 根路径」的开关，
    勿当作绝对路径参与「必须在工作区内」校验。
    仅跳过「单段」且段长 ≤2 的 token（如 /E、/Y、/IO）；/tmp、/usr 等保留。
    """
    if platform.system() != "Windows" or not path.startswith("/"):
        return False
    rest = path[1:]
    if "/" in rest:
        return False
    return len(rest) <= 2


_SHELL_CHAIN_OPS = frozenset({"|", "&&", "||", ";", "&"})
_PS_ENV_VAR_RE = re.compile(r"\$\{?env:([A-Za-z_][A-Za-z0-9_]*)\}?", re.IGNORECASE)
_SHELL_HOME_VAR_RE = re.compile(r"\$\{?HOME\}?(?=$|[\\/])")
_HOME_ENV_NAMES = frozenset({"USERPROFILE", "HOME"})


def _lookup_env_case_insensitive(name: str) -> Optional[str]:
    if name in os.environ:
        return os.environ[name]
    target = name.lower()
    for k, v in os.environ.items():
        if k.lower() == target:
            return v
    if name.upper() in _HOME_ENV_NAMES:
        return os.path.expanduser("~")
    return None


def _expand_shell_env_vars(raw: str) -> Optional[str]:
    """Expand PowerShell `$env:VAR` / `${env:VAR}` and `$HOME` / `${HOME}` path references.

    Returns None when expansion yields a multi-value path list (e.g. `$env:PATH` containing `;`),
    so non-path env lists do not trigger false positives.
    """
    s = raw
    if not s or "$" not in s:
        return s
    multi_value = False

    def _sub_env(m: re.Match) -> str:
        nonlocal multi_value
        val = _lookup_env_case_insensitive(m.group(1))
        if val is None:
            return m.group(0)
        if os.pathsep in val:
            multi_value = True
            return m.group(0)
        return val

    s = _PS_ENV_VAR_RE.sub(_sub_env, s)
    if multi_value:
        return None
    if _SHELL_HOME_VAR_RE.search(s):
        s = _SHELL_HOME_VAR_RE.sub(lambda _m: os.path.expanduser("~"), s)
    return s


def _separate_unquoted_statements(command: str) -> str:
    """Pad unquoted `;` and newlines with spaces so Windows `shlex(posix=False)` isolates statements.

    Returns `command` unchanged when quotes are unbalanced so the unbalanced fallback still runs.
    """
    if not command or (";" not in command and "\n" not in command and "\r" not in command):
        return command
    out: List[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if in_double:
            if ch == "\\" and i + 1 < n and command[i + 1] in ('"', "\\"):
                out.append(command[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_double = False
            out.append(ch)
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
        elif ch == "'":
            in_single = True
            out.append(ch)
        elif ch in (";", "\n", "\r"):
            out.append(" ; ")
        else:
            out.append(ch)
        i += 1
    if in_single or in_double:
        return command
    return "".join(out)


def _dedupe_path_strings(paths: List[str]) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _token_is_abs_path_candidate(tok: str) -> bool:
    """True if token might denote an absolute / UNC / home / env-expanded path worth workspace checks."""
    s = (tok or "").strip()
    if not s or "|" in s:
        return False
    expanded = _expand_shell_env_vars(s)
    if expanded is None:
        return False
    s = expanded.strip()
    if not s:
        return False
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        return True
    if re.match(r"^\\\\[A-Za-z0-9._$?-]", s):
        return True
    if s.startswith("/"):
        return not _windows_skip_posix_path_false_positive(s)
    if s.startswith("~"):
        return True
    return False


def _is_shell_assignment_token(tok: str) -> bool:
    if "=" not in tok or tok.startswith("="):
        return False
    name, _, _val = tok.partition("=")
    if not name:
        return False
    return bool(re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name))


def _strip_leading_assignments(segment: List[str]) -> List[str]:
    i = 0
    while i < len(segment) and _is_shell_assignment_token(segment[i]):
        i += 1
    return segment[i:]


def _shell_chain_segments(tokens: List[str]) -> List[List[str]]:
    segments: List[List[str]] = []
    cur: List[str] = []
    for t in tokens:
        if t in _SHELL_CHAIN_OPS:
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(t)
    if cur:
        segments.append(cur)
    return segments


def _strip_flags_simple(args: List[str]) -> List[str]:
    """Drop leading short/long flags until first non-flag token (after optional `--`)."""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            return args[i + 1 :]
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            i += 1
            continue
        break
    return args[i:]


def _paths_head_tail_like(args: List[str]) -> List[str]:
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-n", "--lines", "-c", "--bytes"):
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            i += 1
            continue
        break
    rest = args[i:]
    return [t for t in rest if _token_is_abs_path_candidate(t)]


def _paths_grep_like(args: List[str]) -> List[str]:
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-e", "--regexp", "-f", "--file", "--include", "--exclude", "--exclude-dir"):
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            i += 1
            continue
        break
    rest = args[i:]
    if len(rest) <= 1:
        return []
    return [t for t in rest[1:] if _token_is_abs_path_candidate(t)]


def _paths_sed_like(args: List[str]) -> List[str]:
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-n", "--quiet", "--silent"):
            i += 1
            continue
        if a.startswith("-i") or a == "--in-place":
            i += 1
            continue
        if a in ("-e", "--expression", "-f", "--file"):
            i += 2
            continue
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            i += 1
            continue
        break
    rest = args[i:]
    if len(rest) < 2:
        return []
    return [t for t in rest[1:] if _token_is_abs_path_candidate(t)]


def _paths_dd_like(args: List[str]) -> List[str]:
    out: List[str] = []
    for a in args:
        if a.startswith("if=") or a.startswith("of="):
            val = a.split("=", 1)[1]
            if val not in ("-", "/dev/stdin", "/dev/stdout", "/dev/stderr") and _token_is_abs_path_candidate(val):
                out.append(val)
    return out


def _paths_cd_like(args: List[str]) -> List[str]:
    rest = _strip_flags_simple(args)
    if not rest:
        return []
    joined = " ".join(rest)
    return [joined] if _token_is_abs_path_candidate(joined) else []


def _extract_redirect_path_candidates(tokens: List[str]) -> List[str]:
    """Targets of `>`, `>>`, `<`, and merged forms like `2>/tmp/x` (POSIX-ish)."""
    out: List[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t in (">", ">>", "<"):
            if i + 1 < n and _token_is_abs_path_candidate(tokens[i + 1]):
                out.append(tokens[i + 1])
            i += 1
            continue
        m = re.match(r"^(\d*)(>{1,2})(.+)$", t)
        if m:
            tgt = m.group(3)
            if tgt not in ("&1", "&2", "&-"):
                if _token_is_abs_path_candidate(tgt):
                    out.append(tgt)
            i += 1
            continue
        i += 1
    return out


# Interpreters / launchers: do not crawl argv for paths (matches Claude-style passthrough).
_RUN_SHELL_PATH_PASSTHROUGH_BASE = frozenset(
    {
        "python",
        "python2",
        "python3",
        "pythonw",
        "py",
        "node",
        "nodejs",
        "npm",
        "npx",
        "yarn",
        "pnpm",
        "corepack",
        "bun",
        "deno",
        "pip",
        "pip3",
        "pipx",
        "rustc",
        "cargo",
        "rustup",
        "go",
        "ruby",
        "gem",
        "bundle",
        "php",
        "composer",
        "java",
        "javac",
        "jar",
        "dotnet",
        "pwsh",
        "powershell",
    }
)


def _run_shell_path_extractor_map() -> Dict[str, Callable[[List[str]], List[str]]]:
    def rm_like(a: List[str]) -> List[str]:
        return [t for t in _strip_flags_simple(a) if _token_is_abs_path_candidate(t)]

    m: Dict[str, Callable[[List[str]], List[str]]] = {
        "rm": rm_like,
        "rmdir": rm_like,
        "unlink": rm_like,
        "mkdir": rm_like,
        "touch": rm_like,
        "cat": rm_like,
        "tac": rm_like,
        "mv": rm_like,
        "cp": rm_like,
        "ln": rm_like,
        "install": rm_like,
        "more": rm_like,
        "less": rm_like,
        "stat": rm_like,
        "file": rm_like,
        "chmod": rm_like,
        "chown": rm_like,
        "chgrp": rm_like,
        "truncate": rm_like,
        "tee": rm_like,
        "sed": _paths_sed_like,
        "dd": _paths_dd_like,
        "cd": _paths_cd_like,
        "head": _paths_head_tail_like,
        "tail": _paths_head_tail_like,
        "split": rm_like,
        "sort": rm_like,
        "uniq": rm_like,
        "wc": rm_like,
        "cut": rm_like,
        "paste": rm_like,
        "join": rm_like,
        "ls": rm_like,
        "dir": rm_like,
        "del": rm_like,
        "erase": rm_like,
        "copy": rm_like,
        "move": rm_like,
        "rename": rm_like,
        "ren": rm_like,
        "attrib": rm_like,
        "xcopy": rm_like,
        "robocopy": rm_like,
    }
    for g in ("grep", "egrep", "fgrep", "rg"):
        m[g] = _paths_grep_like
    return m


_RUN_SHELL_PATH_EXTRACTORS: Dict[str, Callable[[List[str]], List[str]]] = _run_shell_path_extractor_map()


def _paths_unknown_command_tokens(args: List[str]) -> List[str]:
    out: List[str] = []
    skip_next = False
    for t in args:
        low = str(t or "").strip().lower()
        if skip_next:
            skip_next = False
            continue
        if low in _PATTERN_VALUE_FLAGS or low.startswith(_PATTERN_FLAG_PREFIXES):
            if low in _PATTERN_VALUE_FLAGS:
                skip_next = True
            continue
        if _token_is_abs_path_candidate(t):
            out.append(t)
    return out


_INTERPRETER_INLINE_FLAGS: Dict[str, frozenset[str]] = {
    "python": frozenset({"-c"}),
    "python2": frozenset({"-c"}),
    "python3": frozenset({"-c"}),
    "pythonw": frozenset({"-c"}),
    "py": frozenset({"-c"}),
    "node": frozenset({"-e", "--eval", "-p", "--print"}),
    "nodejs": frozenset({"-e", "--eval", "-p", "--print"}),
    "bun": frozenset({"-e", "--eval", "-p", "--print"}),
    "deno": frozenset({"eval"}),
    "ruby": frozenset({"-e"}),
    "php": frozenset({"-r"}),
    "perl": frozenset({"-e", "-E"}),
    "powershell": frozenset({"-c", "-command", "-encodedcommand", "-enc", "-e"}),
    "pwsh": frozenset({"-c", "-command", "-encodedcommand", "-enc", "-e"}),
}

_CODE_HOME_API_RE = re.compile(r"\b(?:Path\.home|expanduser|homedir)\s*\(")
_CODE_SENSITIVE_ENV_RE = re.compile(
    r"\bos\.(?:environ(?:\.get)?|getenv)\s*[\[(]\s*['\"](USERPROFILE|HOME|APPDATA|LOCALAPPDATA)['\"]",
    re.IGNORECASE,
)
_CODE_UNQUOTED_DRIVE_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\s\"'`<>|;,)\]}]+)")
_CODE_UNQUOTED_UNC_RE = re.compile(r"(?<![A-Za-z0-9_])(\\\\[A-Za-z0-9._$?-]+\\[^\s\"'`<>|;,)\]}]+)")
_CODE_UNQUOTED_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])(~[\\/][^\s\"'`<>|;,)\]}]+)")
_CODE_UNQUOTED_ENV_RE = re.compile(
    r"(?<![A-Za-z0-9_])((?:\$\{?env:[A-Za-z_][A-Za-z0-9_]*\}?|\$\{?HOME\}?|%[A-Za-z_][A-Za-z0-9_]*%)[\\/][^\s\"'`<>|;,)\]}]+)",
    re.IGNORECASE,
)
_CODE_CLEAN_TRAVERSAL_RE = re.compile(r"^\.\.(?:[\\/][^\s\"'<>|;,()\[\]{}]+)+$")


def _collapse_code_backslashes(s: str) -> str:
    """Collapse Python/JS escaped `\\\\` in drive/UNC path literals inside code strings."""
    if re.match(r"^[A-Za-z]:\\\\", s):
        return re.sub(r"\\{2,}", r"\\", s)
    if s.startswith("\\\\\\\\"):
        return "\\\\" + re.sub(r"\\{2,}", r"\\", s[4:])
    return s


def _extract_paths_from_code_string(code: str, *, include_relative_traversal: bool = False) -> List[str]:
    """Extract absolute, UNC, home, env-var (and optionally relative `..`) paths from inline interpreter code."""
    text = str(code or "")
    if not text.strip():
        return []
    found: List[str] = []

    # 1. Quoted string literals inside inline code (preserves paths with spaces like `C:\Users\My Name\.sugar\...`)
    for pat in (r'"([^"\r\n]*)"', r"'([^'\r\n]*)'"):
        for m in re.finditer(pat, text):
            inner = (m.group(1) or "").strip()
            if not inner or "|" in inner or _looks_like_fake_path_span(inner):
                continue
            cand = _collapse_code_backslashes(inner)
            if cand.lower().startswith("file://"):
                local = _file_url_to_local_path(cand)
                if local:
                    found.append(local)
                continue
            if "$" in cand:
                exp = _expand_shell_env_vars(cand)
                if exp is None:
                    continue
                cand = exp
            if "%" in cand:
                cand = os.path.expandvars(cand)
            if (
                re.match(r"^[A-Za-z]:[\\/]", cand)
                or re.match(r"^\\\\[A-Za-z0-9._$?-]+\\", cand)
                or cand == "~"
                or cand.startswith(("~/", "~\\"))
            ):
                found.append(cand)
            elif include_relative_traversal and _CODE_CLEAN_TRAVERSAL_RE.match(cand):
                found.append(cand)

    # 2. Unquoted path/env/home literals (e.g. `powershell -Command Get-Content C:\Users\...\secret.txt`)
    for regex in (_CODE_UNQUOTED_DRIVE_RE, _CODE_UNQUOTED_UNC_RE, _CODE_UNQUOTED_HOME_RE, _CODE_UNQUOTED_ENV_RE):
        for m in regex.finditer(text):
            cand = _collapse_code_backslashes(m.group(1).strip())
            if "$" in cand:
                exp = _expand_shell_env_vars(cand)
                if exp is None:
                    continue
                cand = exp
            if "%" in cand:
                cand = os.path.expandvars(cand)
            if cand:
                found.append(cand)

    # 3. Direct home-directory API calls (`Path.home()`, `os.path.expanduser(...)`, `os.homedir()`, `os.environ['USERPROFILE']`)
    if _CODE_HOME_API_RE.search(text):
        found.append(os.path.expanduser("~"))
    for m in _CODE_SENSITIVE_ENV_RE.finditer(text):
        val = _lookup_env_case_insensitive(m.group(1))
        if val and os.pathsep not in val:
            found.append(val)

    return _dedupe_path_strings(found)


def _decode_encoded_powershell(blob: str) -> str:
    try:
        import base64

        raw = base64.b64decode(blob.strip(), validate=False)
        return raw.decode("utf-16-le", errors="ignore")
    except Exception:
        return ""


def _paths_from_interpreter_args(base: str, args: List[str], *, include_relative_traversal: bool = False) -> List[str]:
    """Extract paths from interpreter inline code (`-c`/`-e`/`-Command`) and ordinary script/path args."""
    inline_flags = _INTERPRETER_INLINE_FLAGS.get(base, frozenset())
    is_ps = base in {"powershell", "pwsh"}
    out: List[str] = []
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        low = arg.lower()
        if inline_flags and low in inline_flags:
            if i + 1 < n:
                payload = args[i + 1]
                if is_ps and low in {"-encodedcommand", "-enc", "-e"}:
                    decoded = _decode_encoded_powershell(payload)
                    if decoded:
                        out.extend(_extract_paths_from_code_string(decoded, include_relative_traversal=include_relative_traversal))
                elif is_ps and low in {"-c", "-command"}:
                    # PowerShell `-Command` consumes all remaining tokens as code
                    code_joined = " ".join(args[i + 1 :])
                    out.extend(_extract_paths_from_code_string(code_joined, include_relative_traversal=include_relative_traversal))
                    break
                else:
                    out.extend(_extract_paths_from_code_string(payload, include_relative_traversal=include_relative_traversal))
                i += 2
                continue
        if _token_is_abs_path_candidate(arg):
            out.append(arg)
        i += 1
    return out


def _paths_from_command_segments(tokens: List[str]) -> List[str]:
    out: List[str] = []
    for segment in _shell_chain_segments(tokens):
        seg = _strip_leading_assignments(segment)
        if not seg:
            continue
        cmd_token = seg[0]
        base = Path(cmd_token).name.lower()
        if base.endswith(".exe"):
            base = base[:-4]
        args = seg[1:]
        if base in _RUN_SHELL_PATH_PASSTHROUGH_BASE:
            out.extend(_paths_from_interpreter_args(base, args))
            continue
        extractor = _RUN_SHELL_PATH_EXTRACTORS.get(base)
        if extractor is not None:
            out.extend(extractor(args))
        else:
            out.extend(_paths_unknown_command_tokens(args))
    return out


def _looks_like_fake_path_span(text: str) -> bool:
    """Reject multi-statement spans accidentally captured across mismatched quotes."""
    return any(ch in text for ch in (";", "|", "\n", "\r"))


def _mask_safe_quoted_spans(command: str) -> str:
    """Blank out well-formed quoted spans while leaving broken cross-statement spans scannable."""
    def _mask(mm: re.Match) -> str:
        if _looks_like_fake_path_span(mm.group(1) or ""):
            return mm.group(0)
        return " " * len(mm.group(0))

    masked = re.sub(r'"([^"]*)"', _mask, command)
    masked = re.sub(r"'([^']*)'", _mask, masked)
    return masked


_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_ASSIGN_RE = re.compile(r"^\$?[A-Za-z_][A-Za-z0-9_]*\s*=\s*(.+)$", re.S)
_WIN_ASSIGN_OPEN_QUOTE_RE = re.compile(r"^\$?[A-Za-z_][A-Za-z0-9_]*\s*=\s*([\"'])(.*)$", re.S)
_PARENT_TRAVERSAL_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")


def _file_url_to_local_path(raw: str) -> Optional[str]:
    """Convert a ``file://`` URL to a local/UNC path string, or None if invalid/empty."""
    s = (raw or "").strip()
    if not s.lower().startswith("file://"):
        return None
    try:
        from urllib.parse import unquote, urlparse

        parsed = urlparse(s)
        netloc = unquote(parsed.netloc or "")
        path = unquote(parsed.path or "")
    except Exception:
        return None
    if netloc and netloc.lower() != "localhost":
        if re.match(r"^[A-Za-z]:$", netloc):
            # Tolerate non-standard ``file://C:/path`` (two slashes instead of three).
            path = netloc + path
        else:
            # UNC file URL: ``file://server/share/file`` -> ``\\server\share\file``.
            return "\\\\" + netloc + path.replace("/", "\\")
    elif re.match(r"^/[A-Za-z]:", path):
        # ``file:///D:/x`` -> ``/D:/x`` -> ``D:/x``.
        path = path[1:]
    if not path or path == "/":
        return None
    return path


def _coalesce_windows_assignment_quotes(tokens: List[str]) -> List[str]:
    """Rejoin ``$var="a b"`` / ``VAR='a b'`` tokens split on spaces by Windows ``shlex(posix=False)``.

    Only rejoins when the opening quote appears right after ``=`` without a matching closing
    quote in the same token, and stops without merging if a statement separator (``;``, ``|``,
    newline) appears before the closing quote so unbalanced quotes cannot hide subsequent statements.
    """
    out: List[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        m = _WIN_ASSIGN_OPEN_QUOTE_RE.match(tok)
        if m:
            quote = m.group(1)
            rest = m.group(2)
            if quote not in rest and not _looks_like_fake_path_span(rest):
                joined = [tok]
                j = i + 1
                closed = False
                while j < n:
                    nxt = tokens[j]
                    qpos = nxt.find(quote)
                    if qpos != -1:
                        if not _looks_like_fake_path_span(nxt[:qpos]):
                            joined.append(nxt)
                            closed = True
                        break
                    if _looks_like_fake_path_span(nxt):
                        break
                    joined.append(nxt)
                    j += 1
                if closed:
                    out.append(" ".join(joined))
                    i = j + 1
                    continue
        out.append(tok)
        i += 1
    return out


def _extract_top_level_assignment_paths(command: str) -> list[str]:
    """Extract absolute/home paths assigned to top-level shell/PowerShell variables.

    Keeps balanced and unbalanced quote paths consistent so assignments like
    ``$f="C:\\Windows\\win.ini"; Get-Content $f`` cannot bypass workspace checks.
    """
    found: list[str] = []
    # Match start-of-statement `$var="..."` / `VAR='...'` / `$var=C:\...`
    assign_re = re.compile(
        r"(?:^|[;&|\n\r])\s*\$?[A-Za-z_][A-Za-z0-9_]*\s*=\s*"
        r"(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'|><;]+))"
    )
    for m in assign_re.finditer(command):
        val = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if not val or _looks_like_fake_path_span(val):
            continue
        if val.lower().startswith("file://"):
            local = _file_url_to_local_path(val)
            if local:
                found.append(local)
            continue
        if _token_is_abs_path_candidate(val):
            found.append(val)
    return _dedupe_path_strings(found)


def _extract_absolute_paths_regex_fallback(command: str) -> list[str]:
    """Legacy path sniffing when ``shlex.split`` fails (unbalanced quotes, etc.)."""
    found: list[str] = []

    for pat in (r'"([^"]*)"', r"'([^']*)'"):
        for m in re.finditer(pat, command):
            inner = (m.group(1) or "").strip()
            if not inner or _looks_like_fake_path_span(inner):
                continue
            if inner.lower().startswith("file://"):
                local = _file_url_to_local_path(inner)
                if local:
                    found.append(local)
            elif re.match(r"^[A-Za-z]:[\\/]", inner) or re.match(r"^\\\\[A-Za-z0-9._$?-]", inner):
                found.append(inner)
            elif inner.startswith("/") and not _windows_skip_posix_path_false_positive(inner):
                found.append(inner)

    masked = _mask_safe_quoted_spans(command)

    def _extract_unquoted_file_url(mm: re.Match) -> str:
        local = _file_url_to_local_path(mm.group(1) or "")
        if local:
            found.append(local)
        return " " * len(mm.group(0))

    masked = re.sub(
        r"(?<![A-Za-z0-9])(file://[^\s\"'|><;]+)",
        _extract_unquoted_file_url,
        masked,
        flags=re.IGNORECASE,
    )

    posix_paths = re.findall(r"(?:^|[\s|>'\"=])(/[^\s\"'>;|<]+)", masked)
    for p in posix_paths:
        if p and not _windows_skip_posix_path_false_positive(p):
            found.append(p)

    win_paths = re.findall(r"(?<![A-Za-z0-9])([A-Za-z]:[\\/][^\s\"'|><;]+)", masked)
    found.extend(win_paths)

    home_paths = re.findall(r"(?:^|[\s|>'\"=])(~[^\s\"'>;|<]*)", masked)
    found.extend(home_paths)

    return _dedupe_path_strings(found)


def _unwrap_outer_shell_quotes(tok: str) -> str:
    """Strip one matching outer pair of ' or \" (non-posix shlex on Windows leaves them on the token)."""
    t = tok.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in "'\"":
        return t[1:-1]
    return tok


def _shell_lex_split_for_workspace_path_scan(command: str) -> List[str]:
    """
    Tokenize for workspace path extraction.

    POSIX mode treats backslashes as escapes in unquoted tokens, so paths like
    ``D:\\temp\\cache`` lose ``\\t`` (tab), ``\\n``, etc. On Windows use
    ``posix=False`` and unwrap quoted tokens so behavior stays close to Bash
    for typical agent commands.
    """
    prepared = _separate_unquoted_statements(command)
    if platform.system() == "Windows":
        raw = _coalesce_windows_assignment_quotes(
            shlex.split(prepared, posix=False, comments=False)
        )
        return [_unwrap_outer_shell_quotes(t) for t in raw]
    return shlex.split(prepared, posix=True, comments=False)


def _extract_absolute_paths(command: str) -> list[str]:
    """Extract absolute / UNC / home path literals for workspace checks.

    Uses shell-aware splitting (Windows avoids POSIX ``\\`` escapes breaking drive paths),
    then redirect detection and per-command argv extraction (with interpreter passthrough).
    Falls back to regex only when tokenization fails (unbalanced quotes).
    """
    try:
        tokens = _shell_lex_split_for_workspace_path_scan(command)
    except ValueError:
        return _extract_absolute_paths_regex_fallback(command)

    found: list[str] = []
    found.extend(_extract_redirect_path_candidates(tokens))
    found.extend(_paths_from_command_segments(tokens))
    found.extend(_extract_top_level_assignment_paths(command))
    return _dedupe_path_strings(found)


def _is_path_under(p: Path, root: Path) -> bool:
    """root 的解析路径是否为 p 的前缀（含相等）。"""
    p, r = p.resolve(), root.resolve()
    if p == r:
        return True
    try:
        p.relative_to(r)
        return True
    except ValueError:
        return False


def _resolve_shell_working_dir(working_dir: Optional[str], wroot: Path) -> Path:
    """
    run_shell 的工作目录：未指定时为 WORK_DIR。
    相对路径（含 "."）一律相对 WORK_DIR 解析，避免 Path(\".\").resolve() 落到进程当前目录（易在 restrict 下误报「outside workspace」）。
    """
    r = wroot.resolve()
    if working_dir is None or not str(working_dir).strip():
        return r
    p = Path(str(working_dir).strip())
    if p.is_absolute():
        return p.resolve()
    return (r / p).resolve()


def _subprocess_env_for_shell() -> Dict[str, str]:
    """
    子进程环境：
    - Windows 下默认可选地为子 Python 打开 UTF-8 模式，减轻 print(emoji) 等 GBK 控制台编码错误（RUN_SHELL_FORCE_UTF8=0 可关）。
    - RUN_SHELL_PYTHON_UNBUFFERED（默认启用）时对子进程**强制** ``PYTHONUNBUFFERED=1``（覆盖宿主环境），避免管道捕获 stdout 仍为块缓冲、
      脚本 exit 0 但 ``communicate()`` 读到空（宿主若设置 ``PYTHONUNBUFFERED=0`` 会令 ``setdefault`` 失效）。
    - 禁用 RUN_SHELL_PYTHON_UNBUFFERED 时不改该项，沿用 ``os.environ`` 拷贝。
    """
    active = active_security_context()
    full_access = bool(
        active and active["context"].mode == PermissionMode.FULL_ACCESS
    )
    if full_access:
        env = os.environ.copy()
    else:
        allowed = {
            "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
            "LANG", "LC_ALL", "LC_CTYPE", "USERPROFILE", "HOME", "HOMEDRIVE",
            "HOMEPATH", "LOCALAPPDATA", "APPDATA", "PROGRAMFILES",
            "PROGRAMFILES(X86)", "PROGRAMDATA", "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE", "TERM", "COLORTERM",
        }
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    # Controller identity is available only to the server-side preflight
    # guard. This is a controller-integrity boundary even in full-access mode.
    for key in (
        "MYAGENT_TRAY_PID",
        "MYAGENT_SUPERVISOR_PID",
        "MYAGENT_SERVER_PID",
        "MYAGENT_PROTECTED_PIDS",
    ):
        env.pop(key, None)
    for key in list(env):
        if key.upper().startswith("MYAGENT_LIFECYCLE_"):
            env.pop(key, None)
    if not full_access and os.getenv("RUN_SHELL_INHERIT_SECRET_ENV", "0").strip().lower() not in ("1", "true", "yes", "on"):
        secret_markers = ("API_KEY", "SECRET", "PASSWORD", "TOKEN", "PRIVATE", "CREDENTIAL")
        for key in list(env):
            uk = key.upper()
            if any(marker in uk for marker in secret_markers):
                env.pop(key, None)
    if os.getenv("RUN_SHELL_PYTHON_UNBUFFERED", "1").strip().lower() not in ("0", "false", "no"):
        env["PYTHONUNBUFFERED"] = "1"
    if platform.system() == "Windows":
        if os.getenv("RUN_SHELL_FORCE_UTF8", "1").strip().lower() not in ("0", "false", "no"):
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
    scratch = str(runtime_files.current_run(WORK_DIR).scratch_dir)
    env.update(TEMP=scratch, TMP=scratch, TMPDIR=scratch)
    from session_control.integration import child_environment
    return child_environment(env)


def _decode_byte_line(line: bytes) -> str:
    """
    单行兜底解码（混合编码流专用）：UTF-8 严格优先；该行“非 ASCII 字节中 UTF-8 替换符占比不低于约 1/3”
    时按 GBK；其余情况保留 UTF-8 替换符结果。
    """
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError:
        pass
    replaced = line.decode("utf-8", errors="replace")
    bad = replaced.count("\ufffd")
    non_ascii = sum(1 for b in line if b >= 0x80)
    # 阈值取约 1/3：PS/GBK 文本行常混有“恰好合法 UTF-8”的字节对（如 U+067B/U+0639/U+98E8），
    # 使替换符占比低于 1/2（实测 11/24）而漏判；同时仍高于“UTF-8 行个别坏字节”的比例（如 1/13）。
    if bad >= 2 and non_ascii and bad * 3 >= non_ascii:
        try:
            return line.decode("gbk")
        except UnicodeDecodeError:
            pass
    return replaced


def _decode_cli_subprocess_bytes(data: bytes) -> str:
    """
    解码子进程 stdout/stderr。Windows 上部分工具（含商店/python 存根）输出 GBK，而 Git Bash 侧多为 UTF-8；
    优先按 UTF-8 严格解码；失败后按“行”在 UTF-8 / GBK 间择优（兼容混合编码流）；仍失败的行用替换符兜底。

    注意：不要把“解码结果里含 U+FFFD”当作回退信号——合法 UTF-8 文本本身就可能包含 U+FFFD（例如上游已用
    errors="replace" 读过的内容），否则整段会被重新按 GBK 解码，把原本正确的中文改写成 GBK 误码（如 U+FFFD → “锟絓”）。
    """
    if not data:
        return ""
    if platform.system() != "Windows":
        return data.decode("utf-8", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    parts = data.split(b"\n")
    out: List[str] = []
    for idx, line in enumerate(parts):
        if line:
            out.append(_decode_byte_line(line))
        if idx < len(parts) - 1:
            out.append("\n")
    return "".join(out)


def _summarize_shell_stream_if_binary_like(decoded: str, raw: bytes, label: str) -> str:
    """
    若 stdout/stderr 明显为二进制或解码后大量替换符/控制字符，折叠为短说明 + hex 预览，避免淹没上下文。
    可由 RUN_SHELL_BINARY_DETECT=0 关闭。
    """
    if os.getenv("RUN_SHELL_BINARY_DETECT", "1").strip().lower() in ("0", "false", "no"):
        return decoded
    if not raw:
        return decoded
    n = len(raw)
    if n < 200 and len(decoded) < 120:
        return decoded

    head_b = raw[: min(4096, n)]
    null_ratio = head_b.count(0) / max(len(head_b), 1)
    if null_ratio > 0.03:
        hx = raw[: min(64, n)].hex()
        return (
            f"[{label}: binary-like stream (null bytes ~{null_ratio:.0%} in first {len(head_b)} raw bytes). "
            f"Hex preview ({min(64, n)} bytes): {hx}]\n"
            "Tip: for ffmpeg/media tools prefer checking Exit code / stderr, or use a small Python script to capture only text fields."
        )

    if not decoded.strip():
        return decoded

    sample = decoded[: min(12288, len(decoded))]
    repl = sample.count("\ufffd")
    bad_ctrl = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\r\n\t")
    denom = max(len(sample), 1)
    sus = (repl + bad_ctrl) / denom
    if sus < 0.12:
        return decoded

    hx = raw[: min(48, n)].hex()
    excerpt = decoded[:800].replace("\r", "")
    tail = "…" if len(decoded) > 800 else ""
    return (
        f"[{label}: largely non-text after decode (~{sus:.0%} U+FFFD/control chars in sample). "
        f"Raw hex preview ({min(48, n)} bytes): {hx}]\n"
        f"--- decoded excerpt ---\n{excerpt}{tail}"
    )


def _run_cli_stderr_hints(command: str, err: str, returncode: int) -> str:
    """非零退出时根据常见 STDERR 附加简短排错提示（不改变退出码语义）。"""
    if returncode == 0:
        return ""
    e = (err or "").lower()
    c = (command or "").lower()
    hints: List[str] = []
    if "is not recognized" in e or "not recognized as an internal or external command" in e:
        hints.append(
            "可执行文件不在 PATH（常见于未安装 Node/npm）。可安装对应运行时，或改用本机已有工具（如已有 Python 则用 pip 包）。"
            "勿在命令前使用 `cd /`（Windows 会到盘符根目录）；子进程 cwd 默认已是工作区根。"
        )
    if "no such file or directory" in e or ("errno 2" in e and "no such file" in e):
        if "python" in c or "node" in c or ".py" in c or ".js" in c:
            hints.append(
                "确认脚本路径：优先在工作区根下用 `python 脚本名.py`（不要用未加引号的含空格绝对路径）。"
            )
    if "invalid argument" in e and "errno 22" in e:
        hints.append("可能是路径引号被重复转义；改用 working_dir + 短相对命令，或对绝对路径使用单层双引号。")
    if "unicodeencodeerror" in e or "codec can't encode" in e:
        hints.append(
            "控制台编码：脚本内避免 print 非 ASCII，或依赖子进程环境里的 PYTHONUTF8（Windows 默认已为子进程设置）。"
        )
    if not hints:
        return ""
    return "\n---\nHints:\n" + "\n".join(f"- {h}" for h in hints)


# POSIX 重定向目标，勿当作「须落在工作区内」的磁盘路径（否则 `2>/dev/null` 会误杀）
_POSIX_SPECIAL_PATH_PREFIXES = (
    "/dev/null",
    "/dev/zero",
    "/dev/tty",
    "/dev/stdin",
    "/dev/stdout",
    "/dev/stderr",
)


def _is_posix_special_path_skip_workspace_check(raw: str) -> bool:
    s = (raw or "").strip().replace("\\", "/")
    if not s.startswith("/"):
        return False
    low = s.lower()
    return any(low == p or low.startswith(p + "/") for p in _POSIX_SPECIAL_PATH_PREFIXES)


def _resolve_shell_token_for_workspace_restrict(
    raw: str, workspace: Path, base: Optional[Path] = None
) -> Path:
    """
    将命令中的路径 token 解析为绝对路径，用于 restrict_to_workspace 判断。
    POSIX 上的 ``/xxx`` 是真实绝对路径；Windows 上保留历史虚拟根语义
    （``/foo/bar`` → WORK_DIR/foo/bar）。Git Bash 盘符路径、Windows 盘符路径、
    UNC 始终按真实绝对路径解析。

    相对路径优先按 ``base``（命令实际生效的工作目录，即 run_shell 的
    workdir）解析，未提供时回落到 ``workspace`` 根——与
    ``_resolve_shell_working_dir`` 保持一致，避免「工作区子目录 workdir +
    ``..`` 回到工作区其他目录」被误判为逃逸到工作区外。
    """
    s = (raw or "").strip()
    if "$" in s:
        expanded = _expand_shell_env_vars(s)
        if expanded is not None:
            s = expanded
    s = os.path.expandvars(s)
    if not s:
        return (base or workspace).resolve()
    # Windows “D:\\...”
    if len(s) >= 2 and s[1] == ":":
        return Path(s).expanduser().resolve()
    if s.startswith("\\\\"):
        return Path(s).resolve()
    if s.startswith("/") and platform.system() != "Windows":
        return Path(s).expanduser().resolve()
    # Git Bash：/d/path /c/Users/...
    if len(s) >= 3 and s[0] == "/" and s[1].isalpha() and s[2] == "/":
        return Path(s).resolve()
    # 虚拟根：/subdir → workspace/subdir
    if s.startswith("/"):
        rest = s.lstrip("/")
        if not rest:
            return workspace.resolve()
        return (workspace / rest).resolve()
    p = Path(s).expanduser()
    if p.is_absolute():
        return p.resolve()
    return ((base or workspace) / s).resolve()


def _paths_inside_workspace(cmd: str, workspace: Path, base: Optional[Path] = None) -> bool:
    """检查命令中的路径 token 是否落在 workspace 根下。"""
    return not _outside_workspace_tokens(cmd, workspace, base=base)


_WINDOWS_PROGRAM_EXEC_SUFFIXES = frozenset({".exe", ".cmd", ".bat"})

_WRITE_OR_DELETE_CMD_PREFIX = (
    r"(?:rm|rmdir|unlink|del|erase|mv|move|cp|copy|xcopy|robocopy|"
    r"ren|rename|chmod|chown|chgrp|attrib|truncate|install|dd|tee|"
    r"remove-item|ri|move-item|mi|copy-item|ci|cpi|rename-item|rni|"
    r"set-content|sc|add-content|ac|clear-content|clc|out-file|new-item|ni|tee-object)"
)


def _windows_program_files_roots() -> List[Path]:
    if platform.system() != "Windows":
        return []
    raw_roots = [
        os.environ.get("PROGRAMFILES", ""),
        os.environ.get("PROGRAMFILES(X86)", ""),
        r"C:\Program Files",
        r"C:\Program Files (x86)",
    ]
    roots: List[Path] = []
    seen: set[str] = set()
    for raw in raw_roots:
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            resolved = Path(text).resolve()
        except Exception:
            continue
        key = str(resolved).lower()
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return roots


def _is_allowed_windows_program_executable(cmd: str, raw_path: str, resolved: Path) -> bool:
    """Allow read-only invocation of installed executables under Windows Program Files.

    Data files (e.g. .ini/.json/.txt), paths escaping Program Files via ``..``,
    and any write/delete/redirect targeting the executable (directly or via an
    assigned variable) remain strictly flagged as outside-workspace access.
    """
    if platform.system() != "Windows":
        return False
    raw = (raw_path or "").strip()
    if not raw or raw.endswith(("/", "\\")):
        return False
    if resolved.suffix.lower() not in _WINDOWS_PROGRAM_EXEC_SUFFIXES:
        return False
    roots = _windows_program_files_roots()
    resolved_canon = resolved.resolve()
    if not any(_is_path_under(resolved_canon, root) and resolved_canon != root.resolve() for root in roots):
        return False

    escaped = re.escape(raw)
    # Never exempt redirect targets or write/delete command targets.
    if re.search(
        rf"(?:>>?|\b(?:out-file|set-content|add-content|tee-object|tee)\b"
        rf"(?:\s+-[A-Za-z0-9_-]+(?:\s+[^\s;|&]+)?)*)\s*[\"']?{escaped}[\"']?",
        cmd,
        re.IGNORECASE,
    ):
        return False
    if re.search(
        rf"(?:^|[;&|(\n\r])\s*{_WRITE_OR_DELETE_CMD_PREFIX}\b[^;&|\n\r]*{escaped}",
        cmd,
        re.IGNORECASE,
    ):
        return False
    # If assigned to a shell/PowerShell variable, verify that variable is not
    # targeted by any redirect or write/delete command either.
    for m in re.finditer(
        rf"(\$?[A-Za-z_][A-Za-z0-9_]*)\s*=\s*[\"']?{escaped}[\"']?",
        cmd,
        re.IGNORECASE,
    ):
        var_name = m.group(1)
        if var_name.startswith("$"):
            var_pat = re.escape(var_name)
        else:
            var_pat = rf"(?:\$\{{?{re.escape(var_name)}\}}?|%{re.escape(var_name)}%)"
        if re.search(
            rf"(?:>>?|\b{_WRITE_OR_DELETE_CMD_PREFIX}\b[^;&|\n\r]*)\s*[\"']?{var_pat}(?![A-Za-z0-9_])",
            cmd,
            re.IGNORECASE,
        ):
            return False
    return True


def _fallback_tokens_for_unbalanced_shell(cmd: str) -> List[str]:
    """Extract scannable tokens when ``shlex.split`` fails due to nested/unbalanced quotes.

    Preserves well-formed quoted relative/home paths intact (e.g. ``"..\\..\\my file.txt"``)
    and tokenizes remaining unquoted segments so relative ``..`` escapes cannot hide behind
    an unclosed quote.
    """
    tokens: List[str] = []
    for pat in (r'"([^"]*)"', r"'([^']*)'"):
        for m in re.finditer(pat, cmd):
            inner = (m.group(1) or "").strip()
            if not inner or _looks_like_fake_path_span(inner):
                continue
            if ".." in inner or inner.startswith("~"):
                tokens.append(inner)
    masked = _mask_safe_quoted_spans(cmd)
    for part in re.split(r"[\s;|&]+", masked):
        cleaned = part.strip().strip("\"'(),")
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _normalize_path_scan_token(raw: str) -> Optional[str]:
    """把 shell token 规范化成可判断的路径字面量；返回 None 表示不是路径。"""
    s = (raw or "").strip()
    if not s:
        return None
    # 变量赋值：$var="..." → 取等号右侧，剥尾分号与引号
    m = _ASSIGN_RE.match(s)
    if m:
        s = m.group(1).strip()
        s = s.rstrip(";").strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
            s = s[1:-1].strip()
        # 引号未闭合或被切段时，首段仍可能带前导引号；剥掉它才能认出盘符/file://路径，
        # 避免真实越权被放过。
        elif s[:1] in ("'", '"'):
            s = s[1:].strip()
    elif s.endswith(";"):
        # 裸 token 尾部附带语句分号（如 `file:///D:/.../r.html;`）
        s = s.rstrip(";").strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"":
            s = s[1:-1].strip()
    if not s:
        return None
    # 展开 PowerShell `$env:VAR` / `${env:VAR}` 与 `$HOME` / `${HOME}` 变量引用
    if "$" in s:
        expanded = _expand_shell_env_vars(s)
        if expanded is None:
            return None
        s = expanded.strip()
        if not s:
            return None
    # file:// URL → 本地路径
    if s.lower().startswith("file://"):
        return _file_url_to_local_path(s)
    if _URL_SCHEME_RE.match(s):
        return None  # 其他 scheme 不是本地路径
    # 盘符 / UNC 原样保留（真实路径，交给后续判断）
    if re.match(r"^[A-Za-z]:", s) or re.match(r"^\\\\[A-Za-z0-9._$?-]", s):
        return s
    # 含转义引号的代码碎片（JSON 字面量、python -c 片段），除非显式含父目录穿越
    if ('\\"' in s or "\\'" in s) and not _PARENT_TRAVERSAL_RE.search(s):
        return None
    # 纯反斜杠/引号/分隔符，没有可识别内容（保留 `..`、`~`、非 Windows `/` 以及含 Unicode 词字符的路径）
    if not (
        ".." in s
        or s.startswith("~")
        or (platform.system() != "Windows" and s.startswith("/"))
        or re.search(r"\w", s)
    ):
        return None
    return s


_PATTERN_VALUE_FLAGS = frozenset({
    "-pattern", "-match", "-notmatch", "-cmatch", "-imatch", "-cnotmatch", "-inotmatch",
    "-like", "-notlike", "-clike", "-ilike", "-cnotlike", "-inotlike",
    "-replace", "-creplace", "-ireplace", "-split", "-csplit", "-isplit",
    "-filter", "-include", "-exclude", "--regexp", "--glob",
})
_PATTERN_FLAG_PREFIXES = ("--regexp=", "--pattern=", "-pattern:", "--glob=")
_REGEX_E_VERBS = frozenset({"grep", "egrep", "fgrep", "rg", "sed"})
_CD_VERBS = frozenset({"cd", "chdir", "set-location", "sl"})
_CD_FLAGS = frozenset({"/d", "-literalpath", "-path", "--"})
_REGEX_META_RE = re.compile(r"[+*?^$()\[\]{}]")


def _looks_like_regex_or_escape_token(raw: str) -> bool:
    """True for regex/escape literals (not drive/UNC/traversal paths) that contain `\\` or `|`."""
    if not raw or _PARENT_TRAVERSAL_RE.search(raw):
        return False
    # Windows filenames never contain `|`; an argument containing `|` (outside unquoted pipe ops) is a regex alternation.
    if "|" in raw:
        return True
    if re.match(r"^[A-Za-z]:[\\/]", raw) or re.match(r"^\\\\[A-Za-z0-9._$?-]+\\", raw):
        return False
    # Leading-backslash regex escape like `\s+`, `\d+`, `\.bak`, `\[OK\]`, `\n`
    if raw.startswith("\\") and not raw.startswith("\\\\"):
        if _REGEX_META_RE.search(raw) or re.fullmatch(r"\\[nrtbfavdsSwWbB0.]", raw):
            return True
    return False


def _segment_cd_target(seg: List[str]) -> Optional[str]:
    """Return the directory argument when `seg` is a `cd`/`chdir`/`Set-Location`/`sl` statement."""
    if not seg:
        return None
    verb = Path(seg[0]).name.lower()
    if verb not in _CD_VERBS:
        return None
    i = 1
    while i < len(seg) and seg[i].lower() in _CD_FLAGS:
        i += 1
    if i >= len(seg):
        return None
    target = _unwrap_outer_shell_quotes(str(seg[i] or "").strip())
    if not target or target.startswith(("-", "$", "%")) or _looks_like_fake_path_span(target):
        return None
    return target


def _outside_workspace_tokens(cmd: str, workspace: Path, base: Optional[Path] = None) -> list:
    """Return the raw path tokens in ``cmd`` that resolve outside ``workspace``.

    Mirrors the historical classification inside ``_paths_inside_workspace``
    while exposing *which* tokens caused the escape, so callers can decide
    whether the out-of-workspace access is benign (e.g. a read-only git ``-C``
    pointing at a repository outside the workspace).

    Relative tokens resolve against ``base`` (the effective command working
    directory) when provided, advancing per statement across in-workspace ``cd``
    statements so mid-command ``cd`` updates subsequent relative paths without
    hiding pre-``cd`` escapes.
    """
    wroot = workspace.resolve()
    initial_base = base if base is not None else wroot
    cur_base = initial_base
    cd_shifted = False
    outside = []
    seen = set()

    def _remember(raw: str) -> None:
        if raw not in seen:
            seen.add(raw)
            outside.append(raw)

    def _looks_like_external_path_literal(raw: str) -> bool:
        if re.match(r"^[A-Za-z]:", raw) or raw.startswith("\\\\") or raw.startswith("~"):
            return True
        if platform.system() != "Windows" and raw.startswith("/"):
            return True
        return bool(_PARENT_TRAVERSAL_RE.search(raw))

    def _is_abs_literal(raw: str) -> bool:
        return bool(
            re.match(r"^[A-Za-z]:", raw)
            or raw.startswith("\\\\")
            or raw.startswith("~")
            or (platform.system() != "Windows" and raw.startswith("/"))
        )

    def _check_candidate(raw: str, *, active_base: Optional[Path] = None, pin_resolved: bool = False) -> None:
        if not raw or _is_posix_special_path_skip_workspace_check(raw):
            return
        use_base = active_base if active_base is not None else cur_base
        try:
            candidate = _resolve_shell_token_for_workspace_restrict(raw, wroot, base=use_base)
        except Exception:
            # 解析不了的 token 不能把整条命令判成越权；
            # 只要它看起来像绝对路径 / 家目录 / 父目录穿越，仍按越界记录。
            if _looks_like_external_path_literal(raw):
                _remember(raw)
            return
        if _is_path_under(candidate, wroot):
            return
        if _is_allowed_windows_program_executable(cmd, raw, candidate):
            return
        # When `cd` changed working directories across statements, emit the resolved
        # absolute path for relative escapes so downstream re-resolution against the
        # final `exec_base` cannot accidentally pull a pre-`cd` escape back inside.
        _remember(str(candidate) if (pin_resolved and not _is_abs_literal(raw)) else raw)

    for raw_path in _extract_absolute_paths(cmd):
        normalized = _normalize_path_scan_token(raw_path)
        if normalized is not None:
            _check_candidate(normalized, active_base=initial_base)

    try:
        tokens = _shell_lex_split_for_workspace_path_scan(cmd)
        segments = _shell_chain_segments(tokens)
    except ValueError:
        segments = [_fallback_tokens_for_unbalanced_shell(cmd)]

    has_mid_cd = any(_segment_cd_target(_strip_leading_assignments(s)) is not None for s in segments[1:])

    for seg in segments:
        seg_body = _strip_leading_assignments(seg)
        verb = Path(seg_body[0]).name.lower() if seg_body else ""
        if verb.endswith(".exe"):
            verb = verb[:-4]

        # Handle `cd` / `Set-Location` target against the current working directory first;
        # adopt it for subsequent statements ONLY when it stays inside workspace.
        cd_target = _segment_cd_target(seg_body)
        if cd_target is not None:
            norm_cd = _normalize_path_scan_token(cd_target)
            if norm_cd is not None:
                _check_candidate(norm_cd, active_base=cur_base, pin_resolved=has_mid_cd or cd_shifted)
                try:
                    next_base = _resolve_shell_token_for_workspace_restrict(norm_cd, wroot, base=cur_base)
                    if _is_path_under(next_base, wroot):
                        cur_base = next_base
                        cd_shifted = True
                except Exception:
                    pass
            continue

        inline_flags = _INTERPRETER_INLINE_FLAGS.get(verb, frozenset()) if verb in _RUN_SHELL_PATH_PASSTHROUGH_BASE else frozenset()
        is_ps = verb in {"powershell", "pwsh"}
        skip_next_pattern = False
        i = 0
        n = len(seg)
        while i < n:
            token = seg[i]
            raw_tok = _unwrap_outer_shell_quotes(str(token or "").strip())
            i += 1
            if not raw_tok or raw_tok in {"|", "||", "&&", ";", ">", ">>", "<"}:
                skip_next_pattern = False
                continue
            low_tok = raw_tok.lower()
            if skip_next_pattern:
                skip_next_pattern = False
                continue
            # Interpreter inline code flags (`python -c`, `node -e`, `powershell -Command`):
            # scan embedded path literals inside the code string rather than treating the code blob as one path.
            if inline_flags and low_tok in inline_flags and i < n:
                if is_ps and low_tok in {"-encodedcommand", "-enc", "-e"}:
                    code_str = _decode_encoded_powershell(str(seg[i] or ""))
                    i += 1
                elif is_ps and low_tok in {"-c", "-command"}:
                    code_str = " ".join(str(x or "") for x in seg[i:])
                    i = n
                else:
                    code_str = _unwrap_outer_shell_quotes(str(seg[i] or ""))
                    i += 1
                for code_path in _extract_paths_from_code_string(code_str, include_relative_traversal=True):
                    norm_cp = _normalize_path_scan_token(code_path)
                    if norm_cp is not None:
                        _check_candidate(norm_cp, active_base=cur_base, pin_resolved=has_mid_cd or cd_shifted)
                continue
            if low_tok in _PATTERN_VALUE_FLAGS or (low_tok == "-e" and verb in _REGEX_E_VERBS):
                skip_next_pattern = True
                continue
            if low_tok.startswith(_PATTERN_FLAG_PREFIXES):
                continue
            raw = raw_tok
            redirect = re.match(r"^\d*(?:>{1,2}|<)(.+)$", raw)
            if redirect:
                raw = redirect.group(1).strip().strip("\"'")
            if not raw or raw in {"&1", "&2", "&-"}:
                continue
            raw = _normalize_path_scan_token(raw)
            if raw is None:
                continue
            if raw.startswith("-") and not raw.startswith(("-./", "-..\\")):
                continue
            if _looks_like_regex_or_escape_token(raw):
                continue
            path_like = (
                raw.startswith((".", "~"))
                or "/" in raw
                or "\\" in raw
            )
            if not path_like:
                continue
            # Drive/UNC/POSIX absolute paths were already checked above. Checking
            # them again is harmless and ensures relative symlinks are resolved.
            _check_candidate(raw, active_base=cur_base, pin_resolved=has_mid_cd or cd_shifted)
    return outside


# Git subcommands that only read repository state. A read-only git invocation
# may legitimately use ``-C``/``--git-dir``/``--work-tree`` to point at a
# repository outside the workspace; that is a pure read and should not be
# classified as external workspace access (Claude Code/Codex both allow
# read-only git by default). Write/network subcommands (push/fetch/clone/
# checkout/commit/reset/...) deliberately stay outside this set.
_READONLY_GIT_SUBCOMMANDS = frozenset(
    {
        "status", "log", "show", "shortlog", "reflog", "blame", "diff",
        "ls-files", "merge-base", "rev-parse", "rev-list", "describe",
        "name-rev", "count-objects", "symbolic-ref", "whatchanged", "fsck",
        "verify-commit", "verify-tag", "verify-pack", "grep", "help", "version",
    }
)


def _readonly_git_scope_ok(cmd: str, workspace: Path, base: Optional[Path] = None) -> bool:
    """True when every out-of-workspace token comes from a read-only git
    ``-C``/``--git-dir``/``--work-tree`` argument.

    Returns False as soon as a non-read-only git subcommand appears, or when
    an out-of-workspace path token has any other origin (``cat /x/f``,
    ``cd /x``, ...), so write/network/unknown external access keeps asking.
    """
    outside = _outside_workspace_tokens(cmd, workspace, base=base)
    if not outside:
        return True
    try:
        tokens = [
            _unwrap_outer_shell_quotes(str(t or "").strip())
            for t in _shell_lex_split_for_workspace_path_scan(cmd)
        ]
    except ValueError:
        return False
    targets = set()
    n = len(tokens)
    i = 0
    while i < n:
        token = tokens[i]
        if token.lower() not in ("git", "git.exe"):
            i += 1
            continue
        subcommand = None
        j = i + 1
        while j < n and tokens[j] not in {"&&", "||", ";", "|"}:
            tok = tokens[j]
            low = tok.lower()
            if tok == "-C":
                if j + 1 < n:
                    targets.add(tokens[j + 1])
                    j += 2
                    continue
            elif low in ("--git-dir", "--work-tree"):
                if j + 1 < n:
                    targets.add(tokens[j + 1])
                    j += 2
                    continue
            elif low.startswith("--git-dir=") or low.startswith("--work-tree="):
                targets.add(tok.split("=", 1)[1])
                j += 1
                continue
            elif low in ("-c", "--config-env"):
                if j + 1 < n:
                    j += 2
                    continue
                j += 1
                continue
            elif tok.startswith("-"):
                j += 1
                continue
            else:
                if subcommand is None:
                    subcommand = tok
                j += 1
                continue
        if subcommand not in _READONLY_GIT_SUBCOMMANDS:
            return False
        i = j
    return bool(outside) and all(out in targets for out in outside)


def _truncate_output(text: str, max_len: int = 10000) -> str:
    """Return shell output unchanged; central tool-result handling applies the shared cap."""
    return text if isinstance(text, str) else str(text)


def _posix_shell_eval_wrapper(script: str) -> str:
    """
    将用户脚本包成 ``eval <POSIX 安全引用>``：``bash/sh -c`` 对外层只解析 ``eval`` 与一个字面量参数，
    再由 ``eval`` 执行脚本内容，减轻对已含引号/反斜杠的字符串的二次破坏（思路类似 Claude Code shellQuoting）。
    """
    return f"eval {shlex.quote(script)}"


def _powershell_encoded_command_b64(script: str) -> str:
    """UTF-16 LE → Base64，供 ``powershell -EncodedCommand`` 使用。"""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


# Windows PowerShell 执行器：统一 UTF-8 I/O 的脚本前置（RUN_SHELL_PS_UTF8=0 可关闭）。
_RUN_SHELL_PS_UTF8_PRELUDE = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
    "$OutputEncoding=[Text.Encoding]::UTF8;"
    "$PSDefaultParameterValues['Get-Content:Encoding']='utf8';"
    "$PSDefaultParameterValues['Set-Content:Encoding']='utf8';"
    "$PSDefaultParameterValues['Add-Content:Encoding']='utf8';"
    "$ProgressPreference='SilentlyContinue';"
)


def _powershell_script_with_utf8_prelude(script: str, *, workdir: Optional[str] = None) -> str:
    """
    为 Windows PowerShell 脚本前置 UTF-8 输出配置，消除混合编码误码（2026-10-11 实测修复）：

    - ``[Console]::OutputEncoding``：PS 自有字符串（Write-Output 等）按 UTF-8 写出；同时统一
      对原生命令输出（含经 Select-Object 等管道）的读取编码——否则 node/python 的 UTF-8 输出
      经 GBK 读入后会被替换符损伤（如 ``✓`` 变 ``�?``），PS 中文按 GBK 写出也会在捕获侧变成
      ``���ٻع飨…``；
    - ``$OutputEncoding``：统一 PS 文本管道写入原生命令的编码（PS 5.1 默认为 ASCII）；
    - ``$PSDefaultParameterValues`` 文件读写默认 UTF-8（``Get-Content / Set-Content / Add-Content``）：
      PS 5.1 默认按 ANSI(GBK) 读无 BOM 文件，会把 UTF-8 文本读成 ``鐩綍绱㈠紩…`` 类误码（2026-10-11 实测）；
      BOM 文件仍按 BOM 优先（UTF-16 / UTF-8-BOM 读回正常），无 BOM 的 GBK/ANSI 文件需显式 ``-Encoding Default``；
    - ``$ProgressPreference``：顺带消除 CLIXML 进度记录噪音。实测设置后 ``chcp`` 仍为 936
      （仅改 .NET 侧编码，不动控制台代码页）。

    设为 ``RUN_SHELL_PS_UTF8=0`` 可关闭（恢复旧行为；主要影响“GBK 工具输出经管道”的场景）。
    """
    location = ""
    if workdir is not None:
        location = (
            "try { Set-Location -LiteralPath '" + str(workdir).replace("'", "''") + "' -ErrorAction Stop } "
            "catch { try { "
            # PS 5 normalizes every ancestor of C:\... even when the target
            # itself is accessible. A provider drive rooted at the authorized
            # cwd avoids granting access to C:\Users or the disk root.
            "New-PSDrive -Name SugarAgentWork -PSProvider FileSystem -Root '" + str(workdir).replace("'", "''") +
            "' -Scope Global -ErrorAction Stop | Out-Null; "
            "Set-Location -LiteralPath 'SugarAgentWork:\\' -ErrorAction Stop "
            "} catch { [Console]::Error.WriteLine($_.Exception.Message); exit 1 } }; "
            "[Environment]::CurrentDirectory = (Get-Location).ProviderPath; "
            "if ($env:SUGAR_AGENT_EGRESS_SCRATCH) { "
            "$env:TEMP = $env:SUGAR_AGENT_EGRESS_SCRATCH; "
            "$env:TMP = $env:SUGAR_AGENT_EGRESS_SCRATCH; "
            "$env:TMPDIR = $env:SUGAR_AGENT_EGRESS_SCRATCH }; "
        )
    if os.getenv("RUN_SHELL_PS_UTF8", "1").strip().lower() in ("0", "false", "no"):
        return location + script
    return _RUN_SHELL_PS_UTF8_PRELUDE + location + script


def _compose_shell_command(command: str, args: Optional[List[str]]) -> str:
    """
    拼成一条交给 shell 执行的命令。``args`` 使用 POSIX ``shlex.quote``，与 ``bash -lc`` / ``sh -c`` 一致。
    """
    c = (command or "").strip()
    if not args:
        return c
    tail = " ".join(shlex.quote(str(a)) for a in args)
    if not c:
        return tail
    return f"{c} {tail}"


# ``python -c`` 入口由运行时分配到全局 TempOutput；进程结束后删除。

_RE_PYTHON_MINUS_C_HEAD = re.compile(
    r"(?is)^(?P<exe>\s*(?:py|pythonw?|python\d*(?:\.\d+)?))\s+-c\s+"
)


def _split_trailing_shell_redirects(cmd: str) -> Tuple[str, str]:
    """分离末尾 ``2>&1``（可重复），返回 ``(core, suffix)``。"""
    s = cmd.rstrip()
    m = re.search(r"(?:\s+2>&1)+\s*$", s)
    if not m:
        return cmd, ""
    core = s[: m.start()].rstrip()
    suffix = s[m.start() :]
    return core, suffix


def _parse_double_quoted_python_c(rest: str) -> Tuple[str, str]:
    """``rest`` 以 ``"`` 开头；返回 (脚本正文, 闭合引号之后的尾部)。"""
    if not rest.startswith('"'):
        raise ValueError("expected double quote")
    i = 1
    out: List[str] = []
    n = len(rest)
    while i < n:
        ch = rest[i]
        if ch == "\\" and i + 1 < n:
            nxt = rest[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "r":
                out.append("\r")
            elif nxt in '"\\':
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
            continue
        if ch == '"':
            return "".join(out), rest[i + 1 :]
        out.append(ch)
        i += 1
    raise ValueError("unterminated double-quoted python -c payload")


def _parse_single_quoted_python_c(rest: str) -> Tuple[str, str]:
    """POSIX/bash 单引号：``''`` 表示字面 ``'``。"""
    if not rest.startswith("'"):
        raise ValueError("expected single quote")
    i = 1
    out: List[str] = []
    n = len(rest)
    while i < n:
        if rest[i] == "'" and i + 1 < n and rest[i + 1] == "'":
            out.append("'")
            i += 2
            continue
        if rest[i] == "'":
            return "".join(out), rest[i + 1 :]
        out.append(rest[i])
        i += 1
    raise ValueError("unterminated single-quoted python -c payload")


def _parse_python_c_payload_after_flag(rest: str) -> Optional[Tuple[str, str]]:
    """
    解析 ``-c`` 后的第一个参数（带引号或多字面无引号单行）。
    返回 ``(script, trailing)``；无法解析则 None。
    """
    rest = rest.lstrip()
    if not rest:
        return None
    if rest[0] == '"':
        try:
            return _parse_double_quoted_python_c(rest)
        except ValueError:
            return None
    if rest[0] == "'":
        try:
            return _parse_single_quoted_python_c(rest)
        except ValueError:
            return None
    line_end = rest.find("\n")
    chunk = rest if line_end == -1 else rest[:line_end]
    amp = chunk.find("&")
    if amp != -1:
        chunk = chunk[:amp]
    body = chunk.strip()
    trailing = rest[len(chunk) :]
    return body, trailing


def _python_c_body_should_materialize(script: str) -> bool:
    """Whether ``python -c`` payload is high-risk: multiline, ``$`` (PowerShell), or very long."""
    if not script.strip():
        return False
    if "\n" in script or "\r" in script:
        return True
    if "$" in script:
        return True
    if len(script) > 1600:
        return True
    return False


def _maybe_materialize_python_c_script(full_cmd: str, workspace: Path) -> Tuple[str, List[Path]]:
    """
    For risky ``py/python ... -c "<payload>"``, write payload to runtime scratch and run ``python <path>``
    to avoid nested quoting / PowerShell ``$`` expansion. Caller must ``unlink`` returned paths in ``finally``.
    """
    if (os.getenv("RUN_SHELL_MATERIALIZE_PYTHON_C") or "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return full_cmd, []

    core, suffix = _split_trailing_shell_redirects(full_cmd)
    m = _RE_PYTHON_MINUS_C_HEAD.match(core)
    if not m:
        return full_cmd, []

    exe = m.group("exe").strip()
    rest_after_flag = core[m.end() :]

    parsed = _parse_python_c_payload_after_flag(rest_after_flag)
    if parsed is None:
        return full_cmd, []
    script, trailing = parsed
    if trailing.strip():
        return full_cmd, []

    if not _python_c_body_should_materialize(script):
        return full_cmd, []

    try:
        ep_dir = runtime_files.current_run(WORK_DIR).scratch_dir
        path = ep_dir / f"_rs_{uuid.uuid4().hex}.py"
        path.write_text(script, encoding="utf-8", newline="\n")
    except OSError as e:
        logger.warning("run_shell: python -c materialize skipped (%s)", e)
        return full_cmd, []

    quoted_path = shlex.quote(str(path.resolve()))
    new_core = f"{exe} {quoted_path}"
    logger.info("run_shell: materialized python -c → %s", path)
    return new_core + suffix, [path]


def _unlink_run_shell_temp(paths: List[Path]) -> None:
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except OSError as e:
            logger.debug("run_shell ephemeral unlink %s: %s", p, e)


# Git Bash 下 CMD 风格 ``2>nul`` 会在当前目录误建名为 nul 的文件，改写为 ``/dev/null``。
_NUL_REDIRECT_FOR_BASH_RE = re.compile(
    r"(\d?&?>+\s*)[Nn][Uu][Ll](?=\s|$|[|&;)\n])"
)


def _rewrite_windows_nul_redirects_for_bash(command: str) -> str:
    """将 `>nul`、`2>nul` 等改写为 `/dev/null`，避免在 Git Bash 下误建 nul 文件。"""
    return _NUL_REDIRECT_FOR_BASH_RE.sub(r"\1/dev/null", command)


# 非交互子进程默认关闭 stdin，避免 ``rg``/``find`` 等无路径参数时从 stdin 读入挂死。
_RUN_CLI_STDIN_REDIRECT_RE = re.compile(r"(?:^|[\s;&|])<(?![<\(])\s*\S+")


def _run_cli_use_devnull_stdin(synthetic_command: str) -> bool:
    """是否对子进程使用 ``stdin=DEVNULL``。含 heredoc 或已显式 stdin 重定向时不关闭。"""
    if os.getenv("RUN_CLI_CLOSE_STDIN", "1").strip().lower() in ("0", "false", "no"):
        return False
    if "<<" in synthetic_command:
        return False
    if _RUN_CLI_STDIN_REDIRECT_RE.search(synthetic_command):
        return False
    return True


def _run_cli_subprocess_stdio_kwargs(synthetic_command: str) -> Dict[str, Any]:
    """Windows 稳定性：可选无控制台窗口；默认 stdin 断开以免工具阻塞在 stdin。"""
    out: Dict[str, Any] = {}
    if _run_cli_use_devnull_stdin(synthetic_command):
        out["stdin"] = subprocess.DEVNULL
    if platform.system() == "Windows":
        flags = 0
        if os.getenv("RUN_CLI_NO_WINDOW", "1").strip().lower() not in ("0", "false", "no"):
            flags |= hidden_flags()
        flags |= NEW_PROCESS_GROUP
        if flags:
            out["creationflags"] = flags
    else:
        out["start_new_session"] = True
    return out


async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
    """Terminate the shell and its children; data jobs often spawn a child Python process."""
    pid = getattr(process, "pid", None)
    if not pid:
        return
    if int(pid) in _agent_protected_process_ids():
        logger.error(
            "run_shell refused to terminate protected Agent process pid=%s",
            pid,
        )
        return
    if platform.system() == "Windows":
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(pid),
                "/T",
                "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                # 后端可能无控制台（pythonw/DETACHED），否则 taskkill 会闪一个可见控制台。
                creationflags=hidden_flags(),
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
        except Exception:
            logger.debug("taskkill failed for pid %s; falling back to process.kill()", pid, exc_info=True)
            try:
                process.kill()
            except ProcessLookupError:
                pass
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except Exception:
            logger.debug("killpg failed for pid %s; falling back to process.kill()", pid, exc_info=True)
            try:
                process.kill()
            except ProcessLookupError:
                pass


# ==================== run_shell 内存上限（进程级） ====================
# 旧实现对整个 Job 设置 JOB_OBJECT_LIMIT_JOB_MEMORY（进程树累计约 2GB），解压、
# 读大表、多进程并行等正常场景会被误杀，且只抛 MemoryError，排查成本极高。
# 现行口径：JOB_OBJECT_LIMIT_PROCESS_MEMORY（单进程提交内存），不再限制 job 总量。
class _ShellMemoryUnset:
    """用于区分“未传参（读环境变量）”与“显式 None（不限制）”的哨兵。"""

    def __repr__(self) -> str:
        return "<unset>"


_SHELL_MEMORY_UNSET = _ShellMemoryUnset()
_SHELL_MEMORY_MIN_MB = 128
_SHELL_MEMORY_LEGACY_MAX_MB = 32768
_SHELL_MEMORY_DEFAULT_FRACTION = 0.25
_SHELL_MEMORY_FALLBACK_MB = 2048
_SHELL_MEMORY_AUTO_WORDS = frozenset({"", "auto", "max", "physical", "default", "on"})
_SHELL_MEMORY_UNLIMITED_WORDS = frozenset(
    {"0", "none", "off", "no", "false", "unlimited", "nolimit", "-1"}
)
_SHELL_MEMORY_FAILURE_PATTERNS = (
    "memoryerror",
    "cannot allocate memory",
    "out of memory",
    "memory allocation failed",
    "allocation failed",
    "bad_alloc",
    "commit limit",
)
_PHYSICAL_MEMORY_MB: Optional[int] = None


def _physical_memory_mb() -> int:
    """本机物理内存（MB）；探测失败返回 0。结果按进程缓存一次。"""
    global _PHYSICAL_MEMORY_MB
    if _PHYSICAL_MEMORY_MB is not None:
        return _PHYSICAL_MEMORY_MB
    total = 0
    try:
        if platform.system() == "Windows":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            status = _MEMORYSTATUSEX()
            status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                total = int(status.ullTotalPhys)
        else:
            total = int(os.sysconf("SC_PHYS_PAGES")) * int(os.sysconf("SC_PAGE_SIZE"))
    except Exception:
        total = 0
    if total <= 0:
        try:
            import psutil

            total = int(psutil.virtual_memory().total)
        except Exception:
            total = 0
    _PHYSICAL_MEMORY_MB = total // (1024 * 1024) if total > 0 else 0
    return _PHYSICAL_MEMORY_MB


def _default_shell_memory_mb() -> int:
    """默认上限：物理内存 25%，夹在 2048～32768 MB；探测不到物理内存时回落 2048。"""
    physical = _physical_memory_mb()
    if physical <= 0:
        return _SHELL_MEMORY_FALLBACK_MB
    return max(
        _SHELL_MEMORY_FALLBACK_MB,
        min(int(physical * _SHELL_MEMORY_DEFAULT_FRACTION), _SHELL_MEMORY_LEGACY_MAX_MB),
    )


def _resolve_shell_job_memory_mb(raw: Any = _SHELL_MEMORY_UNSET) -> Optional[int]:
    """
    解析 run_shell 单进程内存上限（MB）；返回 ``None`` 表示不限制。

    - 不传：读 ``RUN_SHELL_PROCESS_MEMORY_MB``，兼容旧名 ``RUN_SHELL_JOB_MEMORY_MB``；
    - ``max`` / ``auto`` / ``physical``：本机物理内存（换机器无需改配置）；
    - ``unlimited`` / ``none`` / ``off`` / ``0``：不限制（仍保留进程数上限与 kill-on-close）；
    - 数字：按 128 ～ max(32768, 物理内存) 夹紧；
    - 非法值：回落默认值并记 warning，不再因 ``int()`` 抛错被静默吞掉。
    """
    if raw is _SHELL_MEMORY_UNSET:
        raw = os.getenv("RUN_SHELL_PROCESS_MEMORY_MB")
        if raw is None or not str(raw).strip():
            raw = os.getenv("RUN_SHELL_JOB_MEMORY_MB")
        if raw is None or not str(raw).strip():
            # 未配置：按物理内存 25% 取值，而不是静默变成“不限制”。
            return _default_shell_memory_mb()
    if raw is None:
        return None
    text = str(raw).strip().lower()
    physical = _physical_memory_mb()
    if text in _SHELL_MEMORY_UNLIMITED_WORDS:
        return None
    if text in _SHELL_MEMORY_AUTO_WORDS:
        return physical if physical > 0 else _default_shell_memory_mb()
    try:
        value = int(float(text))
    except (TypeError, ValueError):
        fallback = _default_shell_memory_mb()
        logger.warning(
            "run_shell: invalid memory limit %r; using %s MB (RUN_SHELL_PROCESS_MEMORY_MB)",
            raw,
            fallback,
        )
        return fallback
    if value == 0:
        return None
    if value < 0:
        logger.warning(
            "run_shell: negative memory limit %r; using %s MB (RUN_SHELL_PROCESS_MEMORY_MB)",
            raw,
            _default_shell_memory_mb(),
        )
        return _default_shell_memory_mb()
    ceiling = max(_SHELL_MEMORY_LEGACY_MAX_MB, physical)
    return max(_SHELL_MEMORY_MIN_MB, min(value, ceiling))


def _run_shell_memory_limit_hint(
    output: str, returncode: int, limit_mb: Optional[int]
) -> str:
    """非零退出且输出像内存分配失败时，点明是执行器上限而不是机器缺内存。"""
    if not limit_mb or returncode == 0:
        return ""
    text = (output or "").lower()
    if not any(pattern in text for pattern in _SHELL_MEMORY_FAILURE_PATTERNS):
        return ""
    return (
        "\n---\nHints:\n"
        f"- 命令里的单个进程触发了 run_shell 内存上限 {int(limit_mb)} MB"
        "（JOB_OBJECT_LIMIT_PROCESS_MEMORY，按进程计，不按整个进程树累计），"
        "本机仍有空闲内存时也会失败。放宽方式：run_shell 传 memory_limit_mb=<MB>；"
        "或设置 RUN_SHELL_PROCESS_MEMORY_MB=<MB> / max（=本机物理内存）/ unlimited（不限制），"
        "重启后端生效。"
    )


def _windows_run_shell_job_limits_disabled() -> bool:
    """``RUN_SHELL_WINDOWS_JOB_LIMITS=0`` 时完全不使用 Job Object。"""
    return os.getenv("RUN_SHELL_WINDOWS_JOB_LIMITS", "1").strip().lower() in {
        "0",
        "false",
        "no",
        "off",
    }


def _assign_windows_run_shell_job(
    pid: int, memory_limit_mb: Any = _SHELL_MEMORY_UNSET
) -> Any:
    """Place a Shell tree in a bounded Windows Job Object when available.

    ``memory_limit_mb`` 为**单进程**提交内存上限（MB）：不传按环境变量解析，
    ``None`` 表示不限制内存（仍保留进程数上限与 kill-on-close）。
    """

    if platform.system() != "Windows" or not pid:
        return None
    if _windows_run_shell_job_limits_disabled():
        return None
    try:
        import win32api
        import win32con
        import win32job

        process_limit = max(
            2,
            min(int(os.getenv("RUN_SHELL_MAX_PROCESSES", "64")), 512),
        )
        memory_mb = _resolve_shell_job_memory_mb(memory_limit_mb)
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation
        )
        basic = info["BasicLimitInformation"]
        # 进程数上限 + 句柄关闭即杀；内存限制只针对单进程，避免误伤合法的多进程并行。
        flags = basic["LimitFlags"] & 0xFFFFFFFF
        flags &= ~(
            win32job.JOB_OBJECT_LIMIT_JOB_MEMORY
            | win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        )
        flags |= (
            win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            | win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        if memory_mb:
            flags |= win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        basic["LimitFlags"] = flags
        basic["ActiveProcessLimit"] = process_limit
        info["JobMemoryLimit"] = 0
        info["ProcessMemoryLimit"] = int(memory_mb) * 1024 * 1024 if memory_mb else 0
        win32job.SetInformationJobObject(
            job, win32job.JobObjectExtendedLimitInformation, info
        )
        process_handle = win32api.OpenProcess(
            win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE,
            False,
            int(pid),
        )
        try:
            win32job.AssignProcessToJobObject(job, process_handle)
        finally:
            win32api.CloseHandle(process_handle)
        return job
    except Exception:
        # Some hosts already place Agent in a non-nestable Job Object. Keep
        # command execution compatible while retaining preflight protection.
        logger.debug(
            "run_shell: unable to assign Windows Job limits for pid=%s",
            pid,
            exc_info=True,
        )
        return None


def _close_windows_run_shell_job(job: Any) -> None:
    if job is None:
        return
    try:
        import win32api

        win32api.CloseHandle(job)
    except Exception:
        logger.debug("run_shell: unable to close Windows Job handle", exc_info=True)


def _is_windows_wsl_system_bash(path: str) -> bool:
    """
    ``C:\\Windows\\System32\\bash.exe`` 等为 WSL 启动入口，不是 Git Bash。
    ``shutil.which("bash")`` 在 Windows 上常优先命中它，导致一切命令变成 WSL 安装提示与乱码。
    """
    try:
        p = Path(path).resolve()
    except OSError:
        return False
    parts = [x.lower() for x in p.parts]
    if p.name.lower() != "bash.exe":
        return False
    return "system32" in parts or "syswow64" in parts


def _windows_bash_executable() -> Optional[str]:
    """
    解析用于 run_shell 的 bash.exe：**优先 Git for Windows**，再查 PATH 中非 WSL 的 bash。
    可用 ``RUN_SHELL_BASH`` 指定完整路径或可执行名（若指向 System32 的 WSL bash 仍会使用，仅当你显式配置时）。
    """
    explicit = (os.getenv("RUN_SHELL_BASH") or "").strip()
    if explicit:
        ep = Path(explicit)
        if ep.is_file():
            return str(ep.resolve())
        w = shutil.which(explicit)
        if w:
            return w
        return None

    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    for c in (
        os.path.join(pf, "Git", "bin", "bash.exe"),
        os.path.join(pf, "Git", "usr", "bin", "bash.exe"),
        os.path.join(pf86, "Git", "bin", "bash.exe"),
    ):
        if Path(c).is_file():
            return str(Path(c).resolve())

    w = shutil.which("bash")
    if w and not _is_windows_wsl_system_bash(w):
        return w
    return None


def _windows_powershell_executable() -> Optional[str]:
    """
    Windows：用于无 Git Bash 时的回退执行器（``powershell.exe`` / ``pwsh``）。
    可用 ``RUN_SHELL_POWERSHELL`` 指定完整路径或可执行名。

    未显式配置时优先使用 System32 Windows PowerShell。PATH 可能由宿主应用
    注入私有 ``pwsh``；该目录不一定被 egress helper 的 AppContainer 授权，
    即使普通进程能够执行，也会在受限启动时失败。
    """
    explicit = (os.getenv("RUN_SHELL_POWERSHELL") or "").strip()
    if explicit:
        ep = Path(explicit)
        if ep.is_file():
            return str(ep.resolve())
        w = shutil.which(explicit)
        if w:
            return w
        return None
    sys_root = os.environ.get("SystemRoot", r"C:\Windows")
    ps_bundled = (
        Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    if ps_bundled.is_file():
        return str(ps_bundled.resolve())
    for name in ("powershell", "pwsh"):
        w = shutil.which(name)
        if w:
            return w
    return None


def _agent_python_dir_safe_for_bash_path_prepend() -> bool:
    """若当前解释器是 WindowsApps 商店别名/存根，前置其目录会恶化子进程 shell 内对 python 的解析。"""
    try:
        parts = Path(sys.executable).resolve().parts
    except OSError:
        return False
    return "WindowsApps" not in parts


def _bundled_subprocess_python_bin_dir() -> Optional[str]:
    """
    仓库源码运行或 PyInstaller one-folder 分发包内的 ``python/`` 目录（嵌入式解释器）。
    存在时优先于当前解释器及系统 PATH，以便 ``run_shell`` 中 ``python`` 指向内置环境；
    不存在时返回 ``None``，由调用方自然回退到当前/系统 Python。
    """
    if getattr(sys, "frozen", False):
        try:
            root = Path(sys.executable).resolve().parent
        except OSError:
            return None
    else:
        root = PROJECT_ROOT
    bundled = root / "python"
    if platform.system() == "Windows":
        if (bundled / "python.exe").is_file():
            return str(bundled)
        return None
    for name in ("python3", "python"):
        if (bundled / name).is_file():
            return str(bundled)
    # python-build-standalone 布局（macOS 桌面版）：python/bin/python3
    for name in ("python3", "python"):
        if (bundled / "bin" / name).is_file():
            return str(bundled / "bin")
    return None


def _shell_path_prepend_dirs() -> List[str]:
    """run_shell 子进程 PATH 前置目录（前者优先于后者）：内置 python\\、Scripts、再 exe 所在目录（若允许）。"""
    dirs: List[str] = []
    bundled = _bundled_subprocess_python_bin_dir()
    if bundled:
        dirs.append(bundled)
        if platform.system() == "Windows":
            scripts = Path(bundled) / "Scripts"
            if scripts.is_dir():
                dirs.append(str(scripts))
    if _agent_python_dir_safe_for_bash_path_prepend():
        try:
            ex_parent = str(Path(sys.executable).resolve().parent)
        except OSError:
            ex_parent = ""
        if ex_parent and (not dirs or os.path.normcase(dirs[-1]) != os.path.normcase(ex_parent)):
            dirs.append(ex_parent)
    return dirs


def _run_shell_env_with_prepended_agent_python_dir(base: Dict[str, str]) -> Dict[str, str]:
    """
    复制子进程环境并按 RUN_CLI_PREPEND_AGENT_PYTHON_DIR 前置 PATH：
    frozen 且存在同级 ``python/`` 时优先使用该内置解释器目录；否则前置 ``sys.executable`` 所在目录（规则同上）。
    """
    env = dict(base)
    if os.getenv("RUN_CLI_PREPEND_AGENT_PYTHON_DIR", "1").strip().lower() in (
        "0",
        "false",
        "no",
    ):
        return env
    dirs = _shell_path_prepend_dirs()
    if not dirs:
        return env
    tail = env.get("PATH", "")
    for d in reversed(dirs):
        tail = d + os.pathsep + tail
    env["PATH"] = tail
    return env


def _run_cli_should_use_bash_on_windows() -> bool:
    """
    Windows：若配置允许则经 ``bash -lc`` 执行（POSIX），否则走 PowerShell。
    RUN_SHELL_USE_BASH：未设或 1 / true = 若找到 bash 则使用；0 / false = 跳过 bash 仅用 PowerShell。
    """
    if platform.system() != "Windows":
        return False
    try:
        from security import egress_helper_enabled

        if egress_helper_enabled():
            return False
    except Exception:
        pass
    raw = (os.getenv("RUN_SHELL_USE_BASH") or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False
    return _windows_bash_executable() is not None


def _posix_use_bash_shell() -> bool:
    """非 Windows：默认使用 PATH 中的 ``bash``；``RUN_SHELL_USE_BASH=0`` 时改用 ``sh -c``。"""
    if (os.getenv("RUN_SHELL_USE_BASH") or "").strip().lower() in ("0", "false", "no", "off"):
        return False
    return shutil.which("bash") is not None


def describe_run_shell_executor_for_prompt(language: str = "zh-CN") -> str:
    """
    Short host-accurate shell backend line for the ``## Environment`` system block.

    Detailed syntax rules live in the ``sugar-agent-manual`` skill (references/03-tools.md) so the
    per-request environment block stays small.
    """
    is_en = str(language or "").strip().lower() in {"en", "en-us", "en-gb", "english"}
    if platform.system() == "Windows":
        if _run_cli_should_use_bash_on_windows():
            b = _windows_bash_executable() or "bash.exe"
            if is_en:
                return (f"- **run_shell executor (this host)**: **Git Bash / bash** — `{b}`; use bash syntax, "
                        "never bare CMD (`dir /s /b`); assume no `wc`/`head`/`grep`, prefer Python; timeout 600 s. "
                        "(Details: `sugar-agent-manual` → references/03-tools.md)")
            return (f"- **run_shell 执行器（本机）**：**Git Bash / bash** — `{b}`；用 bash 语法，不要粘裸 CMD"
                    "（如 `dir /s /b`）；不要假设有 `wc`/`head`/`grep`，缺失时用 Python；超时 600 秒。"
                    "（细节见 `sugar-agent-manual` → references/03-tools.md）")
        ps = _windows_powershell_executable()
        if ps:
            if is_en:
                return (f"- **run_shell executor (this host)**: **PowerShell** — `{ps}`; use PowerShell syntax, "
                        "not Bash `&&`/`||`; `$` expands inside double quotes; timeout 600 s. "
                        "(Details: `sugar-agent-manual` → references/03-tools.md)")
            return (f"- **run_shell 执行器（本机）**：**PowerShell** — `{ps}`；用 PowerShell 语法，不要用 Bash 的 "
                    "`&&`/`||`；双引号里的 `$` 会被展开；超时 600 秒。"
                    "（细节见 `sugar-agent-manual` → references/03-tools.md）")
        if is_en:
            return ("- **run_shell executor (this host)**: **Unavailable** — neither Git Bash nor PowerShell was "
                    "found; `run_shell` fails until one is installed.")
        return ("- **run_shell 执行器（本机）**：**不可用** — 未找到 Git Bash 或 PowerShell；"
                "安装其中之一前 `run_shell` 会失败。")
    if _posix_use_bash_shell():
        b = shutil.which("bash") or "bash"
        if is_en:
            return (f"- **run_shell executor (this host)**: **bash** — `{b}`; do not assume every POSIX utility "
                    "exists; timeout 600 s. (Details: `sugar-agent-manual` → references/03-tools.md)")
        return (f"- **run_shell 执行器（本机）**：**bash** — `{b}`；不要假设所有 POSIX 工具都存在；超时 600 秒。"
                "（细节见 `sugar-agent-manual` → references/03-tools.md）")
    shp = shutil.which("sh") or "/bin/sh"
    if is_en:
        return (f"- **run_shell executor (this host)**: **sh** — `{shp}`; timeout 600 s. "
                "(Details: `sugar-agent-manual` → references/03-tools.md)")
    return (f"- **run_shell 执行器（本机）**：**sh** — `{shp}`；超时 600 秒。"
            "（细节见 `sugar-agent-manual` → references/03-tools.md）")


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """原子写入：先写临时文件，再原子替换目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        original_mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        original_mode = None
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temporary)
    # Keep the string's line endings byte-for-byte.  Python's default
    # ``newline=None`` performs platform translation on Windows (LF -> CRLF),
    # which turns a small apply_patch edit into a whole-file review diff and
    # needlessly changes files that were stored with LF endings.
    # 根因：固定 .tmp 会相互覆盖，replace 失败也会残留；仅清理本次独占创建的 staging。
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(content)
        if original_mode is not None and os.name != "nt":
            os.chmod(temp_path, original_mode)
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _read_file_range_max_bytes() -> int:
    """按行号读取时使用 readlines() 整文件载入；超过此字节则拒绝，避免超大文件占满内存。"""
    return max(512 * 1024, int(os.getenv("READ_FILE_RANGE_MAX_BYTES", str(16 * 1024 * 1024))))


def _read_file_sniff_unreadable_text(path: Path) -> Optional[str]:
    """
    在全文读取前检查：明显二进制 / 常见非文本格式。返回人类可读错误串；可读文本返回 None。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(8192)
    except OSError as e:
        return f"Failed to read file: {e}"
    # 先识别常见格式（其头部可能含 \\x00，如 JPEG APP0）
    if len(head) >= 3 and head[:3] == b"\xff\xd8\xff":
        return "File appears to be JPEG image content, but its extension is not an image extension; rename or copy it to a .jpg file and read it again to view it."
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "File appears to be PNG image content, but its extension is not an image extension; rename or copy it to a .png file and read it again to view it."
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "File appears to be GIF image content, but its extension is not an image extension; rename or copy it to a .gif file and read it again to view it."
    if head.startswith(b"RIFF") and b"WEBP" in head[:16]:
        return "File appears to be WebP image content, but its extension is not an image extension; rename or copy it to a .webp file and read it again to view it."
    if head.startswith(b"%PDF"):
        return "File appears to be PDF. Convert to text or Markdown first; do not read as plain text."
    if b"\x00" in head:
        return (
            "File appears binary (null bytes in header). "
            "Do not use read_file for binary; use web_download, run_shell, or convert first."
        )
    return None


# read_file 透明读图：命中这些扩展名时直接走附件准入，返回 [文本信封, image 块]。
_READ_FILE_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def _image_downscale_note(ref: Dict[str, Any]) -> str:
    """归一化缩过图时给出回原图的坐标换算提示（对齐 DSH read_image 信封）。"""
    original = ref.get("originalDimensions")
    if not isinstance(original, dict):
        return ""
    try:
        ow, oh = int(original["width"]), int(original["height"])
        w, h = int(ref["width"]), int(ref["height"])
    except (KeyError, TypeError, ValueError):
        return ""
    if not (ow and oh and w and h):
        return ""
    x, y = ow / w, oh / h
    fx, fy = f"{x:.2f}", f"{y:.2f}"
    advice = (
        f"multiply coordinates by {fx}"
        if fx == fy
        else f"multiply x coordinates by {fx} and y coordinates by {fy}"
    )
    return f" (downscaled from {ow}x{oh} px; {advice} to locate features in the original file)"


def _read_file_image_error(display: str, store: Any, exc: Exception) -> str:
    """把附件准入错误映射为模型可恢复的纯文本说明。"""
    code = str(getattr(exc, "code", "") or "")
    if code == "IMAGES_TOO_LARGE":
        limits = getattr(store, "limits", None)
        quota = ""
        if limits is not None:
            quota = (
                f" (limits: {limits.max_image_bytes} bytes, {limits.max_image_pixels} pixels, "
                f"max side {limits.max_image_dimension} px)"
            )
        return f"Error: image too large to view: {display}{quota}. Downscale it first and read the smaller copy."
    if code == "UNSUPPORTED_IMAGE_TYPE":
        return (
            f"Error: cannot decode {display} as an image; read_file presents PNG/JPEG/WebP/GIF/BMP files. "
            "The file may be truncated, corrupt, or in a different format."
        )
    if code == "ATTACHMENT_QUOTA_EXCEEDED":
        return f"Error: attachment storage is full; cannot stage {display} for viewing."
    if code == "ATTACHMENT_WRITE_FAILED":
        return f"Error: could not store a normalized copy of {display}: {exc}"
    return f"Error: could not read image {display}" + (f" ({code})" if code else "") + f": {exc}"


def _read_file_image_output(path: Path) -> Any:
    """把图片文件读成模型可看的 [文本信封, image 块]。

    复用附件准入（字节/像素/边长校验、BMP 转换、归一化、内容寻址去重），
    失败时返回可恢复的纯文本错误。路径与敏感资源校验由调用方完成。
    """
    display = _format_path_for_tool_output(path)
    try:
        from attachments import AttachmentError, get_attachment_store

        store = get_attachment_store()
    except Exception as exc:
        return f"Error: image support is unavailable ({exc}); {display} was not read."
    try:
        ref = store.save_path(path)
    except AttachmentError as exc:
        return _read_file_image_error(display, store, exc)
    except Exception as exc:
        return f"Error: could not read image {display}: {exc}"
    envelope = (
        f"<path>{display}</path>\n"
        f"<type>image</type>\n"
        f"<content>\n"
        f"{ref.get('mediaType')} image, {ref.get('width')}x{ref.get('height')} px, "
        f"{ref.get('bytes')} bytes{_image_downscale_note(ref)}\n"
        f"</content>"
    )
    return [
        {"type": "text", "text": envelope},
        {"type": "image", "attachment": ref},
    ]


def _fuzzy_find_replacement_segment(content: str, search: str) -> Tuple[Optional[str], Optional[str]]:
    """
    精确匹配失败时，按「逐行 strip 后相等」的连续行块做唯一匹配。
    返回 (片段, None) 或 (None, 错误说明)。
    """
    if not search:
        return None, "search string is empty"
    search_norm = search.replace("\r\n", "\n")
    stripped_needle_lines = [ln.strip() for ln in search_norm.split("\n")]
    if not stripped_needle_lines or all(x == "" for x in stripped_needle_lines):
        return None, "invalid search (empty lines only)"
    k = len(stripped_needle_lines)
    lines = content.splitlines(keepends=True)
    candidates: List[str] = []
    for i in range(len(lines) - k + 1):
        window = lines[i : i + k]
        if [ln.strip() for ln in window] == stripped_needle_lines:
            candidates.append("".join(window))
    if len(candidates) == 1:
        return candidates[0], None
    if len(candidates) > 1:
        return None, f"ambiguous fuzzy match: {len(candidates)} line blocks match when ignoring leading/trailing spaces per line"
    return None, "no fuzzy line-block match (try exact substring or use_regex)"


class _RunShellProgressPublisher:
    """Rate-limit subprocess output while preserving stdout/stderr ordering."""

    def __init__(
        self,
        sink: Optional[Callable[[str, str], Awaitable[None] | None]],
        *,
        flush_seconds: float = 0.04,
        flush_chars: int = 8192,
        max_chars: int = 65536,
    ) -> None:
        self._sink = sink
        self._flush_seconds = max(0.001, float(flush_seconds))
        self._flush_chars = max(1, int(flush_chars))
        self._max_chars = max(1, int(max_chars))
        self._accepted_chars = 0
        self._truncation_emitted = False
        self._pending: List[Tuple[str, str]] = []
        self._pending_chars = 0
        self._timer: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()
        self._emit_lock = asyncio.Lock()
        # Pipe reader tasks may be cancelled before returning their local
        # chunks. Retain raw bytes independently, including with no live sink.
        self.output_bytes = {"stdout": bytearray(), "stderr": bytearray()}

    async def push(self, stream_name: str, text: str) -> None:
        if self._sink is None or not text:
            return
        batch: List[Tuple[str, str]] = []
        async with self._lock:
            stream = "stderr" if stream_name == "stderr" else "stdout"
            remaining = max(0, self._max_chars - self._accepted_chars)
            accepted = text[:remaining]
            self._accepted_chars += len(accepted)
            if len(text) > len(accepted) and not self._truncation_emitted:
                accepted += (
                    "\n... [实时输出已截断；完整结果将在工具结束后按结果策略提供] ...\n"
                )
                self._truncation_emitted = True
            if not accepted:
                return
            if self._pending and self._pending[-1][0] == stream:
                previous_stream, previous_text = self._pending[-1]
                self._pending[-1] = (previous_stream, previous_text + accepted)
            else:
                self._pending.append((stream, accepted))
            self._pending_chars += len(accepted)
            if self._pending_chars >= self._flush_chars:
                batch = self._take_pending_locked()
                timer = self._timer
                self._timer = None
                if timer is not None and timer is not asyncio.current_task():
                    timer.cancel()
            elif self._timer is None:
                self._timer = asyncio.create_task(self._flush_after_delay())
        if batch:
            await self._publish(batch)

    def _take_pending_locked(self) -> List[Tuple[str, str]]:
        batch = self._pending
        self._pending = []
        self._pending_chars = 0
        return batch

    async def _flush_after_delay(self) -> None:
        try:
            await asyncio.sleep(self._flush_seconds)
            await self.flush()
        except asyncio.CancelledError:
            pass

    async def _publish(self, batch: List[Tuple[str, str]]) -> None:
        if self._sink is None:
            return
        async with self._emit_lock:
            for stream_name, text in batch:
                try:
                    result = self._sink(
                        stream_name,
                        redact_sensitive_tool_text(text),
                    )
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    logger.debug("run_shell progress sink failed", exc_info=True)

    async def flush(self) -> None:
        batch: List[Tuple[str, str]] = []
        async with self._lock:
            batch = self._take_pending_locked()
            if self._timer is asyncio.current_task():
                self._timer = None
        if batch:
            await self._publish(batch)

    async def close(self) -> None:
        timer = self._timer
        self._timer = None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
            try:
                await timer
            except asyncio.CancelledError:
                pass
        await self.flush()


def _run_shell_stream_max_chars() -> int:
    try:
        return max(4096, int(os.getenv("RUN_SHELL_STREAM_MAX_CHARS", "65536")))
    except (TypeError, ValueError):
        return 65536


async def _read_run_shell_pipe(
    pipe: Optional[asyncio.StreamReader],
    stream_name: str,
    publisher: _RunShellProgressPublisher,
) -> bytes:
    if pipe is None:
        return b""
    chunks: List[bytes] = []
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        chunk = await pipe.read(4096)
        if not chunk:
            break
        chunks.append(chunk)
        publisher.output_bytes[stream_name].extend(chunk)
        await publisher.push(stream_name, decoder.decode(chunk, final=False))
    tail = decoder.decode(b"", final=True)
    if tail:
        await publisher.push(stream_name, tail)
    return b"".join(chunks)


async def _communicate_run_shell_process(
    process: asyncio.subprocess.Process,
    publisher: _RunShellProgressPublisher,
) -> Tuple[bytes, bytes]:
    stdout_task = asyncio.create_task(
        _read_run_shell_pipe(process.stdout, "stdout", publisher)
    )
    stderr_task = asyncio.create_task(
        _read_run_shell_pipe(process.stderr, "stderr", publisher)
    )
    try:
        stdout, stderr, _ = await asyncio.gather(
            stdout_task,
            stderr_task,
            process.wait(),
        )
        return stdout, stderr
    finally:
        await publisher.close()


async def run_shell(
    command: str,
    workdir: Optional[str] = None,
    timeout_ms: Optional[int] = None,
    login: Optional[bool] = None,
    restrict_to_workspace: bool = True,
    # Legacy arguments remain accepted for saved sessions and older clients.
    args: Optional[List[str]] = None,
    working_dir: Optional[str] = None,
    timeout: Optional[int] = None,
    run_in_background: bool = False,
    memory_limit_mb: Optional[int] = None,
) -> str:
    """
    Run a command through a shell: ``command`` and optional ``args`` are merged into one command line.
    Uses ``bash`` (Git Bash on Windows when available; otherwise PATH on Unix) under ``-lc`` / ``-c`` with an inner
    ``eval`` + POSIX ``shlex.quote`` to reduce re-parsing of quoted fragments; on Windows without bash, uses
    ``powershell -EncodedCommand`` (UTF-16LE Base64). Errors if PowerShell is missing when bash is unavailable.
    On Unix without bash (or ``RUN_SHELL_USE_BASH=0``), uses ``sh -c`` with the same ``eval`` wrapper.
    In restricted modes, the central application policy reviews external paths,
    network access, destructive commands, and unknown dynamic code before this
    function runs. On Windows, ``2>nul`` is rewritten to ``/dev/null`` on the
    bash path only.

    External tool name is ``run_shell`` (OpenAI tools schema and dispatch).

    Env vars: ``RUN_CLI_CLOSE_STDIN``, ``RUN_CLI_NO_WINDOW`` (Windows), ``RUN_CLI_BASH_LOGIN``,
    ``RUN_SHELL_USE_BASH`` (Windows: ``0`` skips bash → PowerShell only), ``RUN_SHELL_BASH``,
    ``RUN_SHELL_POWERSHELL``, ``RUN_SHELL_PS_UTF8`` (``0`` 关闭 PowerShell UTF-8 前置),
    ``RUN_CLI_PREPEND_AGENT_PYTHON_DIR`` — see code / harness docs.

    Memory guard: every process placed in the command's Job Object is capped by
    ``RUN_SHELL_PROCESS_MEMORY_MB`` (legacy alias ``RUN_SHELL_JOB_MEMORY_MB``) — a number in MB, or
    ``max``/``auto`` (this host's physical RAM), ``unlimited``/``0`` (no cap). Default is 25% of
    physical RAM clamped to 2048–32768 MB. The cap is per process, not per process tree, so parallel
    workers are not penalised. ``memory_limit_mb`` overrides it for one call (``0`` = unlimited).

    **Nested quoting / long ``python -c``**: when thresholds match, ``-c`` body is written under global
    ``WORK_DIR/TempOutput/scratch`` as a temp ``.py``, executed as ``python <path>``, then deleted (disable with
    ``RUN_SHELL_MATERIALIZE_PYTHON_C=0``). Edge cases may still fail—prefer writing scripts explicitly.
    Decoded PowerShell scripts still follow PowerShell semantics.
    """
    full_cmd = _compose_shell_command(command, args)
    if not isinstance(run_in_background, bool):
        return "Error: run_in_background must be a boolean."
    effective_workdir = workdir if workdir is not None else working_dir
    if timeout_ms is not None:
        effective_timeout = max(0.001, min(float(timeout_ms) / 1000.0, 600.0))
    else:
        effective_timeout = max(0.001, min(float(timeout if timeout is not None else 30), 600.0))
    shell_memory_limit_mb = (
        _resolve_shell_job_memory_mb()
        if memory_limit_mb is None
        else _resolve_shell_job_memory_mb(memory_limit_mb)
    )
    use_login = (
        bool(login)
        if login is not None
        else os.getenv("RUN_CLI_BASH_LOGIN", "1").strip().lower() not in ("0", "false", "no", "off")
    )
    if not full_cmd.strip():
        return "Error: empty command (provide command and/or args)."
    enforce_leaf("process.exec", full_cmd)
    if _text_mentions_sensitive_tool_resource(full_cmd) or _text_mentions_sensitive_tool_resource(effective_workdir or ""):
        return _sensitive_tool_resource_error("shell access")

    active = active_security_context()
    shell_started = time.monotonic()

    async def report_state(status, result, process, publisher=None):
        sink = _run_shell_state_sink.get()
        if sink is None:
            return
        payload = {"status": status, "result": result, "executed": process is not None,
                   "process_state": ("running" if status == "running" else
                                     "stopped" if process is not None and process.returncode is not None else "unknown"),
                   "exit_code": process.returncode if process is not None else None,
                   "duration_ms": int((time.monotonic() - shell_started) * 1000)}
        if publisher is not None:
            for channel in ("stdout", "stderr"):
                payload[channel] = redact_sensitive_tool_text(
                    _decode_cli_subprocess_bytes(bytes(publisher.output_bytes[channel])))
        output = sink(payload)
        if inspect.isawaitable(output):
            await output
    from execution_services.shell import jobs_enabled, execute_prepared
    managed_execution = bool(active and jobs_enabled())
    if run_in_background and not managed_execution:
        return "Error: background execution requires an authorized Agent session and the execution-tools plugin."
    # Agent self-protection is a non-bypassable controller invariant. Full
    # access removes ordinary approvals; it never grants permission to kill or
    # replace the process that is executing this tool call.
    self_protection_reason = _agent_self_protection_reason(full_cmd)
    if self_protection_reason:
        return f"Error: Command blocked by Agent self-protection: {self_protection_reason}"
    # Standalone/legacy callers without the central execution scope retain the
    # old guard. Normal Agent calls have already asked for and consumed a
    # digest-bound approval for destructive commands, including in full access.
    if active is None and _is_dangerous(full_cmd):
        return (
            "Error: Command blocked by safety guard. "
            + _dangerous_command_guidance(full_cmd)
        )

    ephemeral_py: List[Path] = []
    process_job = None
    scratch_lease = runtime_files.current_run(WORK_DIR).hold()
    try:
        wroot = active_tool_work_dir()
        full_cmd, ephemeral_py = _maybe_materialize_python_c_script(full_cmd, wroot)

        # 2. 工作目录：默认在 WORK_DIR。Legacy restrict_to_workspace is
        # accepted but intentionally ignored; central authorization owns scope.
        cwd = _resolve_shell_working_dir(effective_workdir, wroot)

        # 3. 统一 shell 管线（bash 优先）
        process = None
        progress_publisher = None
        try:
            child_env = _subprocess_env_for_shell()
            spawn_kw = _run_cli_subprocess_stdio_kwargs(full_cmd)

            bash_exe: Optional[str] = None
            if platform.system() == "Windows":
                # Git Bash installations outside the application tree are not
                # generally executable from an AppContainer without an
                # administrator changing Git's ACLs.  The system PowerShell
                # binary is AppContainer-readable and preserves the helper's
                # network boundary, so prefer it while egress isolation is on.
                if _run_cli_should_use_bash_on_windows():
                    bash_exe = _windows_bash_executable()
            else:
                if _posix_use_bash_shell():
                    bash_exe = shutil.which("bash")

            process: Optional[asyncio.subprocess.Process] = None

            if bash_exe:
                shell_env = _run_shell_env_with_prepended_agent_python_dir(child_env)
                shell_env.setdefault("LANG", "C.UTF-8")
                shell_env.setdefault("LC_ALL", "C.UTF-8")
                shell_env.setdefault("LC_CTYPE", "C.UTF-8")
                user_cmd = (
                    _rewrite_windows_nul_redirects_for_bash(full_cmd)
                    if platform.system() == "Windows"
                    else full_cmd
                )
                bash_wrapped = _posix_shell_eval_wrapper(user_cmd)
                bash_argv = (
                    [bash_exe, "-lc", bash_wrapped] if use_login else [bash_exe, "-c", bash_wrapped]
                )
                prepared = prepare_egress_launch(
                    bash_argv,
                    shell_env,
                    command=full_cmd,
                    active_context=active_security_context(),
                )
                if managed_execution:
                    managed_result = await execute_prepared(prepared, cwd, spawn_kw, full_cmd,
                        effective_timeout, run_in_background, ephemeral_py, active,
                        _run_shell_output_sink.get(), _run_shell_interrupt_check.get(),
                        memory_limit_mb=shell_memory_limit_mb)
                    if managed_result is not None:
                        return managed_result
                process = await asyncio.create_subprocess_exec(
                    *prepared.argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=prepared.env,
                    **spawn_kw,
                )
            elif platform.system() == "Windows":
                ps_exe = _windows_powershell_executable()
                if not ps_exe:
                    return (
                        "Error: On Windows, run_shell requires Git Bash or PowerShell. "
                        "Install Git for Windows, or ensure powershell.exe / pwsh is available "
                        "(set RUN_SHELL_POWERSHELL to a full path if needed)."
                    )
                if (os.getenv("RUN_SHELL_USE_BASH") or "").strip().lower() in (
                    "1",
                    "true",
                    "yes",
                    "on",
                    "force",
                ):
                    from security import egress_helper_enabled

                    if not egress_helper_enabled():
                        logger.warning(
                            "RUN_SHELL_USE_BASH requested but no bash.exe found; using PowerShell"
                        )
                win_env = _run_shell_env_with_prepended_agent_python_dir(child_env)
                ps_enc = _powershell_encoded_command_b64(
                    _powershell_script_with_utf8_prelude(full_cmd, workdir=str(cwd))
                )
                ps_argv = [
                    ps_exe,
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-EncodedCommand",
                    ps_enc,
                ]
                prepared = prepare_egress_launch(
                    ps_argv,
                    win_env,
                    command=full_cmd,
                    active_context=active_security_context(),
                )
                if managed_execution:
                    managed_result = await execute_prepared(prepared, cwd, spawn_kw, full_cmd,
                        effective_timeout, run_in_background, ephemeral_py, active,
                        _run_shell_output_sink.get(), _run_shell_interrupt_check.get(),
                        memory_limit_mb=shell_memory_limit_mb)
                    if managed_result is not None:
                        return managed_result
                process = await asyncio.create_subprocess_exec(
                    *prepared.argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=prepared.env,
                    **spawn_kw,
                )
            else:
                sh_path = shutil.which("sh") or "/bin/sh"
                sh_env = _run_shell_env_with_prepended_agent_python_dir(child_env)
                sh_argv = [sh_path, "-c", _posix_shell_eval_wrapper(full_cmd)]
                prepared = prepare_egress_launch(
                    sh_argv,
                    sh_env,
                    command=full_cmd,
                    active_context=active_security_context(),
                )
                if managed_execution:
                    managed_result = await execute_prepared(prepared, cwd, spawn_kw, full_cmd,
                        effective_timeout, run_in_background, ephemeral_py, active,
                        _run_shell_output_sink.get(), _run_shell_interrupt_check.get(),
                        memory_limit_mb=shell_memory_limit_mb)
                    if managed_result is not None:
                        return managed_result
                process = await asyncio.create_subprocess_exec(
                    *prepared.argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=prepared.env,
                    **spawn_kw,
                )
            scratch_lease.track_process(process.pid)
            process_job = _assign_windows_run_shell_job(
                int(process.pid or 0), shell_memory_limit_mb
            )
            try:
                progress_publisher = _RunShellProgressPublisher(
                    _run_shell_output_sink.get(),
                    max_chars=_run_shell_stream_max_chars(),
                )
                await report_state("running", "", process)
                communicate_task = asyncio.create_task(
                    _communicate_run_shell_process(process, progress_publisher)
                )
                # interrupt 监控：轮询回调标志，触发时杀掉子进程树
                async def _interrupt_watcher() -> None:
                    check = _run_shell_interrupt_check.get()
                    while not communicate_task.done():
                        if check and check():
                            logger.info("run_shell: interrupt detected, killing process tree (pid=%s)", process.pid)
                            await _kill_process_tree(process)
                            return
                        await asyncio.sleep(0.5)
                watcher = asyncio.create_task(_interrupt_watcher())
                try:
                    stdout, stderr = await asyncio.wait_for(
                        communicate_task, timeout=effective_timeout
                    )
                finally:
                    if not watcher.done():
                        watcher.cancel()
                        try:
                            await watcher
                        except (asyncio.CancelledError, Exception):
                            pass
            except asyncio.TimeoutError:
                await _kill_process_tree(process)
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                await progress_publisher.close()
                partial = []
                for stream_name in ("stdout", "stderr"):
                    raw = bytes(progress_publisher.output_bytes[stream_name])
                    text = _truncate_output(_summarize_shell_stream_if_binary_like(
                        _decode_cli_subprocess_bytes(raw), raw, stream_name
                    ))
                    if text:
                        partial.append(("STDERR:\n" if stream_name == "stderr" else "") + text)
                stopped = "process terminated" if process.returncode is not None else "process stop state unknown"
                partial.append(f"Error: Command timed out after {effective_timeout} seconds; {stopped}")
                partial.append(f"Exit code: {process.returncode if process.returncode is not None else 'unknown'}")
                result = redact_sensitive_tool_text("\n".join(partial))
                await report_state("timed_out", result, process, progress_publisher)
                return result
            except asyncio.CancelledError:
                if process is not None:
                    await _kill_process_tree(process)
                    try:
                        await asyncio.wait_for(process.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass
                await progress_publisher.close()
                partial = []
                for channel in ("stdout", "stderr"):
                    raw = bytes(progress_publisher.output_bytes[channel])
                    text = _truncate_output(_decode_cli_subprocess_bytes(raw))
                    if text:
                        partial.append(("STDERR:\n" if channel == "stderr" else "") + text)
                partial.append("工具调用已被用户追问或取消打断。")
                partial.append("进程已确认停止。" if process.returncode is not None else "进程停止状态未知。")
                partial.append(f"Exit code: {process.returncode if process.returncode is not None else 'unknown'}")
                await report_state("interrupted", redact_sensitive_tool_text("\n".join(partial)), process, progress_publisher)
                raise

            # 4. 解码、二进制状输出摘要、截断
            out_text = _decode_cli_subprocess_bytes(stdout or b"")
            err_text = _decode_cli_subprocess_bytes(stderr or b"")
            out_text = _summarize_shell_stream_if_binary_like(out_text, stdout or b"", "stdout")
            err_text = _summarize_shell_stream_if_binary_like(err_text, stderr or b"", "stderr")
            out_text = _truncate_output(out_text)
            err_text = _truncate_output(err_text)

            # 5. 格式化输出
            parts = []
            if out_text:
                parts.append(out_text)
            if err_text.strip():
                parts.append(f"STDERR:\n{err_text}")
            rc = process.returncode if process.returncode is not None else -1
            parts.append(f"Exit code: {rc}")
            hint = _run_cli_stderr_hints(full_cmd, err_text, int(rc))
            if hint:
                parts.append(hint)
            memory_hint = _run_shell_memory_limit_hint(
                f"{out_text}\n{err_text}", int(rc), shell_memory_limit_mb
            )
            if memory_hint:
                parts.append(memory_hint)

            result = redact_sensitive_tool_text("\n".join(parts) if parts else "(no output)")
            await report_state("completed" if rc == 0 else "failed", result, process, progress_publisher)
            return result

        except Exception as e:
            logger.error(f"Command execution failed: {e}")
            if process is not None and process.returncode is None:
                await _kill_process_tree(process)
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
            partial = []
            if progress_publisher is not None:
                await progress_publisher.close()
                for channel in ("stdout", "stderr"):
                    raw = bytes(progress_publisher.output_bytes[channel])
                    text = _truncate_output(_decode_cli_subprocess_bytes(raw))
                    if text:
                        partial.append(("STDERR:\n" if channel == "stderr" else "") + text)
            partial.append(f"Error executing command: {str(e)}")
            if process is not None:
                partial.append(f"Exit code: {process.returncode if process.returncode is not None else 'unknown'}")
            result = redact_sensitive_tool_text("\n".join(partial))
            await report_state("failed", result, process, progress_publisher)
            return result


    finally:
        _close_windows_run_shell_job(process_job)
        _unlink_run_shell_temp(ephemeral_py)
        await asyncio.to_thread(scratch_lease.release)


TRASH_DIR = ".trash"
TRASH_SIZE_WARN_MB = int(os.getenv("TRASH_SIZE_WARN_MB", "500"))


def _delete_path_prohibited_reason(p: Path) -> Optional[str]:
    """禁止对会话目录、技能目录、回收站及其内容执行 delete_file。"""
    active = active_security_context()
    if active and active["context"].mode == PermissionMode.FULL_ACCESS:
        return None
    try:
        pr = p.resolve()
    except OSError:
        return None

    try:
        trash_root = (active_tool_work_dir() / TRASH_DIR).resolve()
        if pr == trash_root or _is_path_under(pr, trash_root):
            return (
                "Error: cannot delete the recycle folder (`.trash`) or its contents via delete_file. "
                "Use run_shell for manual cleanup only if the user explicitly requests it."
            )
    except OSError:
        pass

    session_roots: List[Path] = []
    for root in (SESSIONS_DIR, active_tool_work_dir() / "sessions"):
        try:
            session_roots.append(root.resolve())
        except OSError:
            continue
    seen_norm: set[str] = set()
    for sr in session_roots:
        key = os.path.normcase(os.path.normpath(str(sr)))
        if key in seen_norm:
            continue
        seen_norm.add(key)
        try:
            if pr == sr or _is_path_under(pr, sr):
                return (
                    "Error: cannot delete paths under the sessions directory via delete_file "
                    "(session persistence is protected)."
                )
        except OSError:
            continue

    try:
        skills_root = SKILLS_DIR.resolve()
        if pr == skills_root or _is_path_under(pr, skills_root):
            return (
                "Error: cannot delete paths under the skills directory via delete_file "
                "(skills library is protected)."
            )
    except OSError:
        pass

    return None


def delete_file(
    path: Optional[str] = None,
    target_directory: Optional[str] = None,
    ignore_errors: bool = False,
) -> str:
    """
    软删除：将文件或目录移动到 ``WORK_DIR/.trash/``（非物理删除），便于恢复与清理。
    目标名带时间戳前缀避免重名；待删除路径（文件或目录合计）超过 TRASH_SIZE_WARN_MB 时**拒绝移动**（不执行软删除），并提示用户在本机手动清理。
    禁止删除会话目录（``sessions``）、技能目录（``skills``）、回收站（``.trash``）及其内部路径。
    参数：`path` 为主；`target_directory` 为同义别名（与其它 IDE 一致）。
    """
    raw = _coalesce_str(path, target_directory)
    if not raw:
        return "Error: delete_file requires `path` (or alias `target_directory`)."
    try:
        p = safe_work_path(raw)
        enforce_leaf("fs.delete", p)
    except ValueError as e:
        return f"Error: {e}"
    if _path_is_sensitive_tool_resource(p):
        return _sensitive_tool_resource_error("delete")
    if not p.exists():
        if ignore_errors:
            return f"Ignored missing path: {raw}"
        return f"Error: path does not exist: {raw}"
    denied = _delete_path_prohibited_reason(p)
    if denied:
        return denied
    was_dir = p.is_dir()

    def _approx_delete_size_mb(target: Path) -> int:
        try:
            if target.is_file():
                return int(target.stat().st_size) // (1024 * 1024)
            total = 0
            for f in target.rglob("*"):
                if f.is_file():
                    try:
                        total += f.stat().st_size
                    except OSError:
                        pass
            return total // (1024 * 1024)
        except Exception:
            return 0

    size_mb = _approx_delete_size_mb(p)
    if size_mb > TRASH_SIZE_WARN_MB:
        kind = "directory" if was_dir else "file"
        return (
            f"Error: {kind} size (~{size_mb} MB) exceeds TRASH_SIZE_WARN_MB ({TRASH_SIZE_WARN_MB} MB). "
            f"No soft-delete was performed (nothing moved to `.trash`). "
            f"Please delete or shrink manually on this machine (e.g. file manager, or run_shell after explicit user consent), "
            f"or raise TRASH_SIZE_WARN_MB in .env if appropriate."
        )
    trash_root = (active_tool_work_dir() / TRASH_DIR).resolve()
    try:
        trash_root.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return f"Error: cannot create recycle folder: {e}"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    dest_name = f"{ts}_{p.name}"
    dest = trash_root / dest_name
    n = 0
    while dest.exists():
        n += 1
        dest = trash_root / f"{ts}_{n}_{p.name}"
    try:
        shutil.move(str(p), str(dest))
    except Exception as e:
        if ignore_errors:
            logger.debug("delete_file ignored move failure for %s", raw, exc_info=True)
            return f"Ignored delete_file failure for {raw}: {e}"
        return f"Error: {e}"
    kind = "directory" if was_dir else "file"
    return (
        f"Moved {kind} to recycle folder `{_format_path_for_tool_output(trash_root)}`: "
        f"{_format_path_for_tool_output(dest)} (original: {raw})"
    )


# ==================== 文件工具（保持同步，但可在并行执行时用 to_thread 包装）====================
def _human_file_size(num: int) -> str:
    if num < 0:
        return "?"
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KiB"
    if num < 1024**3:
        return f"{num / 1024 / 1024:.1f} MiB"
    return f"{num / 1024**3:.1f} GiB"


_READ_FILE_VIRTUAL_LINE_CHARS = 1000
_LS_DEFAULT_LINE_COUNT_MAX_BYTES = 5 * 1024 * 1024


def _virtualize_text_lines(lines: List[str], max_chars: int = _READ_FILE_VIRTUAL_LINE_CHARS) -> List[str]:
    virtual: List[str] = []
    limit = max(1, int(max_chars or _READ_FILE_VIRTUAL_LINE_CHARS))
    for line in lines:
        has_newline = line.endswith("\n")
        body = line[:-1] if has_newline else line
        if body == "":
            virtual.append("\n" if has_newline else "")
            continue
        for i in range(0, len(body), limit):
            chunk = body[i : i + limit]
            if i + limit < len(body):
                chunk += "\n"
            elif has_newline:
                chunk += "\n"
            virtual.append(chunk)
    return virtual


def read_file(
    path: Optional[str] = None,
    target_directory: Optional[str] = None,
    file_path: Optional[str] = None,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    line_count: Optional[int] = None,
) -> Union[str, List[Dict[str, Any]]]:
    """
    按行读取文本文件，或直接查看图片文件（PNG/JPEG/WebP/GIF/BMP）。
    文本：推荐提供 start_line / line_count；旧 end_line 参数仍兼容；二进制嗅探保持原行为。
    图片：命中图片扩展名时忽略行范围参数，返回 [文本信封, image 块]；大图自动归一化/缩放，
    不要另行安装图片库或写转换脚本；模型未声明图片输入时在执行前返回可解释错误（提示切换识图模型，
    或把图片交给能识图的子代理），不产生图片块。
    路径不限制在 WORK_DIR（平台绝对路径可指向任意可读位置；相对/虚拟 / 同以往映射到工作区）。
    目标文件：`path`（主）或同义 `target_directory`，或历史别名 `file_path`。

    规程：纯文本可直接读；`.ppt/.pptx`、`.pdf` 等应先转为 Markdown 再分析；表格/大数据应用
    先查看结构（字段、维度、行数）再分段读取。
    """
    raw = _coalesce_str(path, target_directory, file_path)
    if not raw:
        return "Error: read_file requires `path` (or alias `target_directory`, or legacy `file_path`)."
    if start_line is None:
        start_line = 1
    if end_line is None:
        count = 200 if line_count is None else int(line_count)
        if count <= 0:
            return "Error: read_file line_count must be a positive integer."
        end_line = int(start_line) + count - 1
    try:
        path = resolve_unrestricted_path(raw)
        enforce_leaf("fs.read", path)
        if _path_is_sensitive_tool_resource(path):
            return _sensitive_tool_resource_error("read")
        if not path.is_file():
            return f"Failed to read file: not a file: {raw}.{_missing_path_hint(path)}".rstrip()
        st = path.stat()
    except Exception as e:
        return f"Failed to read file: {e}"

    if path.suffix.lower() in _READ_FILE_IMAGE_SUFFIXES:
        # 图片分支：行范围参数对图片无意义。模型未声明图片输入时在执行前挡下，
        # 避免入库后产生"模型看不到的图片"与后续请求异常。
        if _tool_model_image_input.get() is False:
            return (
                f"Error: the current model profile does not declare image input, so the image "
                f"{_format_path_for_tool_output(path)} was not loaded. Switch to an image-capable "
                "model profile, or hand the image to a subagent (`task` `file_attachments`)."
            )
        return _read_file_image_output(path)

    if st.st_size > _read_file_range_max_bytes():
        lim = _read_file_range_max_bytes()
        return (
            f"Error: file too large ({_human_file_size(st.st_size)}) for line-range read "
            f"(range-reader safety limit READ_FILE_RANGE_MAX_BYTES={lim}). "
            f"Path: {_format_path_for_tool_output(path)}"
        )

    bad = _read_file_sniff_unreadable_text(path)
    if bad:
        return bad

    s = max(1, int(start_line))
    requested_end = max(0, int(end_line))
    if requested_end < s:
        return f"(invalid range: end_line {requested_end} < start_line {s})\n"
    cache_key = str(path.resolve())
    try:
        from tool_text_range import read_range

        n, selected, stable = read_range(path, s, requested_end, width=_READ_FILE_VIRTUAL_LINE_CHARS)
    except Exception as e:
        return f"Failed to read file: {e}"
    if stable:
        with _read_file_line_count_cache_lock:
            if len(_read_file_line_count_cache) >= 512:
                _read_file_line_count_cache.pop(next(iter(_read_file_line_count_cache)), None)
            _read_file_line_count_cache[cache_key] = (int(st.st_mtime_ns), int(st.st_size), n)
    if n == 0:
        return "(empty file)\n"
    if s > n:
        return f"(file has {n} lines; start_line {s} is past end of file)\n"
    e = min(n, requested_end)
    body = "".join(selected)
    return redact_sensitive_tool_text(f"[lines {s}-{e} of {n}]\n" + body)


def write_file(
    path: Optional[str] = None,
    target_directory: Optional[str] = None,
    file_path: Optional[str] = None,
    contents: Optional[str] = None,
    content: Optional[str] = None,
    temporary: bool = False,
) -> str:
    raw = _coalesce_str(path, target_directory, file_path)
    body = contents if contents is not None else content
    if body is None:
        return "Error: write_file requires `contents` (or legacy `content`)."
    scratch_lease = None
    try:
        if not raw:
            outp = safe_work_path(AGENT_DEFAULT_WRITE_FILENAME)
        else:
            outp = safe_work_path(raw)
        enforce_leaf("fs.write", outp)
        if _path_is_sensitive_tool_resource(outp):
            return _sensitive_tool_resource_error("write")
        if temporary:
            owner = runtime_files.current_run(WORK_DIR)
            scratch_lease = owner.hold()
            outp = owner.temporary_path(raw or AGENT_DEFAULT_WRITE_FILENAME)
        _atomic_write_text(outp, body, encoding='utf-8')
        suffix = " (temporary; runtime-owned scratch, removed after execution)" if temporary else ""
        return f"Successfully wrote file: {_format_path_for_tool_output(outp)}{suffix}"
    except Exception as e:
        return f"Failed to write file: {e}"
    finally:
        if scratch_lease:
            scratch_lease.release()



def _line_count_file(p: Path) -> str:
    """文件内换行数（按 \\n 计）；目录/不可读/非文件返回 em dash。"""
    if not p.is_file():
        return "—"
    try:
        st = p.stat()
    except OSError:
        return "?"
    if st.st_size == 0:
        return "0"
    limit = _ls_line_count_max_bytes()
    if st.st_size > limit:
        return f"— (>{_human_file_size(limit)})"
    cache_key = str(p.resolve())
    with _read_file_line_count_cache_lock:
        cached = _read_file_line_count_cache.get(cache_key)
    if cached and cached[:2] == (int(st.st_mtime_ns), int(st.st_size)):
        return str(cached[2])
    try:
        n = 0
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                body = line[:-1] if line.endswith("\n") else line
                n += max(1, (len(body) + _READ_FILE_VIRTUAL_LINE_CHARS - 1) // _READ_FILE_VIRTUAL_LINE_CHARS)
    except (OSError, PermissionError, ValueError):
        return "?"
    with _read_file_line_count_cache_lock:
        if len(_read_file_line_count_cache) >= 512:
            _read_file_line_count_cache.pop(next(iter(_read_file_line_count_cache)), None)
        _read_file_line_count_cache[cache_key] = (int(st.st_mtime_ns), int(st.st_size), n)
    return str(n)


def _grep_max_match_lines() -> int:
    try:
        return max(1, int(os.getenv("GREP_MAX_MATCH_LINES", "2000")))
    except ValueError:
        return 2000


def _grep_line_max_chars() -> int:
    """单行匹配结果最大字符数，超出截断（保留关键词上下文）。"""
    try:
        return max(200, int(os.getenv("GREP_LINE_MAX_CHARS", "2000")))
    except ValueError:
        return 2000


def _grep_output_max_bytes() -> int:
    """grep 总输出字节数上限，超出提前终止并提示。"""
    try:
        return max(10_000, int(os.getenv("GREP_OUTPUT_MAX_BYTES", str(100 * 1024))))  # 默认 100KB
    except ValueError:
        return 100 * 1024


def _grep_file_max_bytes() -> int:
    """跳过超过此大小的文件（避免读入巨型 JSON / 数据文件）。"""
    try:
        return max(100_000, int(os.getenv("GREP_FILE_MAX_BYTES", str(5 * 1024 * 1024))))  # 默认 5MB
    except ValueError:
        return 5 * 1024 * 1024


def _glob_max_matches() -> int:
    try:
        return max(1, int(os.getenv("GLOB_MAX_MATCHES", "500")))
    except ValueError:
        return 500


def _windows_index_glob_spec(pattern: str) -> Optional[Tuple[bool, str]]:
    """Return ``(recursive, basename_glob)`` for filename-only patterns."""
    normalized = str(pattern or "").replace("\\", "/").strip()
    recursive = normalized.startswith("**/")
    basename_glob = normalized[3:] if recursive else normalized
    if not basename_glob or "/" in basename_glob or any(ch in basename_glob for ch in "[]"):
        return None
    return recursive, basename_glob


def _glob_to_windows_search_like(pattern: str) -> str:
    parts: List[str] = []
    for char in pattern:
        if char == "*":
            parts.append("%")
        elif char == "?":
            parts.append("_")
        elif char == "%":
            parts.append("[%]")
        elif char == "_":
            parts.append("[_]")
        elif char == "'":
            parts.append("''")
        else:
            parts.append(char)
    return "".join(parts)


def _query_windows_search_index(
    *,
    root: Path,
    filename_like: str,
    recursive: bool,
    max_results: int,
) -> Optional[List[Path]]:
    """Query Windows Search for filename candidates; return None if unavailable."""
    connection = None
    recordset = None
    try:
        import win32com.client  # type: ignore[import-untyped]

        connection = win32com.client.Dispatch("ADODB.Connection")
        connection.ConnectionTimeout = 2
        connection.CommandTimeout = 3
        connection.Open("Provider=Search.CollatorDSO;Extended Properties='Application=Windows';")

        scope = "file:" + str(root.resolve())
        scope = scope.replace("'", "''")
        scope_operator = "SCOPE" if recursive else "DIRECTORY"
        sql = (
            f"SELECT TOP {max(1, int(max_results))} System.ItemUrl FROM SYSTEMINDEX "
            f"WHERE {scope_operator}='{scope}' AND System.FileName LIKE '{filename_like}' "
            "ORDER BY System.ItemPathDisplay"
        )
        recordset = win32com.client.Dispatch("ADODB.Recordset")
        recordset.Open(sql, connection, 0, 1)

        results: List[Path] = []
        while not recordset.EOF:
            value = recordset.Fields.Item(0).Value
            if isinstance(value, str) and value.lower().startswith("file:"):
                raw_path = unquote(value[5:])
                if re.match(r"^/[A-Za-z]:/", raw_path):
                    raw_path = raw_path[1:]
                results.append(Path(raw_path))
            recordset.MoveNext()
        return results
    except Exception:
        return None
    finally:
        if recordset is not None:
            try:
                recordset.Close()
            except Exception:
                pass
        if connection is not None:
            try:
                connection.Close()
            except Exception:
                pass


def _glob_with_windows_index(root: Path, pattern: str, max_matches: int) -> Optional[List[Path]]:
    """Optional filename-only fast path. Empty/partial-unavailable results fall back to the filesystem."""
    enabled = os.getenv("GLOB_USE_WINDOWS_INDEX", "1").strip().lower() not in {"0", "false", "no", "off", ""}
    if not enabled or platform.system() != "Windows":
        return None
    spec = _windows_index_glob_spec(pattern)
    if spec is None:
        return None
    recursive, basename_glob = spec
    indexed = _query_windows_search_index(
        root=root,
        filename_like=_glob_to_windows_search_like(basename_glob),
        recursive=recursive,
        max_results=max_matches + 1,
    )
    if not indexed:
        return None

    from tool_glob import PRUNED_DIR_NAMES

    include_ignored = os.getenv("GLOB_INCLUDE_IGNORED", "0").strip().lower() in {
        "1", "true", "yes", "on"
    }
    pruned_dirs = set() if include_ignored else {name.lower() for name in PRUNED_DIR_NAMES}

    root_resolved = root.resolve()
    matches: List[Path] = []
    dropped_noise = False
    for candidate in indexed:
        try:
            resolved = candidate.resolve()
            rel_parts = resolved.relative_to(root_resolved).parts
            if not recursive and resolved.parent != root_resolved:
                continue
            if not fnmatch.fnmatch(resolved.name, basename_glob):
                continue
            lower_parts = [part.lower() for part in rel_parts]
            if "tempoutput" in lower_parts or (
                pruned_dirs and any(part in pruned_dirs for part in lower_parts[:-1])
            ):
                dropped_noise = True
                continue
            if not resolved.exists() or _path_is_sensitive_tool_resource(resolved):
                continue
        except (OSError, ValueError):
            continue
        matches.append(resolved)
    if dropped_noise and len(indexed) > max_matches and len(matches) <= max_matches:
        return None
    return matches or None


def _ls_max_entries() -> int:
    try:
        return max(1, int(os.getenv("LS_MAX_ENTRIES", "500")))
    except ValueError:
        return 500


def _ls_include_line_counts() -> bool:
    # Directory discovery should not silently open every text file.  Large
    # source folders measured 3.6-9.0 seconds merely to render a listing.
    # Callers that need line counts can opt in per call or through the env flag.
    return os.getenv("LS_INCLUDE_LINE_COUNTS", "0").strip().lower() in {"1", "true", "yes", "on"}


def _ls_line_count_max_bytes() -> int:
    try:
        return max(1, int(os.getenv("LS_LINE_COUNT_MAX_BYTES", str(_LS_DEFAULT_LINE_COUNT_MAX_BYTES))))
    except ValueError:
        return _LS_DEFAULT_LINE_COUNT_MAX_BYTES


_LS_TEXT_SUFFIXES = frozenset(
    {
        ".txt", ".text", ".md", ".markdown", ".rst", ".adoc", ".asciidoc",
        ".py", ".pyi", ".pyw", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx",
        ".vue", ".svelte", ".html", ".htm", ".css", ".scss", ".sass", ".less",
        ".json", ".jsonl", ".ndjson", ".json5", ".yaml", ".yml", ".toml", ".xml",
        ".xsl", ".xsd", ".svg", ".csv", ".tsv", ".log", ".ini", ".cfg", ".conf",
        ".properties", ".env", ".sh", ".bash", ".zsh", ".fish", ".ps1", ".psm1",
        ".psd1", ".bat", ".cmd", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp",
        ".hxx", ".cs", ".java", ".kt", ".kts", ".go", ".rs", ".rb", ".php",
        ".swift", ".scala", ".sql", ".r", ".lua", ".pl", ".pm", ".ex", ".exs",
        ".erl", ".hrl", ".fs", ".fsx", ".vb", ".gradle", ".groovy", ".dart",
        ".sol", ".proto", ".graphql", ".gql", ".tex", ".bib", ".lock", ".diff",
        ".patch", ".map", ".ipynb",
    }
)
_LS_TEXT_FILENAMES = frozenset(
    {
        "dockerfile", "makefile", "gnumakefile", "justfile", "procfile", "vagrantfile",
        "pipfile", "gemfile", "rakefile", "license", "licence", "copying", "notice",
        "readme", "changelog", "authors", "contributors", ".gitignore", ".gitattributes",
        ".gitmodules", ".dockerignore", ".editorconfig", ".npmrc", ".yarnrc",
        ".prettierrc", ".eslintrc", ".env",
    }
)


def _ls_is_text_file(path: Path) -> bool:
    """Recognize text/source files without opening arbitrary binary files."""
    name = path.name.lower()
    return (
        path.suffix.lower() in _LS_TEXT_SUFFIXES
        or name in _LS_TEXT_FILENAMES
        or name.startswith(".env.")
        or name.startswith("dockerfile.")
    )


_LS_ARCHIVE_SUFFIXES = (
    ".zip",
    ".zipx",
    ".7z",
    ".rar",
    ".tar",
    ".tgz",
    ".tbz",
    ".tbz2",
    ".txz",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
    ".cab",
)


def _ls_is_archive(path: Path) -> bool:
    """Return whether an ls entry is an archive whose contents are not inspected."""
    return path.name.lower().endswith(_LS_ARCHIVE_SUFFIXES)


def format_directory_listing(
    path: Path,
    *,
    max_entries: Optional[int] = None,
    include_line_counts: Optional[bool] = None,
) -> str:
    """
    目录清单文本：每行 名称、大小、行数。目录条目标记为 name/，大小与行数为 —。
    max_entries: 非 None 时只列出前 N 项并在末尾说明省略数（用于环境信息防止过长）。
    """
    if not path.is_dir():
        return f"Error: not a directory: {path}"
    try:
        all_entries = sorted(path.iterdir(), key=lambda p: p.name)
    except OSError as e:
        return f"Failed to list directory: {e}"
    omitted = 0
    if max_entries is not None and len(all_entries) > max_entries:
        omitted = len(all_entries) - max_entries
        entries = all_entries[:max_entries]
    else:
        entries = all_entries
    if not entries:
        return "  (empty)"
    rows: List[tuple] = []
    w = 0
    want_lines = _ls_include_line_counts() if include_line_counts is None else bool(include_line_counts)
    for entry in entries:
        if _path_is_sensitive_tool_resource(entry):
            continue
        display_name = entry.name + ("/" if entry.is_dir() else "")
        if entry.is_dir():
            size_s, line_s = "—", "—"
        elif _ls_is_archive(entry):
            # An archive is an opaque container for ls: neither its compressed
            # byte size nor a meaningless text line count belongs in the listing.
            size_s, line_s = "—", "—"
        else:
            try:
                sz = entry.stat().st_size
            except OSError:
                size_s, line_s = "?", "?"
            else:
                size_s = _human_file_size(sz)
                line_s = _line_count_file(entry) if want_lines and _ls_is_text_file(entry) else "—"
        rows.append((display_name, size_s, line_s))
        w = max(w, len(display_name))
    out_lines = [f"{name:<{w}}  {size:>10}  lines: {ln:>8}" for name, size, ln in rows]
    body = redact_sensitive_tool_text("\n".join(out_lines))
    if omitted:
        body += f"\n  ... ({omitted} more entries omitted)"
    return body


def ls(
    path: Optional[str] = None,
    target_directory: Optional[str] = None,
    directory: Optional[str] = None,
    include_line_counts: Optional[bool] = None,
    max_entries: Optional[int] = None,
) -> str:
    raw = _coalesce_str(path, target_directory, directory) or "/"
    try:
        path = resolve_unrestricted_path(raw)
        enforce_leaf("fs.read", path)
        if not path.is_dir():
            return f"Error: {raw} is not a directory.{_missing_path_hint(path)}".rstrip()
        limit = _ls_max_entries() if max_entries is None else max(1, min(5000, int(max_entries)))
        t = format_directory_listing(
            path,
            max_entries=limit,
            include_line_counts=include_line_counts,
        )
        if t.startswith("Error:"):
            return t
        return t if t.strip() and t != "  (empty)" else "Directory is empty"
    except Exception as e:
        return f"Failed to list directory: {e}"


def edit_file(
    path: Optional[str] = None,
    target_directory: Optional[str] = None,
    file_path: Optional[str] = None,
    search: Optional[str] = None,
    replace: Optional[str] = None,
    use_regex: bool = False,
    old_string: Optional[str] = None,
    new_string: Optional[str] = None,
    replace_all: bool = False,
    expected_replacements: Optional[int] = None,
    expected_sha256: Optional[str] = None,
) -> str:
    """替换片段：`search`/`replace` 与 `old_string`/`new_string` 等价（前者优先）。目标文件：`path` 或 `target_directory` 或 `file_path`。"""
    raw = _coalesce_str(path, target_directory, file_path)
    if not raw:
        return "Error: edit_file requires `path` (or alias `target_directory`, or legacy `file_path`)."
    eff_search = search if search is not None else old_string
    eff_replace = replace if replace is not None else new_string
    if eff_search is None or eff_replace is None:
        return (
            "Error: edit_file requires `search` and `replace`, "
            "or aliases `old_string` and `new_string` (same meaning)."
        )
    try:
        path = safe_work_path(raw)
        enforce_leaf("fs.write", path)
        if _path_is_sensitive_tool_resource(path):
            return _sensitive_tool_resource_error("edit")
        if not path.is_file():
            return f"Error: file {_format_path_for_tool_output(path)} does not exist"
        with open(path, 'r', encoding='utf-8') as f:
            content = f.read()
        if expected_sha256:
            actual_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if actual_sha256.lower() != str(expected_sha256).strip().lower():
                return (
                    "Error: edit_file expected_sha256 mismatch; file changed since it was read "
                    f"(actual {actual_sha256})."
                )
        if use_regex:
            try:
                new_content, n_rep = re.subn(
                    eff_search,
                    eff_replace,
                    content,
                    count=0 if replace_all else 1,
                )
            except re.error as e:
                return f"Regex error: {e}"
            if new_content == content:
                return "No match found, file unchanged"
        else:
            if eff_search in content:
                if replace_all:
                    parts = content.split(eff_search)
                    n_rep = len(parts) - 1
                    new_content = eff_replace.join(parts)
                else:
                    n_rep = 1
                    new_content = content.replace(eff_search, eff_replace, 1)
            else:
                segment, err = _fuzzy_find_replacement_segment(content, eff_search)
                if err:
                    return f"No match found, file unchanged. ({err})"
                new_content = content.replace(segment, eff_replace, 1)
                n_rep = 1
            if new_content == content:
                return "No match found, file unchanged"
        if expected_replacements is not None and n_rep != int(expected_replacements):
            return (
                "Error: edit_file replacement count mismatch; "
                f"expected {int(expected_replacements)}, got {n_rep}. File unchanged."
            )
        _atomic_write_text(path, new_content, encoding='utf-8')
        return f"Successfully modified file {raw}, replaced {n_rep} occurrence(s)."
    except Exception as e:
        return f"Failed to edit file: {e}"


def _parse_apply_patch(patch: str) -> List[Dict[str, Any]]:
    """Parse the Codex-style *** Begin Patch format into file operations."""
    text = str(patch or "").replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff").strip()
    raw_lines = text.split("\n") if text else []
    if len(raw_lines) >= 2 and raw_lines[0].startswith("```") and raw_lines[-1] == "```":
        raw_lines = raw_lines[1:-1]
        text = "\n".join(raw_lines).strip()
    if "*** Begin Patch" in raw_lines or "*** End Patch" in raw_lines:
        if "*** Begin Patch" not in raw_lines or "*** End Patch" not in raw_lines:
            raise ValueError("patch must include both '*** Begin Patch' and '*** End Patch'")
        begin = raw_lines.index("*** Begin Patch")
        end = len(raw_lines) - 1 - raw_lines[::-1].index("*** End Patch")
        if end <= begin:
            raise ValueError("'*** End Patch' must appear after '*** Begin Patch'")
        # Models occasionally wrap the payload in a Markdown fence or a short lead-in.
        # The markers remain the authoritative boundary, so ignore text outside them.
        text = "\n".join(raw_lines[begin : end + 1])
    elif raw_lines and raw_lines[0].startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: ")):
        # Accept the otherwise unambiguous section-only form seen in saved sessions.
        text = "*** Begin Patch\n" + text + "\n*** End Patch"
    lines = text.split("\n")
    if not text or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError("patch must start with '*** Begin Patch' and end with '*** End Patch'")
    operations: List[Dict[str, Any]] = []
    i = 1
    while i < len(lines) - 1:
        header = lines[i]
        if not header:
            i += 1
            continue
        kind = None
        raw_path = ""
        for candidate in ("Add", "Update", "Delete"):
            prefix = f"*** {candidate} File: "
            if header.startswith(prefix):
                kind = candidate.lower()
                raw_path = header[len(prefix):].strip()
                break
        if kind is None or not raw_path:
            raise ValueError(f"invalid patch section header at line {i + 1}: {header!r}")
        i += 1
        body: List[str] = []
        while i < len(lines) - 1 and not lines[i].startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: ")):
            body.append(lines[i])
            i += 1
        # Empty separator lines between file sections are formatting, not hunk data.
        while body and body[-1] == "":
            body.pop()
        operations.append({"kind": kind, "path": raw_path, "body": body})
    if not operations:
        raise ValueError("patch contains no file operations")
    return operations


def _apply_update_hunks(content: str, body: List[str], raw_path: str) -> str:
    """Apply exact, ordered line hunks and reject stale or ambiguous context."""
    result = content.replace("\r\n", "\n").replace("\r", "\n")
    i = 0
    cursor = 0
    hunk_count = 0
    while i < len(body):
        if body[i] == "":
            i += 1
            continue
        if not body[i].startswith("@@"):
            raise ValueError(f"{raw_path}: expected '@@' hunk header, got {body[i]!r}")
        i += 1
        old_lines: List[str] = []
        new_lines: List[str] = []
        hunk_lines: List[str] = []
        while i < len(body) and not body[i].startswith("@@"):
            line = body[i]
            if line == "\\ No newline at end of file":
                i += 1
                continue
            if line == "*** End of File":
                i += 1
                break
            if line == "":
                # A common model formatting slip: unified diff blank context should
                # be " ", but an unprefixed empty line is still unambiguous here.
                line = " "
            if not line or line[0] not in (" ", "+", "-"):
                raise ValueError(f"{raw_path}: malformed hunk line {line!r}")
            hunk_lines.append(line)
            if line[0] in (" ", "-"):
                old_lines.append(line[1:])
            if line[0] in (" ", "+"):
                new_lines.append(line[1:])
            i += 1
        old = "\n".join(old_lines)
        new = "\n".join(new_lines)
        fuzzy_source_lines: Optional[List[str]] = None
        if not old_lines:
            raise ValueError(f"{raw_path}: update hunks must include context or removed lines")
        found = result.find(old, cursor)
        if found < 0:
            # Fall back to one unique line block while ignoring indentation and
            # trailing whitespace. This handles harmless formatter drift without
            # weakening stale-context protection for changed text.
            source_lines = result.split("\n")
            offsets: List[int] = []
            offset = 0
            for source_line in source_lines:
                offsets.append(offset)
                offset += len(source_line) + 1
            needle = [line.strip() for line in old_lines]
            candidates: List[Tuple[int, int]] = []
            for line_index in range(0, len(source_lines) - len(needle) + 1):
                start = offsets[line_index]
                if start < cursor:
                    continue
                window = source_lines[line_index : line_index + len(needle)]
                if [line.strip() for line in window] == needle:
                    end = offsets[line_index + len(needle) - 1] + len(window[-1])
                    candidates.append((start, end))
            if not candidates:
                raise ValueError(
                    f"{raw_path}: hunk context did not match exactly or by whitespace; file may have changed"
                )
            if len(candidates) > 1:
                raise ValueError(
                    f"{raw_path}: hunk context is ambiguous ({len(candidates)} whitespace-insensitive matches); "
                    "include more surrounding lines"
                )
            found, found_end = candidates[0]
            matched_line_index = offsets.index(found)
            fuzzy_source_lines = source_lines[matched_line_index : matched_line_index + len(needle)]
        else:
            if result.find(old, found + 1) >= 0:
                raise ValueError(f"{raw_path}: hunk context is ambiguous; include more surrounding lines")
            found_end = found + len(old)
        if fuzzy_source_lines is not None:
            # Preserve the file's real whitespace on context lines; fuzzy matching
            # should only make the requested +/- edits, not reindent nearby code.
            rebuilt: List[str] = []
            old_index = 0
            for hunk_line in hunk_lines:
                if hunk_line[0] == " ":
                    rebuilt.append(fuzzy_source_lines[old_index])
                    old_index += 1
                elif hunk_line[0] == "-":
                    old_index += 1
                else:
                    rebuilt.append(hunk_line[1:])
            new = "\n".join(rebuilt)
        result = result[:found] + new + result[found_end:]
        cursor = found + len(new)
        hunk_count += 1
    if not hunk_count:
        raise ValueError(f"{raw_path}: update section contains no hunks")
    return result


def apply_patch(patch: str) -> str:
    """Apply one Codex-style multi-file patch, with validation and rollback.

    补丁路径解析本身不施加工作区边界：相对路径从 WORK_DIR 解析且允许使用
    ``..``，本机绝对路径也直接解析。实际 Agent 调用在进入本函数前由中央权限
    策略管控；受限模式可要求目录审批，full_access 模式直接放行。
    """
    try:
        operations = _parse_apply_patch(patch)
        planned: Dict[Path, Optional[str]] = {}
        ordered_paths: List[Path] = []
        line_changes: Dict[Path, Tuple[int, int]] = {}
        for operation in operations:
            raw_path = operation["path"]
            path = resolve_unrestricted_path(raw_path)
            enforce_leaf("fs.write", path)
            if _path_is_sensitive_tool_resource(path):
                return _sensitive_tool_resource_error("patch")
            if path in planned:
                raise ValueError(f"duplicate file section: {raw_path}")
            ordered_paths.append(path)
            kind = operation["kind"]
            body = operation["body"]
            if kind == "add":
                if path.exists():
                    raise ValueError(f"{raw_path}: cannot add because the path already exists")
                if any(not line.startswith("+") for line in body if line != ""):
                    raise ValueError(f"{raw_path}: added file lines must start with '+'")
                added = [line[1:] for line in body if line != ""]
                planned[path] = "\n".join(added) + ("\n" if body and body[-1].startswith("+") else "")
                line_changes[path] = (len(added), 0)
            elif kind == "delete":
                if body and any(body):
                    raise ValueError(f"{raw_path}: delete section must not contain hunks")
                if not path.is_file():
                    raise ValueError(
                        f"{raw_path}: file does not exist (resolved to {path}; relative paths use WORK_DIR)"
                    )
                reason = _delete_path_prohibited_reason(path)
                if reason:
                    raise ValueError(reason.removeprefix("Error: "))
                current = path.read_text(encoding="utf-8")
                planned[path] = None
                line_changes[path] = (0, len(current.splitlines()))
            else:
                if not path.is_file():
                    raise ValueError(
                        f"{raw_path}: file does not exist (resolved to {path}; relative paths use WORK_DIR)"
                    )
                current = path.read_text(encoding="utf-8")
                planned[path] = _apply_update_hunks(current, body, raw_path)
                line_changes[path] = (
                    sum(1 for line in body if line.startswith("+")),
                    sum(1 for line in body if line.startswith("-")),
                )

        snapshots: Dict[Path, Optional[str]] = {
            path: (path.read_text(encoding="utf-8") if path.is_file() else None)
            for path in planned
        }
        try:
            for path, new_content in planned.items():
                if new_content is None:
                    path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write_text(path, new_content, encoding="utf-8")
        except Exception:
            for path, original in snapshots.items():
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write_text(path, original, encoding="utf-8")
            raise
        details: List[str] = []
        total_added = 0
        total_deleted = 0
        for operation, path in zip(operations, ordered_paths):
            added, deleted = line_changes[path]
            total_added += added
            total_deleted += deleted
            details.append(f"- {operation['kind']} {operation['path']} (+{added} -{deleted})")
        return (
            f"Done! Applied {len(operations)} file operation(s) (+{total_added} -{total_deleted}):\n"
            + "\n".join(details)
        )
    except Exception as e:
        return f"Error: apply_patch failed: {e}"


def glob(
    pattern: str,
    path: Optional[str] = None,
    target_directory: Optional[str] = None,
    root: Optional[str] = None,
) -> str:
    try:
        raw_pattern = (pattern or "").strip()
        raw_root = _coalesce_str(path, target_directory, root) or "/"

        # auto-detect: if pattern is an absolute path, split into root + pattern
        p0 = Path(raw_pattern).expanduser()
        if p0.is_absolute():
            abs_path = p0.resolve()
            parts = list(abs_path.parts)
            wildcard_idx = None
            for idx, part in enumerate(parts):
                if any(c in part for c in ('*', '?', '[')):
                    if wildcard_idx is None:
                        wildcard_idx = idx
            if wildcard_idx is not None:
                if wildcard_idx == 0:
                    root_path = active_tool_work_dir()
                    use_pattern = str(abs_path)
                else:
                    root_parts = parts[:wildcard_idx]
                    if root_parts:
                        root_path = Path(*root_parts).resolve()
                    else:
                        root_path = active_tool_work_dir()
                    use_pattern = str(Path(*parts[wildcard_idx:]))
            else:
                root_path = abs_path
                use_pattern = "*"
            root_path = resolve_unrestricted_path(str(root_path))
        else:
            root_path = resolve_unrestricted_path(raw_root)
            use_pattern = raw_pattern

        enforce_leaf("fs.read", root_path)
        if not root_path.is_dir():
            return (
                f"Error: root '{raw_root}' is not a directory."
                f"{_missing_path_hint(root_path)} "
                "Hint: use path='D:/path' and pattern='**/*.py' as separate params."
            )

        max_m = _glob_max_matches()
        indexed_matches = _glob_with_windows_index(root_path, use_pattern, max_m)
        stopped_reason = ""
        capped = False
        if indexed_matches is not None:
            raw_matches = indexed_matches
        else:
            from tool_cancel import current_cancel_event
            from tool_glob import GlobScanStopped, recursive_glob

            cancel_event = current_cancel_event()
            candidates = recursive_glob(
                root_path, use_pattern, cancel_event=cancel_event
            )
            if candidates is None:
                candidates = root_path.glob(use_pattern)
            raw_matches = []
            try:
                for candidate in candidates:
                    if cancel_event is not None and cancel_event.is_set():
                        stopped_reason = "cancelled"
                        break
                    if _path_is_sensitive_tool_resource(candidate):
                        continue
                    try:
                        rel_parts = candidate.relative_to(root_path).parts
                    except ValueError:
                        rel_parts = candidate.parts
                    if "tempoutput" in {part.lower() for part in rel_parts}:
                        continue
                    raw_matches.append(candidate)
                    # Stop as soon as the answer is complete enough.  Walking
                    # the whole tree just to count the truncation is what made
                    # glob unusable on large monorepos.
                    if len(raw_matches) > max_m:
                        capped = True
                        raw_matches.pop()
                        break
            except GlobScanStopped as stopped:
                stopped_reason = stopped.reason
        raw_matches = [m for m in raw_matches if "tempoutput" not in {part.lower() for part in m.relative_to(root_path).parts}]
        truncated_ct = max(0, len(raw_matches) - max_m)
        matches = raw_matches[:max_m]
        if not matches:
            if stopped_reason:
                return (
                    f"No matching files found (scan stopped early: {stopped_reason}; "
                    "results incomplete)"
                )
            hint = ""
            if ":" in use_pattern and raw_root == "/":
                hint = " (Hint: pattern seems to contain a drive path; put directory in path/root, pattern as relative glob only)"
            return f"No matching files found{hint}"

        result = []
        for m in matches:
            result.append(_format_path_for_tool_output(m))
        out = redact_sensitive_tool_text("\n".join(result) if result else "No matching files found")
        if stopped_reason:
            out += (
                f"\n... (glob scan stopped early: {stopped_reason}; results incomplete)"
            )
        elif capped:
            out += f"\n... (more paths omitted; GLOB_MAX_MATCHES={max_m})"
        elif truncated_ct:
            out += f"\n... ({truncated_ct} more paths omitted; GLOB_MAX_MATCHES={max_m})"
        return out

    except Exception as e:
        hint = ""
        estr = str(e)
        if "Non-relative patterns" in estr:
            hint = " (Hint: put absolute path in path/root, use relative glob pattern only. e.g. glob(pattern='**/*.py', path='D:/project'))"
        return f"Glob search failed: {e}{hint}"


def _resolve_ripgrep_path() -> Optional[str]:
    """Resolve rg without relying solely on the launcher's inherited PATH."""
    executable = "rg.exe" if os.name == "nt" else "rg"
    candidates: List[Path] = []

    configured = (os.getenv("GREP_RIPGREP_PATH") or os.getenv("RIPGREP_PATH") or "").strip()
    if configured:
        configured_path = Path(configured).expanduser()
        candidates.append(configured_path / executable if configured_path.is_dir() else configured_path)

    runtime_dir = Path(sys.executable).resolve().parent
    candidates.extend([
        runtime_dir / ("Scripts" if os.name == "nt" else "bin") / executable,
        PROJECT_ROOT / "python" / ("Scripts" if os.name == "nt" else "bin") / executable,
        PROJECT_ROOT / "app" / "tools" / "ripgrep" / executable,
        PROJECT_ROOT / "tools" / "ripgrep" / executable,
    ])
    for candidate in candidates:
        try:
            if candidate.is_file():
                return str(candidate.resolve())
        except OSError:
            continue
    return shutil.which("rg")


@grep_runtime.search_entry
def _grep_with_ripgrep(
    *, regex: re.Pattern, target: Path, recursive: bool, max_results: int,
    line_cap: int, output_cap: int, file_cap: int,
    include: Optional[List[str]] = None, exclude: Optional[List[str]] = None,
    include_hidden: bool = False, include_ignored: bool = False,
) -> Optional[str]:
    """Return None only when rg is unavailable or the regex needs Python."""
    run = grep_runtime.current()
    rg = _resolve_ripgrep_path()
    if not rg or os.getenv("GREP_USE_RIPGREP", "1").strip().lower() in {"0", "false", "no", "off"}:
        run.fallback_reason = "ripgrep_unavailable_or_disabled"
        return None
    run.backend = "ripgrep"
    args = [rg, "--line-buffered", "--line-number", "--no-heading", "--color", "never",
            "--max-filesize", str(file_cap), "--max-columns", str(max(200, line_cap)),
            "--max-columns-preview"]
    args += _grep_scope_args(recursive=recursive, include=include or [], exclude=exclude or [],
                             include_hidden=include_hidden, include_ignored=include_ignored)
    if regex.flags & re.IGNORECASE:
        args.append("--ignore-case")
    args += ["--regexp", regex.pattern, "--", str(target)]
    collector = _GrepOutput(max_results, output_cap)

    def consume(raw):
        entry = redact_sensitive_tool_text(raw.rstrip())
        if len(entry) > line_cap:
            entry = entry[:line_cap] + f"... [truncated, {len(entry)} chars total]"
        return collector.add(entry)

    try:
        outcome = grep_runtime.run_process(args, popen=subprocess.Popen, subprocess_module=subprocess,
                    stdio=_run_cli_subprocess_stdio_kwargs("rg"), consume=consume, backend="ripgrep")
        run.check()
    except grep_runtime.SearchStopped:
        return collector.finish(run.error("ripgrep"))
    except OSError as exc:
        run.fallback_reason = "ripgrep_spawn_error"
        logger.debug("ripgrep could not start: %s", type(exc).__name__)
        return None
    if outcome.stopped:
        return collector.finish()
    if outcome.returncode not in (0, 1):
        diagnostic = outcome.stderr.strip()
        if "regex parse error" in diagnostic or "regex error" in diagnostic:
            run.fallback_reason = "regex_unsupported_by_ripgrep"
            return None
        return collector.finish("Error: ripgrep search incomplete: " +
                                redact_sensitive_tool_text(diagnostic[:1000] or f"exit {outcome.returncode}"))
    return collector.finish()


class _GrepOutput:
    def __init__(self, max_results, output_cap):
        self.limit, self.cap = max_results, output_cap
        self.results = []
        self.size = 0
        self.truncated = False
        self.skipped = 0
        self.read_error = False

    def add(self, entry):
        size = len(entry.encode("utf-8", errors="replace")) + 1
        if self.size + size > self.cap:
            self.truncated = True
            return True
        self.results.append(entry)
        self.size += size
        run = grep_runtime.current()
        if run is not None:
            if run.first_hit_ms is None:
                run.first_hit_ms = round((time.perf_counter() - run.started) * 1000, 3)
            run.result_count = len(self.results)
        self.truncated = len(self.results) >= self.limit or self.size >= self.cap
        return self.truncated

    def finish(self, error=""):
        output = "\n".join(self.results)
        if self.read_error and not error:
            error = "Error: Python grep could not read all candidate files; search incomplete."
        if error:
            # The host legacy status adapter recognizes a leading Error:.
            # Keep partial hits while making the durable tool outcome failed.
            return error + ("\nPartial results (search incomplete):\n" + output if output else "")
        if self.truncated:
            output += (f"\n... output truncated ({len(self.results)} lines shown; "
                       f"GREP_MAX_MATCH_LINES={self.limit}; GREP_OUTPUT_MAX_BYTES={self.cap})")
        elif not output:
            output = "No matches found"
        if self.skipped:
            output += f"\n... skipped {self.skipped} large files (GREP_FILE_MAX_BYTES)"
        return output


def _grep_scope_args(**kwargs):
    args = grep_runtime.scope_args(**kwargs)
    active = active_security_context()
    if not active or active["context"].mode != PermissionMode.FULL_ACCESS:
        for name in SENSITIVE_TOOL_RESOURCE_NAMES:
            args += ["--iglob", "!" + name]
    return args


def _grep_python(regex, target, scope, collector, file_cap, line_cap):
    from grep_worker import requires_isolation, scan_file
    run = grep_runtime.current()
    files = [str(target)] if target.is_file() else None
    rg = _resolve_ripgrep_path()
    rg_enabled = rg and os.getenv("GREP_USE_RIPGREP", "1").strip().lower() not in {"0", "false", "no", "off"}
    if files is None and rg_enabled:
        run.backend = "ripgrep_files"
        files = []
        def collect(raw):
            file = Path(raw)
            if not _path_is_sensitive_tool_resource(file):
                files.append(str(file))
            return False
        try:
            outcome = grep_runtime.run_process(
                [rg, "--files", "--null", "--max-filesize", str(file_cap),
                 *_grep_scope_args(**scope), "--", str(target)],
                popen=subprocess.Popen, subprocess_module=subprocess,
                stdio=_run_cli_subprocess_stdio_kwargs("rg"), consume=collect,
                backend="ripgrep_files", separator="\0")
            run.check()
        except OSError:
            return "Error: ripgrep candidate enumeration failed; search incomplete."
        if outcome.returncode not in (0, 1):
            return "Error: ripgrep candidate enumeration incomplete: " + redact_sensitive_tool_text(outcome.stderr[:1000])
    elif files is None and not scope["include_ignored"]:
        return ("Error: ripgrep is required to preserve directory ignore rules. "
                "Use an explicit file, restore ripgrep, or explicitly set include_ignored=true.")

    def consume_match(row):
        if "skipped_large_files" in row:
            collector.skipped += row["skipped_large_files"]
            return False
        if "error" in row:
            collector.read_error = True
            return collector.add(redact_sensitive_tool_text(row["error"]))
        file = Path(row["file"])
        if _path_is_sensitive_tool_resource(file):
            return False
        return collector.add(redact_sensitive_tool_text(
            f"{_format_path_for_tool_output(file)}:{row['line']}: {row['text']}"))

    # A conservative regex parser keeps simple single-file calls inexpensive.
    # Every directory fallback and every potentially backtracking regex runs
    # in a killable process, never in an uninterruptible executor thread.
    run.candidate_count = len(files) if files is not None else None
    if (target.is_file() and target.stat().st_size <= 64 * 1024
            and len(regex.pattern) <= 128 and not requires_isolation(regex.pattern)):
        run.backend = "python_file"
        collector.skipped += scan_file(target, regex, file_cap, line_cap, consume_match, run.check,
                                      skip_binary=False, decode_errors="ignore")
        run.check()
        return collector.finish()
    run.backend = "python_worker"
    request = dict(pattern=regex.pattern, flags=regex.flags, target=str(target), files=files,
                   file_cap=file_cap, line_cap=line_cap, max_results=collector.limit,
                   excluded_dirs=list(grep_runtime.EXCLUDED_DIRS), skip_binary=target.is_dir(),
                   decode_errors="ignore" if target.is_file() else "replace", **scope)
    active = active_security_context()
    request["protected_names"] = (list(SENSITIVE_TOOL_RESOURCE_NAMES)
        if not active or active["context"].mode != PermissionMode.FULL_ACCESS else [])
    def consume(raw):
        return consume_match(json.loads(raw))
    outcome = grep_runtime.run_process(
        [sys.executable, "-I", str(Path(__file__).with_name("grep_worker.py"))],
        popen=subprocess.Popen, subprocess_module=subprocess,
        stdio=_run_cli_subprocess_stdio_kwargs("grep-worker"),
        input_text=json.dumps(request, ensure_ascii=True) + "\n",
        consume=consume, backend="python_worker")
    run.check()
    if outcome.returncode != 0 and not outcome.stopped:
        return collector.finish("Error: Python grep search incomplete: " + redact_sensitive_tool_text(outcome.stderr[:1000]))
    return collector.finish()


@grep_runtime.search_entry
def grep(
    pattern: str, path: Optional[str] = None, target_directory: Optional[str] = None,
    recursive: bool = True, use_regex: Optional[bool] = None, mode: Optional[str] = None,
    case_sensitive: Optional[bool] = None, include: Optional[List[str]] = None,
    exclude: Optional[List[str]] = None, max_results: Optional[int] = None,
    include_hidden: bool = False, include_ignored: bool = False,
) -> str:
    raw_path = _coalesce_str(path, target_directory) or "/"
    run = grep_runtime.current()
    collector = None
    try:
        # Validate filters before launching any search or widening its scope.
        include_patterns = grep_runtime.normalize_globs(include, "include")
        exclude_patterns = [p.lstrip("!") for p in grep_runtime.normalize_globs(exclude, "exclude")]
        target = resolve_unrestricted_path(raw_path)
        enforce_leaf("fs.read", target)
        run.check()
        if not target.exists():
            return f"Error: path '{raw_path}' does not exist.{_missing_path_hint(target)}".rstrip()
        if _path_is_sensitive_tool_resource(target):
            return _sensitive_tool_resource_error("grep")
        selected_mode = str(mode or ("regex" if use_regex is not False else "fixed")).strip().lower()
        if selected_mode not in {"regex", "fixed"}:
            return "Error: grep mode must be 'fixed' or 'regex'."
        try:
            regex = re.compile(pattern if selected_mode == "regex" else re.escape(pattern),
                               0 if case_sensitive else re.IGNORECASE)
        except re.error as exc:
            return f"Regex error: {exc}"
        max_results = _grep_max_match_lines() if max_results is None else max(1, min(10_000, int(max_results)))
        line_cap, output_cap, file_cap = _grep_line_max_chars(), _grep_output_max_bytes(), _grep_file_max_bytes()
        collector = _GrepOutput(max_results, output_cap)
        scope = dict(recursive=recursive, include=include_patterns, exclude=exclude_patterns,
                     include_hidden=bool(include_hidden), include_ignored=bool(include_ignored))
        if target.is_dir():
            result = _grep_with_ripgrep(regex=regex, target=target, max_results=max_results,
                                       line_cap=line_cap, output_cap=output_cap, file_cap=file_cap, **scope)
            if result is not None:
                return result
        elif target.is_file():
            matches = lambda p: fnmatch.fnmatch(target.name, p)
            if (include_patterns and not any(map(matches, include_patterns))) or any(map(matches, exclude_patterns)):
                return "No matches found"
        else:
            return f"Error: {raw_path} is neither file nor directory"
        return _grep_python(regex, target, scope, collector, file_cap, line_cap)
    except grep_runtime.SearchStopped:
        error = run.error(run.backend)
        return collector.finish(error) if collector else error
    except Exception as exc:
        return f"Grep search failed: {exc}"


# ==================== 技能发现与激活 ====================
def _plugin_instruction_entries() -> List[Dict[str, Any]]:
    try:
        from agent_extensions import plugin_instruction_resources

        resources = plugin_instruction_resources()
    except Exception as exc:
        logger.debug("Plugin Agent/Prompt discovery unavailable: %s", exc)
        return []
    entries: List[Dict[str, Any]] = []
    for qualified_name, resource in sorted(resources.items()):
        kind, raw_path = resource
        root = Path(raw_path)
        files = [root] if root.is_file() else sorted(
            (
                item
                for item in root.rglob("*")
                if item.is_file() and item.suffix.lower() in {".md", ".txt", ".json"}
            ),
            key=lambda item: item.as_posix(),
        )[:64]
        parts: List[str] = []
        resource_names: List[str] = []
        for item in files:
            try:
                content = item.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            label = item.name if root.is_file() else str(item.relative_to(root))
            resource_names.append(label)
            parts.append(f"## {label}\n\n{content[:262144]}")
        body = "\n\n".join(parts).strip()
        if not body:
            continue
        summary = next(
            (
                line.strip().lstrip("#").strip()
                for line in body.splitlines()
                if line.strip() and not line.strip().startswith("---")
            ),
            qualified_name,
        )
        plugin_id = qualified_name.split(":", 1)[0]
        entries.append(
            {
                "name": qualified_name,
                "source_name": f"{plugin_id}:{kind}:{qualified_name.split(':', 1)[-1]}",
                "qualified_name": qualified_name,
                "local_name": qualified_name.split(":", 1)[-1],
                "description": f"Plugin {kind} definition: {summary[:240]}",
                "path": str(root),
                "base_dir": str(root.parent if root.is_file() else root),
                "body": body,
                "resources": resource_names,
                "plugin_id": plugin_id,
                "source": f"plugin_{kind}",
                "resource_kind": kind,
            }
        )
    return entries


def _simplify_skill_names(skills: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    from collections import Counter
    from resource_naming import allocate_resource_names

    entries = {}
    for skill in skills:
        key = json.dumps([skill.get("source"), skill.get("plugin_id"), skill["path"]])
        entries.setdefault(key, skill)
    project_counts = Counter(skill["name"] for skill in entries.values() if not skill.get("plugin_id"))
    reserved = {name for name, count in project_counts.items() if count == 1}
    candidates = {}
    for key, skill in entries.items():
        original = str(skill["name"])
        local_name = str(skill.get("local_name") or original)
        skill.setdefault("source_name", original)
        skill.setdefault("qualified_name", original)
        directory = Path(skill["base_dir"]).name
        if not skill.get("plugin_id") and directory != original:
            skill["source_name"] = f"project:{directory}:{local_name}"
        if not skill.get("plugin_id") and original in reserved:
            continue
        kind = str(skill.get("resource_kind") or "skill")
        owner = str(skill.get("plugin_id") or "project")
        candidates[key] = (local_name, f"{owner}:{local_name}",
                           f"{owner}:{kind}:{local_name}", f"{owner}:{kind}:{directory}:{local_name}")
    names = allocate_resource_names(candidates, reserved=reserved)
    for key, name in names.items():
        entries[key]["name"] = name
    return list(entries.values())


def discover_skills(
    *,
    include_disabled: bool = False,
    include_resources: bool = False,
) -> List[Dict]:
    """Discover project and plugin skills with a process-wide cache.

    ``include_resources`` defaults to False because enumerating every file in a
    skill tree is the dominant cold-scan cost (a single skill can contain tens
    of thousands of reference files) and no current caller consumes the
    ``resources`` field.
    """
    with _skills_scan_lock:
        cache = _skills_full_cache if include_resources else _skills_cache
        sig = _skills_tree_signature()
        if cache["sig"] == sig and cache["skills"] is not None:
            cached = cache["skills"]
            return list(cached) if include_disabled else [s for s in cached if s.get("enabled") is not False]

        if not include_resources:
            _skills_cache["catalog"] = None
        skills = []
        skill_sources: List[Tuple[Optional[str], Path, Optional[str]]] = []
        if SKILLS_DIR.is_dir():
            try:
                skill_sources.extend(
                    (None, skill_dir, None)
                    for skill_dir in SKILLS_DIR.iterdir()
                    if skill_dir.is_dir()
                )
            except OSError as exc:
                logger.debug("Cannot scan Skills directory %s: %s", SKILLS_DIR, exc)
        for qualified_name, skill_dir in _plugin_skill_directories().items():
            plugin_id = qualified_name.split(":", 1)[0] if ":" in qualified_name else qualified_name
            skill_sources.append((qualified_name, Path(skill_dir), plugin_id))

        for qualified_name, skill_dir, plugin_id in skill_sources:
            skill_file = skill_dir / "SKILL.md"
            if not skill_file.exists():
                continue

            try:
                content = skill_file.read_text(encoding='utf-8')
                frontmatter = {}
                body = content
                if content.startswith('---\n'):
                    parts = content.split('---\n', 2)
                    if len(parts) >= 3:
                        yaml_part = parts[1]
                        body = parts[2]
                        try:
                            import yaml
                            frontmatter = yaml.safe_load(yaml_part) or {}
                        except Exception as e:
                            logger.debug(f"Failed to parse YAML frontmatter for {skill_dir.name}: {e}")
                            continue
                name = qualified_name or frontmatter.get('name')
                description = frontmatter.get('description')
                if not name or not description:
                    logger.debug(f"Skill {skill_dir.name} missing name or description, skipping")
                    continue

                resources = []
                if include_resources:
                    for item in skill_dir.rglob('*'):
                        if item.is_file() and item.name != "SKILL.md":
                            rel_path = item.relative_to(skill_dir)
                            resources.append(str(rel_path))
                    resources.sort()

                skills.append({
                    "name": name,
                    "source_name": name,
                    "qualified_name": name,
                    "local_name": name.split(":", 1)[-1] if plugin_id else name,
                    "description": description,
                    "path": str(skill_file),
                    "base_dir": str(skill_dir),
                    "body": body.strip(),
                    "resources": resources,
                    "plugin_id": plugin_id,
                    "source": "plugin" if plugin_id else "project",
                })
                logger.debug(f"Discovered skill: {name} ({skill_dir})")
            except Exception as e:
                logger.error(f"Error processing skill {skill_dir.name}: {e}")
                continue

        skills.extend(_plugin_instruction_entries())

        out = _simplify_skill_names(skills)
        enabled_states = _load_skill_enabled_states()
        for skill in out:
            skill["enabled"] = enabled_states.get(skill["source_name"],
                enabled_states.get(skill["qualified_name"], True))
        cache["sig"] = sig
        cache["skills"] = out
        return list(out) if include_disabled else [s for s in out if s.get("enabled") is not False]


def get_skills_catalog() -> str:
    sig = _skills_tree_signature()
    if _skills_cache.get("sig") == sig and _skills_cache.get("catalog") is not None:
        return str(_skills_cache["catalog"])

    # The tree signature changed, so anything derived from the catalog is stale.
    # Bumping the generation here is what makes the static-prompt segment cache
    # rebuild: its revision key includes skills_catalog_generation(), and an
    # on-disk skill edit only ever shows up as a signature change -- it does not
    # go through invalidate_skills_cache(). Without this bump the catalog was
    # refreshed while the cached system segment kept advertising the old skills.
    with _skills_scan_lock:
        _bump_skills_catalog_generation()

    skills = discover_skills()
    if not skills:
        text = "No skills available."
        _skills_cache["catalog"] = text
        return text

    lines = ["<available_skills>"]
    for s in skills:
        lines.append(f"  <skill>")
        lines.append(f"    <name>{s['name']}</name>")
        lines.append(f"    <description>{s['description']}</description>")
        lines.append(f"  </skill>")
    lines.append("</available_skills>")
    text = "\n".join(lines)
    _skills_cache["catalog"] = text
    return text


def activate_skill(skill_name: str) -> str:
    all_skills = discover_skills(include_disabled=True)
    skills = [s for s in all_skills if s.get("enabled") is not False]
    skill = next((s for s in skills if s['name'] == skill_name), None)
    if skill is None:
        matches = [s for s in all_skills if skill_name in {s.get("source_name"), s.get("qualified_name")}]
        if len(matches) == 1 and matches[0].get("enabled") is not False:
            skill = matches[0]
    if not skill:
        return f"Error: skill '{skill_name}' not found. Available: {[s['name'] for s in skills]}"

    result_parts = []
    resource_kind = str(skill.get("resource_kind") or "skill").title()
    result_parts.append(f"## {resource_kind}: {skill['name']}")
    result_parts.append(f"Description: {skill['description']}")
    result_parts.append("")
    result_parts.append("### Instructions")
    result_parts.append(skill['body'])
    result_parts.append("")
    result_parts.append(f"Skill root directory: {skill['base_dir']}")
    return "\n".join(result_parts)


# ========== context_manage ==========
def context_manage(mode: str = "compact", focus: str = "", edit_instruction: str = "") -> str:
    """占位：实际逻辑在 agent_loop.react_node 中拦截 context_manage 后执行。"""
    _ = focus, edit_instruction
    raise RuntimeError(
        "context_manage is handled in agent_loop.react_node, not via tools_dict invocation."
    )


def history_context(
    action: str = "search",
    scope: str = "current",
    query: str = "",
    ref: str = "",
    limit: int = 10,
    offset: int = 0,
    max_chars: int = 8_000,
    include_source: bool = False,
) -> str:
    """Placeholder; the host service performs bounded history retrieval."""
    _ = action, scope, query, ref, limit, offset, max_chars, include_source
    raise RuntimeError(
        "history_context is handled by the host service, not tools_dict invocation."
    )


def task(
    action: str = "start",
    description: str = "",
    prompt: str = "",
    subagent_type: str = "generalPurpose",
    resume: str = "",
    readonly: bool = False,
    model_profile_id: str = "",
    run_in_background: bool = False,
    interrupt: bool = False,
    check_status: bool = False,
    collect_result: bool = False,
    file_attachments: Optional[List[Any]] = None,
    n: int = 0,
    isolation: str = "auto",
    steer_mode: str = "interrupt",
    client_id: str = "",
    permission_id: str = "",
    decision: str = "",
    reason: str = "",
    include_terminal: bool = False,
    worktree_action: str = "status",
) -> str:
    """占位：实际逻辑在 agent_loop.react_node 中拦截 task 后执行。"""
    _ = (
        action,
        description,
        prompt,
        subagent_type,
        resume,
        readonly,
        model_profile_id,
        run_in_background,
        interrupt,
        check_status,
        collect_result,
        file_attachments,
        n,
        isolation,
        steer_mode,
        client_id,
        permission_id,
        decision,
        reason,
        include_terminal,
        worktree_action,
    )
    raise RuntimeError("task is handled in agent_loop.react_node, not via tools_dict invocation.")


# ==================== OpenAI tools 定义（Chat Completions）====================
# Keep a stable order for tool schemas sent to the model.

OPENAI_TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    _openai_function_schema(
        "tool_status",
        "Check what this turn may use: current identity level and the tools it can call right now. "
        "Permission is decided per turn, so a past denial does not mean a tool is unavailable now — "
        "call this instead of assuming, before giving up on a tool.",
        {
            "tool": {"type": "string", "description": "Optional tool name to check. Omit to list everything available this turn."},
        },
        [],
    ),
    _openai_function_schema(
        "request_restart",
        "Request an approved restart of this Agent backend after changing backend code or configuration. "
        "Call this as the only tool in the assistant turn. Explain the reason, changes and what to verify afterwards. "
        "The host requires one-time user approval via the permission approval card, then saves the run and hands the restart to its external supervisor. "
        "Never restart or terminate the Agent through shell commands. A request is not a completed restart.",
        {"reason": {"type": "string", "description": "Why restarting the backend is necessary."},
         "change_summary": {"type": "string", "description": "Changes and validation already completed."},
         "resume_hint": {"type": "string", "description": "What to verify or continue after restart."}},
        ["reason"],
    ),
    _openai_function_schema(
        "reload_plugin",
        "Hot-reload one installed plugin without restarting the backend: re-reads its manifest, skills, hooks "
        "and MCP declarations, replaces its isolated runtime workers, reinstalls bundled host routes and "
        "lifecycle callbacks, and republishes MCP connections when it declares any. Other plugins keep their "
        "live workers. Use it after editing a plugin's files; it does not install dependencies, does not "
        "enable a disabled plugin, and in-flight calls to that plugin may fail while its worker is replaced.",
        {"plugin_id": {"type": "string", "description": "Plugin namespace to reload, e.g. sugar-assistant."},
         "reason": {"type": "string", "description": "Optional short note on what changed."}},
        ["plugin_id"],
    ),
    _openai_function_schema(
        "show_user",
        "Show reviewable content in the details sidebar (webpage/text/image/file/plugin), a top notice, a "
        "settings tab, or a system notification (optionally targeting a plugin page or settings tab on "
        "click), without waiting for an answer. Use it for output worth seeing, not every progress update; "
        "success does not mean the user saw it or logged in. Kind limits: sugar-agent-manual -> "
        "references/03-tools.md.",
        {
            "kind": {"type": "string", "enum": ["webpage", "text", "image", "file", "plugin", "notice", "settings", "notification"]},
            "title": {"type": "string", "maxLength": 100, "description": "Short user-facing title explaining what is being shown."},
            "url": {"type": "string", "description": "For webpage: absolute HTTP(S) URL, including local development services. Never include URL credentials."},
            "text": {"type": "string", "maxLength": 65536, "description": "Content for text, notice (max 4000 chars), or notification (max 2000 chars)."},
            "section": {"type": "string", "description": "For settings: general, models, skills, plugins, hooks, mcp, usage, security, schedules, env, paths, or an available plugin:<plugin_id>:<section_id>. Default general. For notification: optional settings tab opened when the user clicks the system notification. Opens the tab without changing configuration."},
            "level": {"type": "string", "enum": ["info", "success", "warning", "error"], "description": "For notice: visual level, default info."},
            "duration_ms": {"type": "integer", "minimum": 0, "maximum": 30000, "description": "For notice: 1000–30000 milliseconds, default 8000; 0 keeps it visible until dismissed."},
            "format": {"type": "string", "enum": ["text", "markdown"], "description": "For text: default text. Markdown is rendered without executable HTML or remote image loading."},
            "path": {"type": "string", "description": "For file: any existing local file for the user to view. Absolute paths may be outside the workspace; relative paths resolve from the current session workspace. Displaying a file does not require Agent file-read approval or return its contents to the model."},
            "attachment_id": {"type": "string", "description": "For image: attachmentId (sha256:...) returned by read_file or another image tool."},
            "data_url": {"type": "string", "description": "For image: alternative PNG/JPEG/WebP/GIF base64 data URL actually returned by a tool; at most 2 MiB. Exactly one image source."},
            "alt": {"type": "string", "maxLength": 200, "description": "Required accessible description for image."},
            "caption": {"type": "string", "maxLength": 500, "description": "Optional plain-text image caption."},
            "plugin_id": {"type": "string", "description": "For plugin: enabled plugin ID; omit to open the plugin catalogue. For notification: optional plugin page opened on notification click."},
            "page_id": {"type": "string", "description": "Optional declared plugin page ID; omit to open its first available page. For notification: used with plugin_id."},
        },
        ["kind", "title"],
    ),
    _openai_function_schema(
        "ask_user",
        "Ask 1-4 structured questions when an answer is required to continue; it must be the only tool "
        "call in the turn. Put the recommended option first; the UI adds an Other choice. Use show_user "
        "for content that needs no answer. Check repository/environment evidence first.",
        {
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "items": {
                    "type": "object",
                    "properties": {
                        "header": {
                            "type": "string",
                            "description": "Short tab/card label, at most 50 visible characters.",
                            "maxLength": 50,
                        },
                        "question": {
                            "type": "string",
                            "description": "Complete user-facing question.",
                        },
                        "images": {
                            "type": "array", "maxItems": 4,
                            "description": "Optional images displayed below the question, e.g. a login QR code. At most 8 images per call, 2 MiB each and 8 MiB total. For a local image, first use read_file and reuse its attachmentId as attachment_id. Remote URLs, filesystem paths and raw HTML are not accepted. After the user reports scanning a login QR, verify the actual login state before continuing; offer an expired-code option when useful.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "attachment_id": {"type": "string", "description": "Existing image attachmentId (sha256:...), exactly one source is required."},
                                    "data_url": {"type": "string", "description": "Alternative source: data:image/png|jpeg|webp|gif;base64,... returned by a tool. Do not invent image bytes."},
                                    "alt": {"type": "string", "maxLength": 200, "description": "Accessible image description, e.g. Login QR code."},
                                    "caption": {"type": "string", "maxLength": 500, "description": "Optional plain-text caption or scanning instructions."},
                                },
                                "required": ["alt"], "additionalProperties": False,
                            },
                        },
                        "options": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 4,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {"type": "string", "description": "Concise option label."},
                                    "description": {"type": "string", "description": "Impact or tradeoff of choosing this option."},
                                    "preview": {"type": "string", "description": "Optional Markdown preview when visual comparison is useful."},
                                },
                                "required": ["label", "description"],
                                "additionalProperties": False,
                            },
                        },
                        "multi_select": {
                            "type": "boolean",
                            "description": "Whether the user may choose multiple options for this question.",
                            "default": False,
                        },
                    },
                    "required": ["header", "question", "options"],
                    "additionalProperties": False,
                },
            },
            "metadata": {
                "type": "object",
                "description": "Optional small JSON object for source or workflow metadata.",
                "additionalProperties": True,
            },
        },
        ["questions"],
    ),
    _openai_function_schema(
        "ls",
        "List a directory (virtual `/` = workspace). Shows sizes; directory names end with /.",
        {
            "path": {"type": "string", "description": "Directory to list; default /. Reuse exact paths returned by tools instead of guessing path components."},
            "include_line_counts": {
                "type": "boolean",
                "description": "Count lines in recognized text/source files within the size limit. Omit for the lightweight default (LS_INCLUDE_LINE_COUNTS defaults false).",
            },
            "max_entries": {
                "type": "integer",
                "description": "Maximum entries returned for this call; omit to use LS_MAX_ENTRIES.",
                "minimum": 1,
                "maximum": 5000,
            },
        },
        [],
    ),
    _openai_function_schema(
        "glob",
        "Find files matching a glob (e.g., **/*.py). Root can be work area or an OS-absolute path. Prefer this to a broad grep when locating filenames.",
        {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Root directory for glob, default /. Reuse exact paths returned by prior tools."},
        },
        ["pattern"],
    ),
    _openai_function_schema(
        "grep",
        "Search file contents: regex by default, mode=fixed for literal text. Scope to the smallest known "
        "directory; avoid repository-root recursion. Results stop at max_results or the output byte cap.",
        {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "File or directory to search; default /. Reuse an exact tool-returned path; do not guess or abbreviate components."},
            "recursive": {"type": "boolean", "default": True},
            "mode": {"type": "string", "enum": ["fixed", "regex"], "default": "regex"},
            "case_sensitive": {"type": "boolean", "default": False},
            "include": {"type": "array", "items": {"type": "string"}, "description": "Optional complete file globs, e.g. ['*.py', 'src/**']. Each array item is one pattern."},
            "exclude": {"type": "array", "items": {"type": "string"}, "description": "Optional exclusion globs, e.g. ['dist/**']."},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 10000},
            "include_hidden": {"type": "boolean", "default": False, "description": "Include hidden files/directories. Enable only when the target is expected there."},
            "include_ignored": {"type": "boolean", "default": False, "description": "Ignore .gitignore and other ignore files. This can make broad searches much slower; enable only when required."},
        },
        ["pattern"],
    ),
    _openai_function_schema(
        "read_file",
        "Read a text file by line range (start_line + line_count, default 200) or view an image "
        "(PNG/JPEG/WebP/GIF/BMP; large images downscaled, line params ignored). Paths: virtual `/` or "
        "absolute. Convert PDF/PPTX/spreadsheets with code rather than reading them as text. Reuse exact "
        "paths from ls/glob/grep.",
        {
            "path": {"type": "string", "description": "File path (virtual / or OS absolute)."},
            "start_line": {
                "type": "integer",
                "description": "First line to read (1-based, inclusive). Required.",
                "default": 1,
            },
            "line_count": {
                "type": "integer",
                "description": "Number of lines to return.",
                "default": 200,
                "minimum": 1,
            },
        },
        ["path"],
    ),
    _openai_function_schema(
        "write_file",
        "Write UTF-8 text under WORK_DIR (virtual `/` = workspace root; omit path -> output.txt). "
        "temporary=true writes to TempOutput scratch, returns the real absolute path, and removes it "
        "after the run - use that path afterwards.",
        {
            "path": {
                "type": "string",
                "description": "Destination relative to WORK_DIR or absolute under WORK_DIR. "
                "Omit to use AGENT_DEFAULT_WRITE_FILENAME.",
            },
            "contents": {"type": "string", "description": "Full file content. Legacy alias: content."},
            "content": {"type": "string", "description": "Legacy alias for contents."},
            "temporary": {
                "type": "boolean",
                "description": "Allocate in runtime scratch instead of the requested project path; returns the real absolute path. Removed after execution; never moved to .trash.",
                "default": False,
            },
        },
        ["contents"],
    ),
    _openai_function_schema(
        "apply_patch",
        "Edit text files with a Codex-style patch: exactly one argument `patch`, one or more file "
        "sections. Read the target first and copy exact context lines; malformed, stale or ambiguous "
        "hunks fail atomically without partial writes - re-read and rebuild the hunk. Paths resolve from "
        "WORK_DIR; absolute paths are allowed after approval. Prefer this over rewriting files through "
        "run_shell.",
        {
            "patch": {
                "type": "string",
                "description": (
                    "Complete raw patch text; do not pass a JSON object or separate before/after strings inside this value. "
                    "Use exactly `*** Begin Patch` and `*** End Patch` as boundary lines. Each section starts with exactly one of "
                    "`*** Add File: <path>`, `*** Update File: <path>`, or `*** Delete File: <path>`. Paths are resolved from the "
                    "runtime WORK_DIR without a containment restriction: `..` may reach parent directories, and native absolute "
                    "paths are allowed. Restricted modes may ask for directory approval first; reuse the exact absolute path "
                    "returned by read_file when the target lies outside WORK_DIR. "
                    "For multiple files, start a new Add/Update/Delete File section for every file. For Update File, use a plain `@@` hunk header (never `*** @@`). Every hunk "
                    "body line must begin with exactly one prefix character: space for an unchanged existing line, `-` for an exact "
                    "existing line to remove, or `+` for a line to add. Each update hunk must contain at least one space- or minus-prefixed "
                    "existing line—the tool may describe this as required old, before, or context content. Include enough unchanged "
                    "surrounding lines to make the match unique, preserving indentation and blank lines; a blank context line is a line "
                    "containing one leading space. Add File contains only `+` lines. Delete File has no body or hunks. Minimal update example:\n"
                    "*** Begin Patch\n"
                    "*** Update File: relative/path.txt\n"
                    "@@\n"
                    " unchanged line before\n"
                    "-exact old line\n"
                    "+replacement line\n"
                    " unchanged line after\n"
                    "*** End Patch"
                ),
            },
        },
        ["patch"],
    ),
    _openai_function_schema(
        "delete_file",
        "Soft-delete a file or directory by moving it to WORK_DIR/.trash. Refuses sessions/, skills/ and "
        ".trash/, and refuses when the batch exceeds TRASH_SIZE_WARN_MB. Shell rm -rf / rmdir are "
        "blocked.",
        {
            "path": {
                "type": "string",
                "description": "File or directory: OS-absolute, or virtual / under WORK_DIR.",
            },
            "ignore_errors": {
                "type": "boolean",
                "description": "If true, rmtree ignores per-file errors (Windows file locks may still leave debris)",
                "default": False,
            },
        },
        ["path"],
    ),
    _openai_function_schema(
        "run_shell",
        "Run a shell command with this host's executor (see `## Environment`), cwd=WORK_DIR unless "
        "workdir is set; timeout <=600000 ms. Use run_in_background=true for long jobs (read with "
        "job_output). Outside-workspace paths, network and destructive commands go through approval; "
        "Agent lifecycle processes are protected. Write complex scripts with write_file(temporary=true) "
        "and run the returned path. Each process is under a memory cap (default 25% of physical RAM, "
        "2048-32768 MB); raise it with memory_limit_mb if a command legitimately needs more. Syntax, "
        "quoting and terminal details: sugar-agent-manual -> references/03-tools.md.",
        {
            "command": {"type": "string", "description": "Complete shell command line."},
            "workdir": {"type": "string", "description": "Directory under workspace (relative to workspace root, or absolute). Omit for workspace root. '.' means workspace root."},
            "timeout_ms": {"type": "integer", "description": "Foreground wait in milliseconds (default 30000, maximum 600000). With execution-tools enabled, a still-running authorized command is promoted to a background job.", "default": 30000, "minimum": 1, "maximum": 600000},
            "login": {"type": "boolean", "description": "Use a login shell when the selected executor supports it.", "default": True},
            "run_in_background": {"type": "boolean", "description": "Start an owned background job and return its id immediately.", "default": False},
            "memory_limit_mb": {"type": "integer", "description": "Per-process committed-memory cap in MB for this call. Omit to use RUN_SHELL_PROCESS_MEMORY_MB (default: 25% of physical RAM, clamped to 2048-32768). 0 means no cap for this call.", "minimum": 0, "maximum": 1048576},
        },
        ["command"],
    ),
    _openai_function_schema(
        "activate_skill",
        "Load a skill by name: returns instructions (SKILL.md body) and the skill root directory OS path.",
        {"skill_name": {"type": "string"}},
        ["skill_name"],
    ),
    _openai_function_schema(
        "history_context",
        "Search or read durable conversation history (compressed archives and events). Default "
        "scope=current; use global only for other sessions. Search returns refs; pass one to action=read. "
        "Records truncated or deleted from active history are tagged [已删除] (deleted=true). "
        "include_source=true only when raw-file inspection is required.",
        {
            "action": {
                "type": "string",
                "enum": ["search", "read"],
                "description": "search finds matching records; read expands one stable ref.",
                "default": "search",
            },
            "scope": {
                "type": "string",
                "enum": ["current", "global"],
                "description": "current searches only this session; global searches all local sessions.",
                "default": "current",
            },
            "query": {
                "type": "string",
                "description": "search only: whitespace-separated terms; every term must match.",
            },
            "ref": {
                "type": "string",
                "description": "read only: stable ref returned by search or a compression placeholder.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "default": 10,
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "read only: character offset for paged retrieval.",
            },
            "max_chars": {
                "type": "integer",
                "minimum": 200,
                "maximum": 50000,
                "default": 8000,
                "description": "read only: maximum characters returned for one page.",
            },
            "include_source": {
                "type": "boolean",
                "default": False,
                "description": "Include backing JSONL paths only for explicit raw-file follow-up. On no match, returns scanned source_files (capped). Keep false for clean results.",
            },
        },
        ["action"],
    ),
    _openai_function_schema(
        "context_manage",
        "Manage session context: compact summarizes and trims history; edit_key_context rewrites the "
        "active summary per edit_instruction.",
        {
            "mode": {
                "type": "string",
                "enum": ["compact", "edit_key_context"],
                "description": "compact: summarize and trim model history into active context. edit_key_context: edit the active context summary.",
            },
            "focus": {
                "type": "string",
                "description": "compact only: optional hint on topics to preserve.",
                "default": "",
            },
            "edit_instruction": {
                "type": "string",
                "description": "edit_key_context only: natural-language edits to apply to the active context summary.",
                "default": "",
            },
        },
        ["mode"],
    ),
    _openai_function_schema(
        "task",
        "Delegate a bounded, self-contained subtask to an isolated subagent, or manage an existing one. "
        "Start/resume with a self-contained handoff (objective, paths, constraints, acceptance); never "
        "assume it sees this chat. Foreground waits for the result; background returns an id. Reuse an "
        "existing subagent before starting a new one; resume only for a real follow-up, never to poll. "
        "The parent verifies evidence and synthesizes the answer. Modes, media and worktree details: "
        "sugar-agent-manual -> references/03-tools.md.",
        {
            "action": {
                "type": "string",
                "enum": [
                    "start",
                    "resume",
                    "status",
                    "collect",
                    "interrupt",
                    "steer",
                    "switch_model",
                    "worktree",
                ],
                "description": (
                    "Choose exactly one action and prefer interacting with an existing suitable subagent over creating a similar one. "
                    "start: create a new subagent only after checking status when prior related delegation may exist; provide description "
                    "and prompt, omit resume. resume: continue the same objective with a new instruction, clarification, correction, or "
                    "additional work; requires resume ID and non-empty prompt, and the ID must be a direct child. Also use foreground "
                    "resume to ask that subagent for a complete first-hand account when the user requests execution-process details. "
                    "status: non-blocking state only, not execution details; use it before start when unsure whether a reusable subagent exists; omit resume to "
                    "list all actual subagents recursively, or pass one direct-child ID. "
                    "There is no multi-ID subset form. "
                    "collect: wait for/read existing final output, not a complete process record, before deciding whether follow-up work is needed; resume is optional "
                    "(empty = all), and consumed pending results are cleared. "
                    "interrupt: cancel a running subagent; requires resume ID. "
                    "steer: queue a durable instruction for a currently running subagent. "
                    "switch_model: change an existing subagent to a registered model profile at a safe generation boundary; "
                    "requires resume ID and model_profile_id, preserves the same child history/worktree, and may include an optional prompt. "
                    "worktree: inspect, diff, retain, merge, or discard a managed task worktree."
                ),
            },
            "description": {
                "type": "string",
                "description": (
                    "start only, after the reuse check: specific 3–7 word title describing a genuinely new or deliberately "
                    "independent delegated deliverable; avoid generic or duplicate labels."
                ),
            },
            "prompt": {
                "type": "string",
                "description": (
                    "start/resume, or optional for switch_model: self-contained handoff. Include objective; scope and exact paths; relevant facts or prior "
                    "findings; constraints and non-goals; expected deliverable; and how to verify completion. Include exact errors, "
                    "data, and decisions the subagent cannot infer. For resume, provide only the new instruction and changed facts. "
                    "If the handoff references images, wrap each exact local image path in double quotes so it can be detected reliably; "
                    "explicit remote image references are also supported. These references are serialized as image_url only when the "
                    "selected model profile supports image input; otherwise they remain text, and the subagent cannot see them. "
                    "For an execution-detail request, explicitly ask for all available steps, files, commands/tools, observations, "
                    "decisions and reasons, failures/retries, verification performed, and remaining uncertainty; request facts from "
                    "the subagent's own history rather than asking it to guess or merely repeat its final answer."
                ),
            },
            "subagent_type": {
                "type": "string",
                "enum": [
                    "generalPurpose",
                    "explore",
                    "best-of-n-runner",
                ],
                "description": (
                    "generalPurpose: multi-step tasks (read/write/shell/tools). "
                    "explore: read-only code/data discovery with web access, no writes. "
                    "best-of-n-runner: start N independent implementation/solution attempts when diversity is valuable (see n); "
                    "attempts must use genuinely different strategies and the parent must compare, verify, and synthesize them. "
                    "Use readonly=true for strict local Ask mode "
                    "(no web/MCP/write/shell)."
                ),
                "default": "generalPurpose",
            },
            "model_profile_id": {
                "type": "string",
                "description": (
                    "start or switch_model only. On start, omit by default so the subagent inherits the parent's effective model. "
                    "Choose a registered profile only when its injected models-table capability metadata directly supports "
                    "the delegated task, such as low-cost/high-concurrency batch work, difficult reasoning, or long-context "
                    "research. When the handoff needs media input (for example the current model cannot see images, or the "
                    "user asked a subagent to look at them), the profile's effective input_modalities are authoritative: choose "
                    "one that explicitly includes every required modality (for example image), rather than relying on the model "
                    "family name. "
                    "The available IDs, models, and automatic capability descriptions are injected at "
                    "runtime. A selected "
                    "profile supplies the subagent's endpoint, credentials, model, limits, and reasoning settings. Never guess, abbreviate, "
                    "or pass a raw model name; an unregistered model must first become a profile. Existing subagents keep their current "
                    "profile on ordinary resume; use action=switch_model to change it. A multimodal capability tag is only a routing hint; "
                    "the current message/attachment chain actually accept image input only when the endpoint supports it; the effective input "
                    "modalities and endpoint behavior determine whether media is actually sent."
                ),
                "default": "",
            },
            "run_in_background": {
                "type": "boolean",
                "description": (
                    "start/resume only. false: wait and return the subagent final output in this tool call. "
                    "true: return an ID immediately; use only if the parent can continue without the result. "
                    "Background tasks should be independent of the parent's immediate next step and of other subagents' write scopes. "
                    "After a completion notification, use collect to read it; use status for a non-blocking check."
                ),
                "default": False,
            },
            "resume": {
                "type": "string",
                "description": (
                    "A single subagent ID string; arrays and multiple IDs are unsupported. Required for resume/interrupt/switch_model. "
                    "Prefer reusing this ID with action=resume when the new request continues, clarifies, corrects, or extends that "
                    "subagent's objective; do not start a replacement subagent for the same scope. "
                    "For status/collect, omit it to target all subagents recursively; when supplied from a root session, "
                    "the ID must be a direct child even though the all-subagents view includes nested descendants. "
                    "A virtual best-of-n runner ID is not a resumable child; inspect its attempts with status-all or collect its returned output. "
                    "Use 'self' only with action=resume plus prompt to fork the parent conversation into a new subagent."
                ),
                "default": "",
            },
            "readonly": {
                "type": "boolean",
                "description": "start only: strict local read-only Ask mode with no write, shell, web, or MCP tools.",
                "default": False,
            },
            "isolation": {
                "type": "string",
                "enum": ["auto", "worktree", "shared"],
                "description": (
                    "start only. auto: write-capable generalPurpose tasks use a managed Git worktree "
                    "when the checkout is clean and otherwise fall back to the shared workspace. "
                    "worktree: require isolation and fail before execution when unavailable. "
                    "shared: explicitly use the main workspace. Read-only tasks do not create worktrees."
                ),
                "default": "auto",
            },
            "steer_mode": {
                "type": "string",
                "enum": ["interrupt", "append"],
                "description": (
                    "steer only. interrupt: stop the current model/tool boundary and restart with the queued message. "
                    "append: preserve the current step and append the message at the next safe turn boundary."
                ),
                "default": "interrupt",
            },
            "client_id": {
                "type": "string",
                "description": "steer only: optional caller-stable idempotency key.",
            },
            "worktree_action": {
                "type": "string",
                "enum": ["status", "diff", "retain", "merge", "discard"],
                "description": (
                    "worktree only. merge requires a clean main checkout and aborts safely on conflict; "
                    "discard removes only a verified MyAgent-managed worktree."
                ),
                "default": "status",
            },
            "file_attachments": {
                "type": "array",
                "items": {"anyOf": [{"type": "string"}, {"type": "object", "properties": {
                    "attachmentId": {"type": "string"}, "mediaType": {"type": "string"},
                    "bytes": {"type": "integer"}, "width": {"type": "integer"}, "height": {"type": "integer"},
                    "name": {"type": "string"}
                }, "required": ["attachmentId", "mediaType", "bytes", "width", "height"]}]},
                "description": "start/resume only: WORK_DIR paths, remote image URLs, or durable image attachment references — how an image is handed to a subagent when the current model cannot see it. Images use the normalized read-only path and reference; image-capable profiles receive request previews, other profiles receive deterministic omission text. Text files are inlined up to a cap.",
            },
            "n": {
                "type": "integer",
                "description": "start + best-of-n-runner only: number of parallel, distinct attempts (2–8; default from env).",
                "minimum": 2,
                "maximum": 8,
            },
        },
        ["action"],
    ),
]

# ==================== 工具字典 ====================
from session_control.model_tools import TOOL_DEFINITIONS as _SCHEDULE_TOOL_DEFINITIONS
OPENAI_TOOL_DEFINITIONS.extend(_SCHEDULE_TOOL_DEFINITIONS)

tools = {
    "read_file": read_file,
    "write_file": write_file,
    "run_shell": run_shell,
    "ls": ls,
    "list_dir": ls,
    "apply_patch": apply_patch,
    "edit_file": edit_file,
    "delete_file": delete_file,
    "glob": glob,
    "grep": grep,
    "activate_skill": activate_skill,
    "history_context": history_context,
    "context_manage": context_manage,
    "task": task,
}
