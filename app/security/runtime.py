from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import re
from pathlib import Path
import pathlib
from typing import Any, Iterator
from urllib.parse import urlsplit

from trusted_domains import normalize_host
from runtime_files import authorized_scratch_dirs

from .models import (
    CapabilityRequest,
    DecisionOutcome,
    PERMISSION_PRESETS,
    PermissionContext,
    PermissionMode,
    SandboxProfile,
    SecurityDecision,
    normalize_permission_mode,
)
from .shell_analysis import analyze_shell_command, egress_rule_fingerprint
from .policy import (
    FORCED_APPROVAL_RULES,
    PolicyEngine,
    canonical_path,
    is_within,
    patch_paths,
    protected_path,
    suggest_rule_pattern,
    validate_rule_pattern,
    unsafe_windows_path,
)
from .store import SecurityStore


_ACTIVE_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "myagent_security_context", default=None
)
_STORE: SecurityStore | None = None
SECURITY_ENABLED_ENV_VAR = "SECURITY_ENABLED"

# Policy ASK categories that the one-time "workspace-outside handling
# permission" (write / delete / shell) may auto-allow once the user grants it.
# Read (fs.read), network, dynamic/non-delete destructive shell, credential
# export and policy tampering stay on their own paths and are never covered.
EXTERNAL_OPS_GRANTABLE_RULES = frozenset(
    {"external.write", "delete.review", "process.external"}
)

_POLICY_TAMPER = re.compile(
    r"(?i)(?:app[\\/]+security|security\.sqlite3|runtime[-_]lifecycle|lifecycle_supervisor|windows-sandbox\.json|"
    r"hooks\.json|HOOKS_(?:PATH|CONFIG_PATH|ENABLED)|"
    r"permission_mode|full_access_enabled|auto_review_enabled|security_enabled|"
    r"disable[^\r\n]*(?:security|approval|firewall|defender)|"
    r"set-mppreference|add-mppreference)"
)
# The tamper red line is about *changing* the controls, not about naming them.
# "git status -- app/security/policy.py" and "grep permission_mode app" were
# denied as policy tampering even though they only read. A command that starts
# as an inspection and never redirects, pipes, or invokes a writer is exempt.
_READONLY_INSPECTION = re.compile(
    r"(?is)^\s*(?:git\s+(?:status|diff|log|show|ls-files|grep|rev-parse|blame|cat-file)"
    r"|rg|ag|grep|findstr|select-string|cat|type|more|less|head|tail|wc"
    r"|get-content|get-childitem|get-item|test-path|dir|ls|tree)\b"
)
_READONLY_ESCAPE = re.compile(
    r"(?i)(?:>>?|\||;|&&|\|\||\$\(|`|\brm\b|\bdel\b|\berase\b|remove-item|"
    r"set-content|add-content|out-file|copy-item|move-item|new-item|rename-item|"
    r"set-itemproperty|invoke-expression|\biex\b|\bpython\b|\bnode\b|"
    r"\bpowershell\b|\bcmd\b|\bwsl\b|\btee\b)"
)
# Reading credential-bearing files is treated as an ordinary read: allowed
# inside the workspace, approval-required outside. Only *export* remains an
# unconditional denial (copy out, upload, network send, credential-store dump).
_CREDENTIAL_READ_COMMAND = re.compile(
    r"(?i)"
    r"(?:"
    r"(?:^|[\s\"'@/\\])(?:\.env(?:\.[\w.-]+)?|id_rsa|id_ed25519|"
    r"credentials\.json|login data)(?:$|[\s\"']|[\\/])[^\r\n;&|]{0,60}"
    r"\b(?:echo|print|type|get-content|cat|more|less|head|tail)\b"
    r")|"
    r"(?:"
    r"\b(?:cat|type|get-content|echo|print|more|less|head|tail)\b[^\r\n]{0,400}"
    r"(?:^|[\s\"'@/\\])(?:\.env(?:\.[\w.-]+)?|id_rsa|id_ed25519|"
    r"credentials\.json|login data)(?:$|[\s\"']|[\\/])"
    r")|"
    r"(?:"
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password)\b[^\r\n]{0,60}"
    r"\b(?:echo|print|type|get-content|cat)\b"
    r")|"
    r"(?:"
    r"\b(?:echo|print|type|get-content|cat)\b[^\r\n]{0,400}"
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password)\b"
    r")"
)
_CREDENTIAL_EXPORT_COMMAND = re.compile(
    r"(?i)"
    r"(?:"
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|password)\b[^\r\n]{0,120}"
    r"\b(?:copy|upload|send|curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm|"
    r"scp|sftp|ftp|telnet|nc|ncat|out-file|set-content)\b"
    r")|"
    r"(?:"
    r"(?:^|[\s\"'@/\\])(?:\.env(?:\.[\w.-]+)?|id_rsa|id_ed25519|"
    r"credentials\.json|login data)(?:$|[\s\"']|[\\/])[^\r\n]{0,120}"
    r"\b(?:copy|upload|send|scp|sftp|ftp|telnet|nc|ncat|out-file|set-content)\b"
    r")|"
    r"(?:"
    r"\b(?:curl|wget|invoke-webrequest|invoke-restmethod|iwr|irm|scp|sftp|ftp|nc|ncat)\b"
    r"[^\r\n]{0,400}"
    r"(?:^|[\s\"'@/\\])(?:\.env(?:\.[\w.-]+)?|id_rsa|id_ed25519|"
    r"credentials\.json|login data)(?:$|[\s\"']|[\\/])"
    r")|"
    r"(?:"
    r"\b(?:copy|upload|send|out-file|set-content)\b[^\r\n]{0,400}"
    r"(?:^|[\s\"'@/\\])(?:\.env(?:\.[\w.-]+)?|id_rsa|id_ed25519|"
    r"credentials\.json|login data)(?:$|[\s\"']|[\\/])"
    r")|"
    r"\b(?:cmdkey|credential\s*manager|security\s+find-generic-password)\b"
)
# Statement boundaries for delete detection.
#
# A newline ends a statement in PowerShell and POSIX shells, and ``{`` opens a
# block that usually contains a statement. Without them, a perfectly ordinary
# cleanup written as
#
#     Set-Location "D:\..."
#     Remove-Item -Recurse -Force _pristine_check
#
# or inside ``if(Test-Path $p){ Remove-Item ... }`` was *not* recognised as a
# deletion. That mattered twice over: it stayed a forced red approval even for
# targets inside the workspace (which should be an ordinary yellow deletion),
# and the recorded reason was the vague "destructive command".
_STATEMENT_SEPARATOR = r"(?:^|[;&|\n{])\s*"
_DELETE_COMMAND = re.compile(
    r"(?im)" + _STATEMENT_SEPARATOR + r"(?:rm|rmdir|del|erase|remove-item|git\s+rm)\b|"
    r"\b(?:os\.(?:remove|unlink)|shutil\.rmtree|pathlib\.[^\r\n]*\.unlink)\s*\("
)


