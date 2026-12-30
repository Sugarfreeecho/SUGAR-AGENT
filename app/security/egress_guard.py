from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

try:  # 生产环境按扁平模块导入（app/ 在 sys.path 上）
    from proc_flags import hidden_flags
except ImportError:  # 以 app.* 包路径导入时（测试 / 工具脚本）
    from app.proc_flags import hidden_flags

from path_kernel import dedupe_paths, is_within, prune_covered_paths
from .models import PermissionMode, SandboxHealth


PROTOCOL_VERSION = 1
HELPER_ENV = "SUGAR_AGENT_EGRESS_HELPER"
HELPER_ENABLED_ENV = "EGRESS_HELPER_ENABLED"
FAIL_CLOSED_ENV = "SANDBOX_FAIL_CLOSED"
FAIL_CLOSED_REMOTE_ENV = "SANDBOX_FAIL_CLOSED_REMOTE"
_SESSION_KEY = secrets.token_bytes(32)
_HEALTH_LOCK = threading.Lock()
_HEALTH_CACHE: tuple[float, SandboxHealth, str] | None = None


def egress_helper_enabled(source: Mapping[str, str] | None = None) -> bool:
    env = os.environ if source is None else source
    raw = str(env.get(HELPER_ENABLED_ENV, "1") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def sandbox_fail_closed(
    *,
    session_id: str = "",
    source: Mapping[str, str] | None = None,
) -> bool:
    """Untrusted remote turns (private/group/stranger) require OS isolation by default."""
    env = os.environ if source is None else source
    if str(env.get(FAIL_CLOSED_ENV, "0") or "0").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    if str(env.get(FAIL_CLOSED_REMOTE_ENV, "1") or "1").strip().lower() not in {"0", "false", "no", "off"}:
        return _is_untrusted_remote_turn(session_id)
    return False


def shell_has_full_access(mode: PermissionMode | str | None, session_id: str) -> bool:
    """Keep full access for owner and trusted whitelist turns unless fail-closed overrides it."""
    if mode != PermissionMode.FULL_ACCESS:
        return False
    return not (_is_non_owner_turn(session_id) and sandbox_fail_closed(session_id=session_id))


def shell_uses_strict_read(active_context: Mapping[str, Any] | None) -> bool:
    """Return True when the upcoming shell launch runs sandboxed with strict_read ($HOME denied)."""
    if not active_context:
        return False
    context = active_context.get("context")
    session_id = str(active_context.get("session_id") or "")
    if shell_has_full_access(getattr(context, "mode", None), session_id):
        return False
    fail_closed = sandbox_fail_closed(session_id=session_id)
    if not egress_helper_enabled() and not fail_closed:
        return False
    import session_permissions as sp
    level = sp.turn_level(session_id) if session_id else sp.OWNER
    return sp.axes_for(level).directory < 3


@dataclass(frozen=True)
class PreparedLaunch:
    argv: tuple[str, ...]
    env: dict[str, str]
    health: SandboxHealth
    enforcement_level: str
    ticket_id: str = ""


def _helper_path() -> str:
    configured = str(os.getenv(HELPER_ENV) or "").strip()
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return str(path.resolve())
        return shutil.which(configured) or ""
    name = "sugaragent-egress-helper.exe" if os.name == "nt" else "sugaragent-egress-helper"
    bundled = Path(__file__).resolve().parents[1] / "native" / name
    if bundled.is_file() and (os.name == "nt" or os.access(bundled, os.X_OK)):
        return str(bundled)
    script = bundled.parent / "sugaragent-egress-helper.py"
    return str(script) if script.is_file() else (shutil.which(name) or "")


def _helper_argv(helper: str) -> tuple[str, ...]:
    if helper.lower().endswith(".py"):
        return (os.getenv("SUGAR_AGENT_EGRESS_HELPER_PYTHON") or os.sys.executable, helper)
    return (helper,)


def sandbox_health(*, refresh: bool = False) -> SandboxHealth:
    global _HEALTH_CACHE
    if not egress_helper_enabled():
        return SandboxHealth("disabled", "none", False, "Egress helper is disabled by EGRESS_HELPER_ENABLED=0.")
    helper = _helper_path()
    now = time.monotonic()
    with _HEALTH_LOCK:
        if not refresh and _HEALTH_CACHE and _HEALTH_CACHE[2] == helper and now - _HEALTH_CACHE[0] < 5.0:
            return _HEALTH_CACHE[1]
        if not helper:
            health = SandboxHealth("degraded", "application-policy", False, "Native egress helper is not installed.")
        else:
            try:
                proc = subprocess.run(
                    [*_helper_argv(helper), "health", "--json"], capture_output=True, text=True, timeout=5.0,
                    creationflags=hidden_flags(),
                )
                payload = json.loads(proc.stdout or "{}")
                enforcement = str(payload.get("enforcement") or "")
                valid = (
                    proc.returncode == 0
                    and int(payload.get("protocol") or 0) == PROTOCOL_VERSION
                    and enforcement in {"strong", "partial"}
                )
                health = SandboxHealth(
                    enforcement if valid else "degraded",
                    str(payload.get("backend") or platform.system().lower() or "native-helper"),
                    valid,
                    str(payload.get("reason") or "").strip() if valid else str(payload.get("reason") or proc.stderr or "Native helper health check failed.").strip(),
                    tuple(str(item) for item in (payload.get("capabilities") or []) if str(item)),
                )
            except Exception as exc:
                health = SandboxHealth("degraded", "application-policy", False, f"Native helper unavailable: {type(exc).__name__}")
        _HEALTH_CACHE = (now, health, helper)
        return health


def sandbox_profile_key(*, session_id: str = "") -> str:
    """The profile owns per-session state. Directory rights belong to the launch token."""
    sid = str(session_id or "").strip()
    return f"s:{sid}" if sid else ""


def cleanup_session_sandbox_profile(session_id: str) -> bool:
    """Best-effort removal of the session's OS sandbox profile."""
    key = sandbox_profile_key(session_id=session_id)
    if os.name != "nt" or not key or not egress_helper_enabled():
        return False
    health = sandbox_health()
    if not health.available or "per-session-sid" not in health.capabilities:
        return False
    helper = _helper_path()
    if not helper:
        return False
    try:
        proc = subprocess.run(
            [*_helper_argv(helper), "cleanup-profile", "--profile-key", key],
            capture_output=True,
            text=True,
            timeout=5.0,
            creationflags=hidden_flags(),
        )
        return proc.returncode == 0
    except Exception:
        return False


def _canonical(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sandbox_protected_paths(sessions_dir: Path) -> list[str]:
    """Shared by the Windows ACL installer and the per-launch policy."""
    from .store import security_state_dir

    app_dir = Path(__file__).resolve().parents[1]
    home = Path.home()
    candidates = [
        app_dir / "security", app_dir / ".env", security_state_dir(), sessions_dir,
        *(home / rel for rel in (".ssh", ".aws", ".azure", ".gnupg", ".config/gh")),
    ]
    if sys.platform == "darwin":
        from mac_profile import PACKAGED, DATA
        if PACKAGED:
            candidates.extend(DATA / name for name in (
                "app", ".config", ".sugaragent", ".myagent", "config.bin", "python-site", "python-overlay"))
        candidates.extend(
            home / rel
            for rel in (
                "Library/Keychains",
                "Library/Cookies",
                "Library/Application Support/Google/Chrome",
            )
        )
    # Include absent locations so creating them later does not silently expand a grant.
    return [str(p) for p in dedupe_paths(candidates, resolve=True)]


def _deny_read_dirs(workspace: Path) -> list[str]:
    from agent_harness import SESSIONS_DIR

    protected = sandbox_protected_paths(SESSIONS_DIR)
    if any(is_within(workspace, p) for p in protected):
        raise PermissionError("Sandbox workspace is inside a protected directory")
    return protected


def _is_non_owner_turn(session_id: str) -> bool:
    if not session_id:
        return False
    import session_permissions as sp
    return sp.turn_level(session_id) != sp.OWNER


def _is_untrusted_remote_turn(session_id: str) -> bool:
    """Return True for private/group/stranger turns (below the owner/whitelist tier)."""
    if not session_id:
        return False
    import session_permissions as sp
    return not sp.trusted_tools_allowed(sp.turn_level(session_id))


def _filesystem_grants(
    active_context: Mapping[str, Any],
    argv: Sequence[str],
    *,
    command: str = "",
) -> dict[str, Any]:
    """Carry application-authorized roots, never the process cwd or arbitrary TEMP."""
    import session_permissions as sp
    from session_authorized_dirs import get_authorized_dirs_for_session
    from runtime_files import authorized_scratch_dirs
    from .runtime import _readable_roots, _writable_roots
    from .shell_ast import is_readonly_shell_command

    raw_workspace = active_context.get("workspace")
    has_explicit_workspace = raw_workspace is not None and str(raw_workspace).strip() != ""
    if not has_explicit_workspace and getattr(active_context.get("request"), "metadata", {}).get("workdir"):
        raise PermissionError("Cannot validate a working directory without a workspace")
    workspace = Path(raw_workspace).resolve() if has_explicit_workspace else Path.cwd().resolve()
    session_id = str(active_context.get("session_id") or "")
    level = sp.turn_level(session_id) if session_id else sp.OWNER
    strict_read = sp.axes_for(level).directory < 3

    scratch = authorized_scratch_dirs([], session_id)
    if has_explicit_workspace and sp.axes_for(level).directory < 3:
        base_dirs = _writable_roots(workspace, session_id)
        extra_reads = _readable_roots(workspace, session_id) if command and is_readonly_shell_command(command) else []
    elif has_explicit_workspace:
        base_dirs = [*get_authorized_dirs_for_session(session_id, workspace), *scratch]
        extra_reads = []
    else:
        # Synthetic/test contexts without an explicit workspace still get owned scratch only.
        base_dirs = list(scratch)
        extra_reads = []

    write_paths = dedupe_paths([p for p in base_dirs if Path(p).is_dir()], resolve=True)
    writes = [str(p) for p in write_paths]

    read_candidates: list[Path] = [p for p in extra_reads if Path(p).is_dir()]
    runtime_candidates: list[Path] = []
    # The interpreter needs its DLLs, standard library and site-packages. Do not
    # grant the whole application tree (which also contains security state).
    windows = Path(os.environ.get("WINDIR", r"C:\Windows")).resolve() if os.name == "nt" else None
    for executable in (os.sys.executable, argv[0] if argv else ""):
        resolved = shutil.which(str(executable)) if executable else None
        if not resolved:
            continue
        directory = Path(resolved).resolve().parent
        if windows is not None and is_within(directory, windows):
            continue  # Windows supplies its own AppContainer ACLs.
        runtime_candidates.append(directory)

    read_paths = [
        p for p in prune_covered_paths(dedupe_paths(read_candidates, resolve=True))
        if not any(is_within(p, w) for w in write_paths)
    ]
    runtime_paths = [
        p for p in prune_covered_paths(dedupe_paths(runtime_candidates, resolve=True))
        if not any(is_within(p, w) for w in write_paths)
    ]
    return {
        "workspace": str(workspace) if has_explicit_workspace else "",
        "write_dirs": writes,
        "read_dirs": [str(p) for p in read_paths],
        "runtime_read_dirs": [str(p) for p in runtime_paths],
        "deny_read_dirs": _deny_read_dirs(workspace),
        "scratch_dirs": [str(Path(path).resolve()) for path in scratch],
        "strict_read": strict_read,
    }


def _ticket_for(command: str, request: Any, decision: Any, session_id: str,
                *, filesystem: Mapping[str, Any] | None = None, profile_key: str = "",
                required_capabilities: Sequence[str] = ()) -> tuple[str, str]:
    metadata = dict(getattr(request, "metadata", {}) or {})
    destinations = list(metadata.get("destinations") or [])
    intent = str(metadata.get("egress_intent") or "none")
    payload = {
        "version": PROTOCOL_VERSION,
        "ticket_id": secrets.token_hex(16),
        "session_id": str(session_id or ""),
        "request_digest": str(getattr(decision, "request_digest", "") or ""),
        "command_digest": hashlib.sha256(str(command or "").encode("utf-8")).hexdigest(),
        "network": "deny" if intent == "none" else "allow",
        "intent": intent,
        "destinations": destinations,
        "wildcard": intent in {"unknown", "interactive"} or not destinations,
        "issued_at": int(time.time()),
        "expires_at": int(time.time()) + 120,
        "nonce": secrets.token_hex(16),
    }
    if profile_key:
        payload["profile_key"] = str(profile_key)
    if required_capabilities:
        payload["required_capabilities"] = list(required_capabilities)
    if filesystem is not None:
        payload["filesystem"] = dict(filesystem)
    envelope = {"payload": payload, "signature": hmac.new(_SESSION_KEY, _canonical(payload), hashlib.sha256).hexdigest()}
    return base64.urlsafe_b64encode(_canonical(envelope)).decode("ascii"), str(payload["ticket_id"])


def prepare_egress_launch(
    argv: Sequence[str], env: Mapping[str, str], *, command: str,
    active_context: Mapping[str, Any] | None,
) -> PreparedLaunch:
    child_env = dict(env)
    if not active_context:
        health = SandboxHealth("disabled", "none", False, "No active security context.")
        return PreparedLaunch(tuple(argv), child_env, health, "disabled")
    context = active_context.get("context")
    session_id = str(active_context.get("session_id") or "")
    if shell_has_full_access(getattr(context, "mode", None), session_id):
        health = SandboxHealth("disabled", "none", False, "Full access mode bypasses egress isolation.")
        return PreparedLaunch(tuple(argv), child_env, health, "disabled")
    request = active_context.get("request")
    fail_closed = sandbox_fail_closed(session_id=session_id)
    if not egress_helper_enabled() and not fail_closed:
        health = SandboxHealth("disabled", "none", False, "Egress helper is disabled by configuration.")
        return PreparedLaunch(tuple(argv), child_env, health, "disabled")
    health = sandbox_health()
    intent = str(getattr(request, "metadata", {}).get("egress_intent") or "none")
    child_env["SUGAR_AGENT_EGRESS_INTENT"] = intent
    child_env["SUGAR_AGENT_EGRESS_ENFORCEMENT"] = health.level
    required = {"filesystem-grants", "deny-network" if intent == "none" else "network-in-sandbox"}
    if health.backend == "windows-appcontainer":
        required.add("scoped-filesystem")
    missing = required.difference(health.capabilities)
    if not health.available or (fail_closed and missing):
        reason = health.reason if not health.available else "missing " + ", ".join(sorted(missing))
        try:
            from .runtime import security_store

            security_store().audit(
                session_id=session_id,
                event_type="egress_enforcement",
                request_digest=str(getattr(active_context.get("decision"), "request_digest", "") or ""),
                outcome="degraded",
                payload={"backend": health.backend, "reason": reason, "intent": intent},
            )
        except Exception:
            pass
        if fail_closed:
            raise PermissionError(f"OS sandbox unavailable (fail-closed): {reason}")
        return PreparedLaunch(tuple(argv), child_env, health, "degraded")

    supports_fs = "filesystem-grants" in health.capabilities
    supports_net_sandbox = "network-in-sandbox" in health.capabilities
    if health.backend == "windows-appcontainer" and missing:
        raise PermissionError(
            "Windows egress helper is outdated: rebuild it with "
            "scripts/build_egress_helper_windows.ps1 to enable runtime workspace access."
        )
    filesystem = (
        _filesystem_grants(active_context, argv, command=command)
        if supports_fs and (intent == "none" or supports_net_sandbox)
        else None
    )
    profile_key = (
        sandbox_profile_key(session_id=session_id)
        if "per-session-sid" in health.capabilities
        else ""
    )
    ticket, ticket_id = _ticket_for(
        command,
        request,
        active_context.get("decision"),
        session_id,
        filesystem=filesystem,
        profile_key=profile_key,
        required_capabilities=sorted(required.intersection(health.capabilities)),
    )
    child_env["SUGAR_AGENT_EGRESS_SESSION_KEY"] = base64.urlsafe_b64encode(_SESSION_KEY).decode("ascii")
    child_env["SUGAR_AGENT_EGRESS_COMMAND_DIGEST"] = hashlib.sha256(str(command or "").encode("utf-8")).hexdigest()
    helper = _helper_path()
    return PreparedLaunch(
        (*_helper_argv(helper), "launch", "--ticket", ticket, "--", *tuple(argv)),
        child_env,
        health,
        health.level,
        ticket_id,
    )