def _delete_label(command: str) -> str:
    """Name the delete verb so a plain deletion is still explainable."""
    low = str(command or "").lower()
    if "remove-item" in low:
        return "删除 Remove-Item"
    if "shutil.rmtree" in low:
        return "递归删除目录 shutil.rmtree"
    if re.search(r"\bgit\s+rm\b", low):
        return "删除 git rm"
    if re.search(r"\brmdir\b", low):
        return "删除目录 rmdir"
    if re.search(r"\bdel\b|\berase\b", low):
        return "删除 del/erase"
    if re.search(r"\brm\b", low):
        return "删除 rm"
    if re.search(r"os\.(?:remove|unlink)|\.unlink\s*\(", low):
        return "删除文件 os.remove/unlink"
    return "删除操作"


# Path-ish tokens inside one statement: double-quoted, single-quoted, or bare.
_PATH_TOKEN = re.compile(r"""(?:"([^"\r\n]+)"|'([^'\r\n]+)'|([^\s"'`;|&]+))""")
_STATEMENT_SPLIT = re.compile(r"(?:\r?\n|;|&&|\|\||\|)")


def _delete_targets_text(command: str) -> list[str]:
    """Return the path tokens that a delete statement actually acts on.

    Every outside path in a command is *not* a delete target: a command may
    ``Remove-Item`` a flag file and then start ``C:\\Windows\\System32\\OpenSSH\\
    ssh.exe``. Only tokens inside a statement that carries a delete verb count,
    so an unrelated executable or a ``Resolve-Path`` argument cannot turn an
    ordinary cleanup into a red "system tree" deletion.
    """

    targets: list[str] = []
    for statement in _STATEMENT_SPLIT.split(str(command or "")):
        if not _DELETE_COMMAND.search(statement):
            continue
        for double, single, bare in _PATH_TOKEN.findall(statement):
            token = (double or single or bare).strip()
            if not token or token.startswith("-"):
                continue
            # Variables and env indirection cannot be resolved here; they are
            # neither proof of a system target nor of a safe one.
            if token[0] in "$%~" or "%" in token:
                continue
            if any(sep in token for sep in ("\\", "/", ":", ".")) or token.startswith("*"):
                targets.append(token)
    return targets


def _policy_tamper_match(command: str) -> str:
    """Return the matched control path, unless the command only inspects it."""

    text = str(command or "")
    if not text:
        return ""
    match = _POLICY_TAMPER.search(text)
    if not match:
        return ""
    if _READONLY_INSPECTION.search(text) and not _READONLY_ESCAPE.search(text):
        return ""
    return match.group(0)


def security_store() -> SecurityStore:
    global _STORE
    if _STORE is None:
        _STORE = SecurityStore()
    return _STORE


def security_enabled(source: Any = None) -> bool:
    """Return whether application-level security controls are enabled.

    Missing or empty values default to ``1`` (the normal three-mode permission
    system). An explicit ``0`` forces full access and hides ordinary permission
    controls; non-delete high-risk approval and controller-integrity red lines
    remain.
    """

    env = os.environ if source is None else source
    return str(env.get(SECURITY_ENABLED_ENV_VAR, "1") or "1").strip() != "0"


def permission_context_for_mode(mode: object) -> PermissionContext:
    return PERMISSION_PRESETS[normalize_permission_mode(mode)]


def forced_approval_for(decision: SecurityDecision) -> bool:
    """High-risk commands and session root changes require fresh user approval.

    Rules in ``FORCED_APPROVAL_RULES`` cannot be satisfied by reusable rules,
    session/always grants, or the automatic reviewer. A human-created atomic
    ``allow_once`` grant may authorize exactly one final execution attempt.
    """
    return decision.rule_id in FORCED_APPROVAL_RULES


def always_ask_for(decision: SecurityDecision) -> bool:
    """Operations that must surface a fresh human approval every time.

    Covers dangerous commands and session workspace switches. Credential
    reads inside the workspace are ordinary reads; credential reads outside
    the workspace are ordinary approvals and may be covered by rules.
    """
    return forced_approval_for(decision)


def session_permission_mode(session_id: str) -> PermissionMode:
    """The single global permission mode (shared by all sessions)."""
    if not security_enabled():
        return PermissionMode.FULL_ACCESS
    # Do not disguise a store or migration failure as a mode change. Callers
    # must fail the operation; the persisted global mode remains untouched.
    return normalize_permission_mode(security_store().get_global_permission_mode())


def set_session_permission_mode(session_id: str, mode: object) -> PermissionMode:
    """Switch the single global permission mode.

    All three modes are directly selectable; switching to "approve for me"
    does not require a separate settings enablement (the explicit mode switch
    is itself the opt-in).
    """
    normalized = normalize_permission_mode(mode)
    sid = str(session_id or "").strip()
    if not sid:
        raise ValueError("missing session_id")
    from agent_harness import session_manager

    with session_manager._lock:
        meta = session_manager._load_metadata_unlocked(sid)
        if not meta:
            raise ValueError("session not found")
    if not security_enabled():
        # SECURITY_ENABLED=0 is an environment-level override. Do not overwrite
        # the persisted global choice, so setting it back to 1 restores the
        # user's previous three-mode selection.
        return PermissionMode.FULL_ACCESS
    security_store().set_session_mode(sid, normalized.value)
    return normalized


def _effective_shell_base(workdir_value: object, workspace: Path) -> Path | None:
    """Resolve the run_shell working directory for path classification.

    Mirrors ``agent_tools._resolve_shell_working_dir`` so relative path tokens
    inside the command are resolved exactly like the shell will resolve them.
    Returns ``None`` when the caller did not pin a working directory (the
    command then runs at the workspace root, which is the resolver's default).
    """

    raw = str(workdir_value or "").strip()
    if not raw:
        return None
    try:
        from agent_tools import _resolve_shell_working_dir

        return _resolve_shell_working_dir(raw, workspace)
    except Exception:
        try:
            return canonical_path(raw, workspace)
        except Exception:
            return None


def classify_tool(tool_name: str, arguments: dict[str, Any], workspace: Path) -> CapabilityRequest:
    name = str(tool_name or "").strip()
    args = dict(arguments or {})
    if name in {"scheduled_tasks", "manage_scheduled_task"}:
        return CapabilityRequest.create(action="tool.call", resource=name,
            effect="read" if name == "scheduled_tasks" else "workspace_write", arguments=args,
            metadata={"tool": name, "declared": True})
    if name == "switch_work_dir":
        from agent_harness import normalize_session_work_dir
        target = normalize_session_work_dir(args.get("work_dir"))
        return CapabilityRequest.create(action="session.switch_work_dir",
            resource=str(Path(target).resolve()) if target else str(args.get("work_dir") or ""),
            effect="control", arguments={"arguments": args, "previous_root": str(workspace.resolve())},
            metadata={"tool": name, "declared": True, "valid_directory": bool(target),
                      "previous_root": str(workspace.resolve())})
    from host_tool_contracts import tool_contract as host_tool_contract
    computer_contract = host_tool_contract(name)
    if computer_contract.get("managed_by") == "browser-use":
        effect = computer_contract["effect"]
        metadata = {"tool": name, "declared": True, "network": True}
        if name in {"browser_snapshot", "browser_find", "browser_take_screenshot"} and isinstance(args.get("filename"), str) and args["filename"]:
            output_request = classify_tool("write_file", {"path": args["filename"], "content": ""}, workspace)
            return CapabilityRequest.create(action=output_request.action, resource=output_request.resource,
                effect=output_request.effect, arguments=args,
                metadata={**dict(output_request.metadata), **metadata})
        if name == "browser_tabs" and args.get("action") in {"list", "select"}:
            effect = "read"
        if name == "browser_file_upload" and isinstance(args.get("paths"), list):
            from .policy import sensitive_path
            paths = [canonical_path(path, workspace) for path in args["paths"] if isinstance(path, str)]
            metadata["paths"] = [str(path) for path in paths]
            if any(sensitive_path(path) for path in paths):
                effect = "credential"
                metadata["credential_export"] = True
        return CapabilityRequest.create(action="tool.call", resource=name, effect=effect,
            arguments=args, metadata=metadata)
    if computer_contract.get("managed_by") == "computer-use":
        from agent_tools import _agent_protected_process_ids
        target = args.get("target") if isinstance(args.get("target"), dict) else {}
        pid = target.get("pid", args.get("pid"))
        protected_target = False
        try:
            protected_target = int(pid) in _agent_protected_process_ids() if pid is not None else False
        except (ValueError, TypeError):
            pass
        return CapabilityRequest.create(action="tool.call", resource=name,
            effect="policy_change" if protected_target and computer_contract["effect"] != "read" else computer_contract["effect"],
            arguments=args, metadata={"tool": name, "declared": True,
                                      "permissions": {"security_policy": protected_target and computer_contract["effect"] != "read"}})
    if name in {"job_output", "job_list", "job_kill", "terminal_read", "terminal_list", "terminal_close", "terminal_signal"}:
        # Resource ownership is enforced again by the service. Cancelling an
        # owned operation cannot select an arbitrary process or shell.
        return CapabilityRequest.create(action="tool.call", resource=name, effect="read",
            arguments=args, metadata={"tool": name, "declared": True})
    if name == "terminal_send":
        from execution_services.jobs import _SERVICE
        terminal = _SERVICE.terminals.sessions.get(str(args.get("sessionId"))) if _SERVICE and _SERVICE.terminals else None
        text = str(args.get("text") or "")
        terminal_cwd = terminal.working_directory() if terminal else None
        shell_request = classify_tool("run_shell", {"command": text,
            "workdir": terminal_cwd or str(workspace)}, workspace)
        # Preserve all destructive/self-protection checks from shell analysis.
        # Interactive stdin additionally needs approval; a shell startup grant
        # cannot silently authorize future REPL input or split commands.
        metadata = dict(shell_request.metadata)
        metadata.update(tool=name, terminal_id=args.get("sessionId"), interactive_stdin=True)
        if not terminal_cwd:
            metadata.update(terminal_cwd_unknown=True, external_workspace=True,
                            workspace_delete=False, unknown_target=True,
                            analysis_confidence="low", workdir="", effective_workdir="")
        return CapabilityRequest.create(action="process.exec", resource=text,
            effect=shell_request.effect, arguments=args, metadata=metadata)
    if name == "terminal_open":
        return CapabilityRequest.create(action="tool.call", resource=name, effect="external_write",
            arguments=args, metadata={"tool": name, "declared": True, "permissions": {"shell": True},
                "paths": [str(canonical_path(args.get("cwd") or ".", workspace))]})
    if name.startswith("mcp_"):
        try:
            from agent_mcp import get_tool_contract

            contract = get_tool_contract(name)
        except Exception:
            contract = {}
        effect = str(contract.get("effect") or "unknown").strip().lower()
        return CapabilityRequest.create(
            action="mcp.call",
            resource=_declared_resource(name, args, contract, workspace),
            effect=effect,
            principal="mcp",
            arguments=args,
            metadata={
                "tool": name,
                "declared": bool(contract.get("declared") and effect),
                "network": bool(contract.get("network")),
                "server_source": str(contract.get("server_source") or ""),
                "paths": _declared_paths(args, contract, workspace),
                "contract": contract,
            },
        )
    if name.startswith("plugin_"):
        try:
            from agent_extensions import get_plugin_tool_contract

            contract = get_plugin_tool_contract(name)
        except Exception:
            contract = {}
        effect = str(contract.get("effect") or "unknown").strip().lower()
        return CapabilityRequest.create(
            action="plugin.call",
            resource=_declared_resource(name, args, contract, workspace),
            effect=effect,
            principal="plugin",
            arguments=args,
            metadata={
                "tool": name,
                "declared": bool(contract.get("declared") and effect),
                "network": bool(contract.get("network")),
                "permissions": dict(contract.get("permissions") or {}),
                "paths": _declared_paths(args, contract, workspace),
                "contract": contract,
            },
        )
    if name == "run_shell":
        command = str(args.get("command") or "")
        workdir_val = str(args.get("workdir") or args.get("working_dir") or "").strip()
        exec_base = _effective_shell_base(workdir_val, workspace)
        shell_analysis = analyze_shell_command(command)
        egress_fingerprint = egress_rule_fingerprint(shell_analysis) or ""
        session_grant_digest = (
            hashlib.sha256(egress_fingerprint.encode("utf-8")).hexdigest()
            if egress_fingerprint
            else ""
        )
        try:
            from agent_tools import (
                _agent_self_protection_reason,
                _has_non_delete_dangerous_pattern,
                _is_dangerous,
                _text_mentions_sensitive_tool_resource,
                _danger_scan_text,
                dangerous_matches,
            )
            try:
                from session_authorized_dirs import get_authorized_dirs_for_session
            except Exception:
                get_authorized_dirs_for_session = None
            _session_id_for_auth = None
            try:
                from security.runtime import active_security_context
                _active = active_security_context()
                if _active and isinstance(_active, dict):
                    _session_id_for_auth = str(_active.get("session_id") or "").strip()
            except Exception:
                pass
            if _session_id_for_auth and get_authorized_dirs_for_session:
                try:
                    _auth_dirs = get_authorized_dirs_for_session(_session_id_for_auth, workspace)
                except Exception:
                    _auth_dirs = [workspace.resolve()]
            else:
                _auth_dirs = [workspace.resolve()]
            _auth_dirs = authorized_scratch_dirs(_auth_dirs, _session_id_for_auth or "")
            def _is_authorized_path(p: Path) -> bool:
                for ad in _auth_dirs:
                    if is_within(p.resolve() if p.exists() else p, ad):
                        return True
                return False
            try:
                from agent_tools import _outside_workspace_tokens, _readonly_git_scope_ok, _resolve_shell_token_for_workspace_restrict
                raw_outside = _outside_workspace_tokens(command, workspace, base=exec_base)
                outside_tokens = []
                for raw in raw_outside:
                    try:
                        pp = _resolve_shell_token_for_workspace_restrict(raw, workspace, base=exec_base)
                    except Exception:
                        outside_tokens.append(raw)
                        continue
                    if not _is_authorized_path(pp):
                        outside_tokens.append(raw)
                if workdir_val:
                    try:
                        wd_path = exec_base if exec_base is not None else canonical_path(workdir_val, workspace)
                        if not _is_authorized_path(wd_path):
                            outside_tokens.append(workdir_val)
                    except Exception:
                        outside_tokens.append(workdir_val)
                external = bool(outside_tokens)
                if external and _readonly_git_scope_ok(command, workspace, base=exec_base):
                    external = False
            except Exception:
                from agent_tools import _paths_inside_workspace, _readonly_git_scope_ok
                external = not _paths_inside_workspace(command, workspace, base=exec_base)
                if external and _readonly_git_scope_ok(command, workspace, base=exec_base):
                    external = False
            if workdir_val and not external:
                if exec_base is None:
                    external = True
                else:
                    try:
                        if not _is_authorized_path(exec_base):
                            external = True
                    except Exception:
                        external = True
            # Match against the same data-stripped view as the red-line
            # patterns: a grep for "RMDir" or a tool description that mentions
            # "rm -rf" is text, not a deletion.
            deletion = bool(_DELETE_COMMAND.search(_danger_scan_text(command)))
            # Which paths the delete statement itself acts on, resolved. The
            # policy uses them to tell "delete C:\Windows" apart from "delete my
            # temp dir"; unrelated paths elsewhere in the command are ignored.
            deletion_targets: list[str] = []
            if deletion:
                for token in _delete_targets_text(_danger_scan_text(command)):
                    try:
                        deletion_targets.append(
                            str(_resolve_shell_token_for_workspace_restrict(
                                token, workspace, base=exec_base))
                        )
                    except Exception:
                        continue
            # ``dangerous_matches`` also names *which* red-line pattern hit, so
            # the approval record can explain the block instead of only saying
            # "destructive command".
            danger_hits = dangerous_matches(command)
            destructive = bool(danger_hits or deletion)
            workspace_delete = bool(
                deletion
                and not external
                and not _has_non_delete_dangerous_pattern(command)
            )
            credential_export = bool(
                _text_mentions_sensitive_tool_resource(command)
                or _text_mentions_sensitive_tool_resource(workdir_val)
                or _CREDENTIAL_EXPORT_COMMAND.search(command)
            )
            # Reading credential-bearing files (cat/Get-Content/... a .env,
            # key, credentials file) requires approval regardless of location,
            # so shell cannot bypass the read-tool policy.
            credential_read = bool(_CREDENTIAL_READ_COMMAND.search(command))
            policy_change = bool(_agent_self_protection_reason(command))
        except Exception:
            external = True
            destructive = False
            deletion = False
            deletion_targets = []
            workspace_delete = False
            credential_export = False
            credential_read = False
            policy_change = False
            danger_hits = []
        policy_change = policy_change or bool(_policy_tamper_match(command))
        if deletion and not danger_hits:
            # Plain deletions (Remove-Item -Force, shutil.rmtree, ...) hit no
            # "dangerous pattern", but the approval still has to say what it is.
            danger_hits = [{"kind": "delete.command", "label": _delete_label(command), "matched": ""}]
        danger_kinds = [hit["kind"] for hit in danger_hits]
        danger_labels = [hit["label"] for hit in danger_hits]
        return CapabilityRequest.create(
            action="process.exec",
            resource=command,
            effect="policy_change" if policy_change else ("destructive" if destructive else "workspace_write"),
            arguments=args,
            metadata={
                "tool": name,
                # restrict_to_workspace is intentionally ignored. Old callers
                # may still send it, but the central policy derives scope from
                # the final command and working directory.
                "external_workspace": external,
                "destructive": destructive,
                "deletion": deletion,
                "deletion_targets": deletion_targets,
                "workspace_delete": workspace_delete,
                # Persisted with the approval so a blocked call is explainable
                # later: which red line matched, and in what words.
                "destructive_kinds": danger_kinds,
                "destructive_labels": danger_labels,
                "destructive_summary": "、".join(danger_labels),
                "workdir": workdir_val,
                "effective_workdir": str(exec_base) if exec_base is not None else "",
                "credential_export": credential_export,
                "credential_read": credential_read,
                "policy_change": policy_change,
                **shell_analysis.as_metadata(),
                "egress_rule_fingerprint": egress_fingerprint,
                "session_grant_digest": session_grant_digest,
            },
        )
    if name == "web_search":
        # web_search is read-only and always hits a configured search provider
        # (DuckDuckGo/Brave/Tavily/SearXNG/Jina). It gets its own action so
        # the "always allow same kind" suggestion is a tool-level rule
        # (pattern "web_search") instead of an un-parseable query string.
        return CapabilityRequest.create(
            action="web.search",
            resource=str(args.get("query") or args.get("q") or "web_search"),
            effect="read",
            arguments=args,
            metadata={"tool": name, "network": True},
        )
    if name in {"web_fetch", "web_download"}:
        metadata: dict[str, Any] = {"tool": name, "network": True}
        if name == "web_download":
            raw_path = (
                args.get("path")
                or args.get("target_directory")
                or args.get("file_path")
            )
            if raw_path:
                metadata["paths"] = [str(canonical_path(raw_path, workspace))]
            metadata["allow_workspace_path"] = True
        return CapabilityRequest.create(
            action="network.connect",
            resource=str(args.get("url") or args.get("query") or name),
            effect="workspace_write" if name == "web_download" else "read",
            arguments=args,
            metadata=metadata,
        )
    action = None
    effect = "read"
    if name in {"read_file", "ls", "list_dir", "glob", "grep"}:
        action = "fs.read"
    elif name in {"write_file", "edit_file", "apply_patch"}:
        action, effect = "fs.write", "workspace_write"
    elif name == "delete_file":
        action, effect = "fs.delete", "destructive"
    if action:
        raw = args.get("path") or args.get("file_path") or args.get("root") or "/"
        paths = [str(canonical_path(raw, workspace))]
        if name == "apply_patch":
            patch_text = str(args.get("patch") or "")
            patch_resources = list(patch_paths(patch_text))
            paths = [
                str(canonical_path(item, workspace)) for item in patch_resources
            ] or [str(workspace.resolve())]
            if any(
                line.startswith("*** Delete File:")
                for line in patch_text.splitlines()
            ):
                action, effect = "fs.delete", "destructive"
        resource = paths[0]
        metadata: dict[str, Any] = {"tool": name, "paths": paths}
        if name == "delete_file":
            metadata["soft_delete"] = True
        try:
            from session_authorized_dirs import get_authorized_dirs_for_session
            _sess = None
            try:
                from security.runtime import active_security_context as _asc
                _act = _asc()
                if _act:
                    _sess = str(_act.get("session_id") or "").strip()
            except Exception:
                _sess = None
            if _sess:
                _auth_dirs = get_authorized_dirs_for_session(_sess, workspace)
            else:
                _auth_dirs = [workspace.resolve()]
            _auth_dirs = authorized_scratch_dirs(_auth_dirs, _sess or "")
            _required = []
            _seen_req = set()
            for pp_str in paths:
                try:
                    pp = pathlib.Path(pp_str).resolve()
                except Exception:
                    pp = pathlib.Path(pp_str)
                authorized = False
                for ad in _auth_dirs:
                    if is_within(pp, ad):
                        authorized = True
                        break
                if authorized:
                    continue
                try:
                    if pp.is_file():
                        cand = pp.parent.resolve()
                    elif pp.is_dir():
                        cand = pp.resolve()
                    else:
                        if pp.suffix:
                            cand = pp.parent.resolve()
                        else:
                            cand = pp.resolve()
                except Exception:
                    cand = pp.parent if pp.suffix else pp
                try:
                    cand = cand.resolve()
                except Exception:
                    pass
                s = str(cand)
                low = s.lower() if __import__("os").name == "nt" else s
                if low in _seen_req:
                    continue
                _seen_req.add(low)
                _required.append(s)
            if _required:
                metadata["required_dirs"] = _required
        except Exception:
            pass
        return CapabilityRequest.create(
            action=action, resource=resource, effect=effect, arguments=args,
            metadata=metadata,
        )
    if name == "reload_plugin":
        # Control-plane mutation of one plugin's runtime, not a workspace write.
        return CapabilityRequest.create(
            action="tool.call",
            resource=name,
            effect="control",
            arguments=args,
            metadata={"tool": name, "declared": True},
        )
    if name in {
        "ask_user",
        "show_user",
        "request_restart",
        "tool_search",
        "tool_describe",
        "activate_skill",
        "update_todo",
        "context_manage",
        "task",
        "team",
        "create_goal",
        "get_goal",
        "update_goal",
    }:
        return CapabilityRequest.create(
            action="tool.call",
            resource=name,
            effect="read",
            arguments=args,
            metadata={"tool": name, "declared": True},
        )
    return CapabilityRequest.create(
        action="tool.call", resource=name, effect="unknown",
        arguments=args, metadata={"tool": name},
    )


def classify_hook(
    definition: Any,
    payload: dict[str, Any],
    workspace: Path,
) -> CapabilityRequest:
    command_spec = getattr(definition, "command", None)
    command = str(
        command_spec.platform_command() if command_spec is not None else ""
    ).strip()
    raw_cwd = str(getattr(command_spec, "cwd", "") or "").strip()
    source_root = Path(getattr(definition, "source_root", workspace)).resolve()
    from hooks.executor import _replace_roots
    project_root = Path(payload.get("workspace_root") or payload.get("project_root") or workspace).resolve()
    command = _replace_roots(command, definition, project_root)
    raw_cwd = _replace_roots(raw_cwd, definition, project_root)
    if payload.get("worktree_isolated") or (not raw_cwd and getattr(definition, "source_id", "") == "project"):
        cwd = project_root
    else:
        cwd = canonical_path(raw_cwd, source_root) if raw_cwd else source_root
    config_payload = {
        "hook_id": str(getattr(definition, "execution_id", getattr(definition, "id", ""))),
        "event": str(getattr(definition, "event", "")),
        "source_id": str(getattr(definition, "source_id", "")),
        "plugin_id": str(getattr(definition, "plugin_id", "") or ""),
        "matcher": str(getattr(definition, "matcher", "") or ""),
        "handler_type": str(getattr(definition, "handler_type", "command") or "command"),
        "failure_policy": str(getattr(definition, "failure_policy", "") or ""),
        "priority": int(getattr(definition, "priority", 100) or 100),
        "command": command,
        "cwd": str(cwd),
        "env_allowlist": list(getattr(command_spec, "env_allowlist", ()) or ()),
        "env": dict(getattr(command_spec, "env", {}) or {}),
        "plugin_signature": str(getattr(definition, "plugin_signature", "") or ""),
    }
    config_digest = hashlib.sha256(
        json.dumps(
            config_payload, sort_keys=True, ensure_ascii=False,
            separators=(",", ":"), default=str,
        ).encode("utf-8")
    ).hexdigest()
    return CapabilityRequest.create(
        action="hook.exec",
        resource=command or str(getattr(definition, "execution_id", getattr(definition, "id", "hook"))),
        effect="unknown",
        principal=(
            f"plugin:{getattr(definition, 'plugin_id', '')}"
            if getattr(definition, "plugin_id", None)
            else "project_hook"
        ),
        arguments=config_payload,
        metadata={
            "hook_id": str(getattr(definition, "id", "")),
            "event": str(getattr(definition, "event", "")),
            "cwd": str(cwd),
            "config_digest": config_digest,
            "session_id": str(payload.get("session_id") or ""),
        },
    )


def _declared_paths(
    arguments: dict[str, Any],
    contract: dict[str, Any],
    workspace: Path,
) -> list[str]:
    paths: list[str] = []
    for argument_name in contract.get("path_arguments") or []:
        raw = arguments.get(str(argument_name))
        if raw is not None and str(raw).strip():
            paths.append(str(canonical_path(raw, workspace)))
    return paths


def _declared_resource(
    name: str,
    arguments: dict[str, Any],
    contract: dict[str, Any],
    workspace: Path,
) -> str:
    resources: list[str] = []
    for argument_name in contract.get("resource_arguments") or []:
        raw = arguments.get(str(argument_name))
        if raw is not None and str(raw).strip():
            resources.append(str(raw))
    resources.extend(_declared_paths(arguments, contract, workspace))
    return " | ".join(resources) if resources else name


def _audit_resource(request: CapabilityRequest) -> dict[str, Any]:
    base: dict[str, Any] = {
        "action": request.action,
        "resource_digest": hashlib.sha256(
            str(request.resource or "").encode("utf-8")
        ).hexdigest(),
    }
    if request.action.startswith("fs."):
        base["paths"] = list(request.metadata.get("paths") or [request.resource])
    elif request.action == "process.exec":
        try:
            from .policy import safe_command_prefix

            base["command_prefix"] = safe_command_prefix(request.resource) or "dynamic"
        except Exception:
            base["command_prefix"] = "unknown"
        base["egress_intent"] = str(request.metadata.get("egress_intent") or "none")
        base["destinations"] = list(request.metadata.get("destinations") or [])
        base["analysis_confidence"] = str(request.metadata.get("analysis_confidence") or "")
    elif request.action in {"network.connect", "web.search"}:
        try:
            parsed = urlsplit(str(request.resource or ""))
            base["network_target"] = (
                f"{parsed.scheme}://{parsed.hostname or ''}{parsed.path}"
                if parsed.scheme and parsed.hostname
                else str(request.metadata.get("tool") or request.action)
            )
        except ValueError:
            base["network_target"] = str(request.metadata.get("tool") or request.action)
    else:
        base["resource"] = str(request.metadata.get("tool") or request.metadata.get("hook_id") or request.action)
    return base


def authorize_request(
    *,
    session_id: str,
    request: CapabilityRequest,
    workspace: Path,
) -> tuple[SecurityDecision, PermissionContext]:
    context = permission_context_for_mode(session_permission_mode(session_id))
    store = security_store()
    try:
        from session_authorized_dirs import get_authorized_dirs_for_session
        authorized_dirs = get_authorized_dirs_for_session(session_id, workspace)
    except Exception:
        authorized_dirs = [workspace.resolve()]
    authorized_dirs = authorized_scratch_dirs(authorized_dirs, session_id)
    engine = PolicyEngine(workspace, store.policy_version(), authorized_dirs=authorized_dirs)
    if request.action.startswith("fs."):
        try:
            paths = list(request.metadata.get("paths") or [request.resource])
            req_fs = []
            seen_fs = set()
            for pp_str in paths:
                try:
                    pp = pathlib.Path(pp_str).resolve()
                except Exception:
                    pp = pathlib.Path(str(pp_str))
                if any(is_within(pp, ad) for ad in authorized_dirs):
                    continue
                try:
                    if pp.is_file():
                        cand = pp.parent.resolve()
                    elif pp.is_dir():
                        cand = pp.resolve()
                    else:
                        cand = pp.parent.resolve() if pp.suffix else pp.resolve()
                except Exception:
                    cand = pp.parent if pp.suffix else pp
                try:
                    cand = cand.resolve()
                except Exception:
                    pass
                s = str(cand)
                low = s.lower() if __import__("os").name == "nt" else s
                if low in seen_fs:
                    continue
                seen_fs.add(low)
                req_fs.append(s)
            new_meta_fs = dict(request.metadata)
            if req_fs != request.metadata.get("required_dirs"):
                new_meta_fs["required_dirs"] = req_fs
                request = CapabilityRequest(action=request.action, resource=request.resource, effect=request.effect, principal=request.principal, args_digest=request.args_digest, metadata=new_meta_fs)
        except Exception:
            pass
    if request.action == "process.exec":
        has_required = "required_dirs" in request.metadata
        needs_recompute = (not has_required) or request.metadata.get("external_workspace")
        if needs_recompute:
            try:
                from agent_tools import (
                    _has_non_delete_dangerous_pattern,
                    _is_posix_special_path_skip_workspace_check,
                    _outside_workspace_tokens,
                    _readonly_git_scope_ok,
                    _resolve_shell_token_for_workspace_restrict,
                )
                cmd = str(request.resource or "")
                workdir_raw = str(request.metadata.get("workdir") or "").strip()
                exec_base = (
                    _effective_shell_base(workdir_raw, workspace)
                    if workdir_raw
                    else None
                )
                outside_tokens = []
                for raw in _outside_workspace_tokens(cmd, workspace, base=exec_base):
                    if _is_posix_special_path_skip_workspace_check(raw):
                        continue
                    try:
                        pp = _resolve_shell_token_for_workspace_restrict(
                            raw, workspace, base=exec_base
                        )
                    except Exception:
                        outside_tokens.append(raw)
                        continue
                    if not any(is_within(pp, ad) for ad in authorized_dirs):
                        outside_tokens.append(raw)
                if workdir_raw:
                    if exec_base is None:
                        outside_tokens.append(workdir_raw)
                    elif not any(is_within(exec_base, ad) for ad in authorized_dirs):
                        outside_tokens.append(workdir_raw)
                if outside_tokens and _readonly_git_scope_ok(
                    cmd, workspace, base=exec_base
                ):
                    outside_tokens = []
                req = []
                seen = set()
                for raw in outside_tokens:
                    if _is_posix_special_path_skip_workspace_check(raw):
                        continue
                    try:
                        pp = _resolve_shell_token_for_workspace_restrict(
                            raw, workspace, base=exec_base
                        )
                    except Exception:
                        continue
                    cand = pp.parent if pp.suffix else pp
                    try:
                        cand = cand.resolve()
                    except Exception:
                        pass
                    s = str(cand)
                    low = s.lower() if __import__("os").name == "nt" else s
                    if low in seen:
                        continue
                    seen.add(low)
                    req.append(s)
                new_meta = dict(request.metadata)
                new_meta["required_dirs"] = req
                new_meta["external_workspace"] = bool(outside_tokens)
                new_meta["workspace_delete"] = bool(
                    new_meta.get("deletion")
                    and not outside_tokens
                    and not _has_non_delete_dangerous_pattern(cmd)
                )
                request = CapabilityRequest(action=request.action, resource=request.resource, effect=request.effect, principal=request.principal, args_digest=request.args_digest, metadata=new_meta)
            except Exception:
                pass
    if request.metadata.get("terminal_cwd_unknown"):
        # Path recomputation cannot turn an unobserved PTY location into a
        # workspace grant simply because its relative tokens look harmless.
        metadata = dict(request.metadata)
        metadata.update(external_workspace=True, workspace_delete=False)
        request = CapabilityRequest(action=request.action, resource=request.resource,
            effect=request.effect, principal=request.principal,
            args_digest=request.args_digest, metadata=metadata)
    decision = engine.decide(request, context)
    if decision.outcome != DecisionOutcome.DENY:
        rules = store.active_permission_rules(
            session_id=session_id, workspace=str(workspace)
        )
        rule_decision = engine.rule_decision(request, rules, workspace)
        if rule_decision is not None:
            if rule_decision.outcome == DecisionOutcome.DENY or (
                rule_decision.outcome == DecisionOutcome.ASK and not always_ask_for(decision)
            ):
                decision = rule_decision
            elif (
                not always_ask_for(decision)
                and str(request.metadata.get("egress_intent") or "none")
                not in {"upload", "unknown", "interactive"}
            ):
                decision = rule_decision
    if (
        decision.outcome == DecisionOutcome.ASK
        and not decision.constraints.get("user_rule")
    ):
        required_dirs = decision.constraints.get("required_dirs") or request.metadata.get("required_dirs")
        if required_dirs and decision.rule_id in EXTERNAL_OPS_GRANTABLE_RULES:
            try:
                from session_authorized_dirs import get_authorized_dirs_for_session
                auth_dirs = get_authorized_dirs_for_session(session_id, workspace)
                auth_dirs = authorized_scratch_dirs(auth_dirs, session_id)
                all_authorized = True
                for rd in required_dirs:
                    try:
                        rp = pathlib.Path(str(rd)).resolve()
                    except Exception:
                        rp = pathlib.Path(str(rd))
                    if not any(is_within(rp, ad) for ad in auth_dirs):
                        all_authorized = False
                        break
                if all_authorized:
                    decision = SecurityDecision(
                        DecisionOutcome.ALLOW,
                        "Allowed by directory authorization.",
                        "grant.directory_authorized",
                        decision.request_digest,
                    )
            except Exception:
                pass
        if decision.outcome == DecisionOutcome.ASK and decision.rule_id in EXTERNAL_OPS_GRANTABLE_RULES and store.get_setting("allow_external_workspace_ops"):
            decision = SecurityDecision(
                DecisionOutcome.ALLOW,
                "Allowed by the workspace-outside handling permission (write/delete/shell).",
                "grant.external_workspace_ops",
                decision.request_digest,
            )
        else:
            forced = always_ask_for(decision)
            grant = store.consume_matching_grant(
                session_id,
                decision.request_digest,
                once_only=forced,
            )
            semantic_digest = str(request.metadata.get("session_grant_digest") or "")
            if not grant and semantic_digest and not forced:
                grant = store.consume_matching_grant(
                    session_id,
                    semantic_digest,
                    once_only=False,
                )
            if grant:
                decision = SecurityDecision(
                    DecisionOutcome.ALLOW,
                    f"Approved by {grant} grant.",
                    f"grant.{grant}",
                    decision.request_digest,
                )
    store.audit(
        session_id=session_id,
        event_type="authorization",
        request_digest=decision.request_digest,
        outcome=decision.outcome.value,
        payload={**_audit_resource(request), "rule": decision.rule_id},
    )
    return decision, context


def authorize_tool(
    *,
    session_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    workspace: Path,
) -> tuple[CapabilityRequest, SecurityDecision, PermissionContext]:
    request = classify_tool(tool_name, arguments, workspace)
    decision, context = authorize_request(
        session_id=session_id, request=request, workspace=workspace
    )
    # 身份档位只做"降级"：正常策略已经拒绝的保持原判，避免掩盖真实原因。
    if decision.outcome is not DecisionOutcome.DENY:
        decision = _identity_tool_decision(session_id, tool_name, decision, request)
    return request, decision, context


def _identity_tool_decision(
    session_id: str,
    tool_name: str,
    decision: SecurityDecision,
    request: CapabilityRequest | None = None,
) -> SecurityDecision:
    """按当轮身份的工具档与目录档拦截；工具清单本身不随身份变化。"""
    if decision.outcome is DecisionOutcome.DENY:
        return decision  # 已有策略拒绝优先，保留原始原因与规则。
    try:
        from session_permissions import axes_for, denial_payload, tool_decision, turn_level

        level = turn_level(session_id)
        blocked = _directory_denial(axes_for(level).directory, decision, request)
        if blocked:
            from .models import SecurityDecision as _Decision
            return _Decision(
                DecisionOutcome.DENY,
                blocked,
                "identity.directory_denied",
                decision.request_digest,
                {"directory_axis": axes_for(level).directory, "turn_actor": level,
                 "identity_denial": {"denied_by": level, "rule": "identity.directory_denied",
                                     "available_tools": []}},
            )
        allowed, rule, available = tool_decision(tool_name, level)
        if allowed:
            return decision
        payload = denial_payload(tool_name, level, rule)
    except Exception:
        # 权限模块异常不能把普通工具调用变成放行，也不能误伤本机使用。
        return decision
    listed = "、".join(available) if available else "（无）"
    return SecurityDecision(
        DecisionOutcome.DENY,
        f"工具 {tool_name} 超出当前身份（{payload['denied_by']}）的可用范围；可用工具：{listed}",
        rule,
        decision.request_digest,
        {"identity_denial": payload},
    )


def _directory_denial(axis: int, decision: SecurityDecision, request: CapabilityRequest | None) -> str:
    """目录档 1/2 的补充判定。

    档 3 及以上沿用 app_restricted（区外写需审批）；档 2 把区外写/删直接拒绝；
    档 1 连区内写与进程执行也拒绝。会话目录（`sessions/*`）在 1/2 档连读也一并
    拒绝：那是全机会话存储，`read_file`/`grep` 直读等于绕过 `history_context` 的身份过滤。
    """
    if axis >= 3:
        return ""
    action = str(getattr(request, "action", "") or "")
    rule = str(decision.rule_id or "")
    if action == "fs.read":
        return _sessions_dir_read_denial(axis, request)
    if axis <= 1:
        if action in {"fs.write", "fs.delete", "process.exec"}:
            return "当前身份目录档为 1（会话目录只读），不允许写入、删除或执行进程。"
        return ""
    if action == "fs.write" and rule not in {"app_restricted.write"}:
        return "当前身份目录档为 2（仅会话目录可写），工作区外的写入需升级到目录档 3。"
    if action == "fs.delete" and rule not in {"app_restricted.delete"}:
        return "当前身份目录档为 2（仅会话目录可写），工作区外的删除需升级到目录档 3。"
    return ""


def _sessions_dir_read_denial(axis: int, request: CapabilityRequest | None) -> str:
    """Tier 1/2 may not read the session store through the raw file tools."""
    try:
        # Lazy import: agent_harness pulls in this module at load time.
        from agent_harness import SESSIONS_DIR

        sessions_root = Path(SESSIONS_DIR).resolve()
    except Exception:
        return ""
    metadata = dict(getattr(request, "metadata", None) or {})
    tool = str(metadata.get("tool") or "")
    raw_paths = [str(item) for item in (metadata.get("paths") or []) if str(item or "").strip()]
    if not raw_paths and request is not None:
        raw_paths = [str(request.resource or "")]
    for raw in raw_paths:
        try:
            target = Path(raw).resolve()
        except (OSError, ValueError):
            continue
        if target == sessions_root or sessions_root in target.parents:
            return (
                f"当前身份目录档为 {axis}，不允许读取会话目录 `{sessions_root}` 下的内容"
                f"（{tool or 'fs.read'}）；需要历史请用 `history_context`，它按身份过滤可见会话。"
            )
        if tool == "grep" and target in sessions_root.parents:
            return (
                f"当前身份目录档为 {axis}，不能用 `grep` 以会话目录的上级目录（{target}）为根递归；"
                "请把 path 指到具体子目录，或改用 `history_context`。"
            )
    return ""


def add_permission_rule(
    *,
    behavior: str,
    action: str,
    pattern: str,
    source: str = "user",
    session_id: str = "",
    workspace: Path | str | None = None,
) -> dict[str, Any]:
    """Create a durable allow/deny/ask pattern rule (validated)."""
    validate_rule_pattern(action, pattern, behavior)
    source = str(source or "user").strip().lower()
    if source == "user":
        # User-level rules apply everywhere; session/workspace provenance is
        # irrelevant and would create duplicate rows per session.
        session_id = ""
        ws = ""
    else:
        ws = str(workspace.resolve()) if isinstance(workspace, Path) else str(workspace or "")
    rule_id = security_store().add_permission_rule(
        source=source,
        behavior=behavior,
        action=action,
        pattern=pattern,
        session_id=str(session_id or "").strip(),
        workspace=ws,
    )
    return {
        "id": rule_id,
        "source": source,
        "behavior": str(behavior).strip().lower(),
        "action": str(action).strip().lower(),
        "pattern": str(pattern).strip(),
    }


def list_permission_rules(
    *,
    session_id: str = "",
    workspace: Path | str | None = None,
) -> list[dict[str, Any]]:
    ws = str(workspace.resolve()) if isinstance(workspace, Path) else str(workspace or "")
    return security_store().list_permission_rules(
        session_id=str(session_id or "").strip(), workspace=ws
    )


def delete_permission_rule(rule_id: object) -> bool:
    return security_store().delete_permission_rule(rule_id)


def clear_session_permission_rules(session_id: str) -> int:
    return security_store().clear_session_permission_rules(session_id)


_WEB_FETCH_DOMAINS_KEY = "web_fetch_preapproved_domains"


def _normalize_domain_list(text: str) -> str:
    seen: list[str] = []
    for item in str(text or "").replace(",", "\n").splitlines():
        host = normalize_host(item)
        if not host or host in seen:
            continue
        seen.append(host)
    return "\n".join(seen)


def web_fetch_preapproved_domains() -> list[str]:
    """User-edited pre-approved web_fetch domains (persisted, empty allowed)."""
    raw = security_store().get_text_setting(_WEB_FETCH_DOMAINS_KEY, "")
    return [item for item in _normalize_domain_list(raw).splitlines() if item]


def set_web_fetch_preapproved_domains(domains: list[str]) -> list[str]:
    normalized = _normalize_domain_list("\n".join(str(d) for d in (domains or [])))
    security_store().set_text_setting(_WEB_FETCH_DOMAINS_KEY, normalized)
    return [item for item in normalized.splitlines() if item]


@contextlib.contextmanager
def execution_scope(
    *,
    session_id: str,
    context: PermissionContext,
    request: CapabilityRequest,
    decision: SecurityDecision,
    workspace: Path,
) -> Iterator[None]:
    token = _ACTIVE_CONTEXT.set(
        {
            "session_id": session_id,
            "context": context,
            "request": request,
            "decision": decision,
            "workspace": workspace.resolve(),
        }
    )
    try:
        yield
    finally:
        _ACTIVE_CONTEXT.reset(token)


def active_security_context() -> dict[str, Any] | None:
    return _ACTIVE_CONTEXT.get()


def enforce_leaf(action: str, resource: object) -> None:
    active = active_security_context()
    if not active:
        return
    context: PermissionContext = active["context"]
    if context.mode == PermissionMode.FULL_ACCESS:
        return
    request: CapabilityRequest = active["request"]
    decision: SecurityDecision = active["decision"]
    if decision.outcome != DecisionOutcome.ALLOW:
        raise PermissionError(decision.reason)
    if action.startswith("fs."):
        workspace: Path = active["workspace"]
        expected = canonical_path(request.resource, workspace)
        actual = canonical_path(resource, workspace)
        if unsafe_windows_path(actual):
            raise PermissionError(f"Unsafe Windows path is denied: {actual}")
        if action != "fs.read" and protected_path(actual, workspace):
            raise PermissionError(f"Security-sensitive path is protected: {actual}")
        declared_paths = {
            canonical_path(item, workspace)
            for item in (request.metadata.get("paths") or [])
        }
        if (
            request.metadata.get("allow_workspace_path")
            and is_within(actual, workspace)
        ):
            return
        if declared_paths and actual in declared_paths:
            return
        if expected != actual:
            raise PermissionError("Tool resource changed after authorization.")


def add_approval_grant(
    session_id: str,
    request_digest: str,
    decision: str,
) -> None:
    mapping = {
        "allow_once": ("once", 300.0),
        "allow_session": ("session", 24 * 3600.0),
        "allow_always": ("always", None),
    }
    if decision not in mapping:
        return
    scope, ttl = mapping[decision]
    owner = "*" if scope == "always" else session_id
    security_store().add_grant(owner, request_digest, scope, ttl_seconds=ttl)


def security_status_for_session(session_id: str) -> dict[str, Any]:
    enabled = security_enabled()
    mode = session_permission_mode(session_id)
    context = permission_context_for_mode(mode)
    from .egress_guard import sandbox_health

    guard = sandbox_health()
    restricted = context.sandbox_profile != SandboxProfile.NO_RESTRICTION
    helper_disabled = guard.level == "disabled"
    if not restricted:
        restriction_label = "普通操作不受限制（安全红线保留）"
    elif helper_disabled:
        restriction_label = "出站助手已关闭"
    elif guard.level == "strong":
        restriction_label = "系统级出站防护"
    elif guard.available:
        restriction_label = "系统级出站防护（部分）"
    else:
        restriction_label = "降级防护（应用层识别）"
    return {
        "mode": mode.value,
        "mode_scope": "global",
        "updated_at": security_store().get_global_permission_mode_updated_at(),
        "sandbox_profile": context.sandbox_profile.value,
        "effective_profile": context.sandbox_profile.value,
        "approval_policy": context.approval_policy.value,
        "reviewer": context.reviewer.value,
        "security_enabled": enabled,
        "permission_controls_visible": enabled,
        "restriction": {
            "implementation": "none" if (not restricted or helper_disabled) else guard.backend,
            "label": restriction_label,
            "hard_sandbox": bool(restricted and guard.available),
            "enforcement_level": "disabled" if (not restricted or helper_disabled) else guard.level,
            "reason": "" if not restricted else guard.reason,
            "capabilities": list(guard.capabilities),
            "os_user": "current",
        },
        "available_modes": {
            "ask_for_approval": enabled,
            "approve_for_me": enabled,
            "full_access": enabled,
        },
    }


def security_settings() -> dict[str, bool]:
    store = security_store()
    return {
        "security_enabled": security_enabled(),
        "auto_review_enabled": store.get_setting("auto_review_enabled"),
        "allow_external_workspace_ops": store.get_setting(
            "allow_external_workspace_ops"
        ),
        "full_access_enabled": True,
    }


def update_security_settings(**values: bool) -> dict[str, bool]:
    store = security_store()
    for key in ("auto_review_enabled", "allow_external_workspace_ops"):
        if key in values:
            store.set_setting(key, bool(values[key]))
    return security_settings()
