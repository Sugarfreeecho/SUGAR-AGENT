from __future__ import annotations

import fnmatch
import ntpath
import os
import posixpath
import re
import sys
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from trusted_domains import is_trusted_host, is_trusted_url

from .models import (
    CapabilityRequest,
    DecisionOutcome,
    PermissionContext,
    SandboxProfile,
    SecurityDecision,
)


_PROTECTED_NAMES = {
    ".env",
    ".git",
    ".agents",
    ".myagent",
    ".sugaragent",
    ".config",
    "hooks.json",
}
_SENSITIVE_PARTS = {
    ".ssh",
    ".aws",
    ".azure",
    ".gnupg",
    "credentials",
    "credential manager",
    "browser",
    "cookies",
}
_DYNAMIC_SHELL = re.compile(
    r"(?i)(?:\beval\b|invoke-expression|\biex\b|-(?:enc|encodedcommand)\b|"
    r"\b(?:python|python3|node|ruby|perl)\s+(?:-c|-e)\b|\$\(|`[^`]+`)"
)
_ENV_ASSIGN_PREFIX = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_./:+-]+[ \t]+"
)
_SUBCOMMAND_TOKEN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")

# Prefixes that may never become an *allow* rule for process.exec: matching
# them would be approximately "allow arbitrary code execution". Mirrors
# Claude Code's BARE_SHELL_PREFIXES (bashPermissions.ts). Deny/ask rules on
# these prefixes remain useful and are allowed.
_DANGEROUS_ALLOW_PREFIXES = frozenset(
    {
        "sh", "bash", "zsh", "fish", "csh", "tcsh", "ksh", "dash",
        "cmd", "powershell", "pwsh",
        "env", "xargs", "nice", "stdbuf", "nohup", "timeout", "time",
        "sudo", "doas", "pkexec",
        "eval", "invoke-expression", "iex",
    }
)

# Non-delete high-risk commands, session root changes, and backend restarts
# require fresh human approval. Only an exact once grant may authorize their
# final execution; reusable grants and automatic review cannot. Workspace
# deletion uses its own ordinary yellow rules.
# Dynamic code (`python -c`, `-EncodedCommand`, eval, ...) is an ordinary
# (yellow) approval: it may be granted once or for the session, but never
# becomes an "always allow" rule because its command prefixes are in
# _DANGEROUS_ALLOW_PREFIXES.
FORCED_APPROVAL_RULES = frozenset(
    {"process.destructive", "session.workspace_switch", "runtime.restart"}
)


def deletion_only_destructive(request: "CapabilityRequest") -> bool:
    """Return whether the only red line is file deletion.

    ``Remove-Item``/``rm``/``shutil.rmtree`` on a specific path is an ordinary
    file operation whose blast radius the preview already shows. Real system
    red lines (``format``, ``diskpart``, ``dd``, ``shutdown``/``reboot``,
    netadapter disable, fork bomb) keep the forced red approval even when the
    same command also deletes something.
    """

    kinds = [str(kind) for kind in (request.metadata.get("destructive_kinds") or [])]
    return (
        bool(request.metadata.get("deletion"))
        and bool(kinds)
        and all(kind.startswith("delete.") for kind in kinds)
    )


# Deleting a whole system tree is not "an ordinary file": the blast radius is
# the operating system, and no directory grant should ever make it routine.
_PROTECTED_DELETE_TREES = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "c:\\$recycle.bin",
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/var",
    "/boot",
    "/system",
    "/library",
    "/applications",
)


_POSIX_PROTECTED_DELETE_TREES = (
    "/etc",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/var",
    "/boot",
    "/system",
    "/library",
    "/applications",
)

# App-install directories under which a packaged desktop build may place its
# own runtime workspace (e.g. /Applications/SugarAgent.app/.../workspace on
# macOS, or C:\Program Files\...\workspace on Windows). Deleting the container
# itself or another app remains a red-line system deletion, while deleting a
# strict child of a deeply nested authorized workspace / WORK_DIR is ordinary.
_APP_CONTAINER_PROTECTED_TREES = (
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
    "/applications",
)
_TRAILING_WILDCARD_SEGMENT_RE = re.compile(r"([\\/])[*?]+[\\/]*$")


def _protected_delete_trees() -> tuple[str, ...]:
    """Protected system trees including the active OS drive/directories."""

    trees = list(_PROTECTED_DELETE_TREES)
    for var in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        val = str(os.environ.get(var) or "").strip()
        if val:
            norm = val.lower().replace("/", "\\").rstrip("\\")
            if norm and norm not in trees:
                trees.append(norm)
    sys_drive = str(os.environ.get("SystemDrive") or "").strip().lower().rstrip("\\/")
    if sys_drive:
        recycle = f"{sys_drive}\\$recycle.bin"
        if recycle not in trees:
            trees.append(recycle)
    return tuple(trees)


def _app_container_protected_trees() -> tuple[str, ...]:
    """App-install roots under which a packaged workspace may legitimately live."""

    trees = list(_APP_CONTAINER_PROTECTED_TREES)
    for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        val = str(os.environ.get(var) or "").strip()
        if val:
            norm = val.lower().replace("/", "\\").rstrip("\\")
            if norm and norm not in trees:
                trees.append(norm)
    return tuple(trees)


def _strip_trailing_wildcard_segments(raw: str) -> str:
    cleaned = str(raw or "").strip()
    while len(cleaned) > 2:
        match = _TRAILING_WILDCARD_SEGMENT_RE.search(cleaned)
        if not match:
            break
        prefix = cleaned[: match.start()]
        sep = match.group(1)
        # Preserve separator when stripping down to a filesystem/drive root
        # (e.g. "C:\*" -> "C:\" rather than drive-relative "C:").
        cleaned = (
            (prefix + sep)
            if (not prefix or (len(prefix) == 2 and prefix[1] == ":"))
            else prefix
        )
    return cleaned


def _norm_posix_protected(raw: str) -> str:
    text = _strip_trailing_wildcard_segments(raw)
    if not text or not text.startswith("/"):
        return ""
    norm = posixpath.normpath(text).lower()
    return norm.rstrip("/") or "/"


def _norm_native_protected(raw: str) -> str:
    text = _strip_trailing_wildcard_segments(raw)
    if not text:
        return ""
    if re.match(r"^[a-zA-Z]:[\\/]", text):
        norm = ntpath.normpath(text.replace("/", "\\")).lower()
        return norm.rstrip("\\") or norm
    if text.startswith("/"):
        norm = posixpath.normpath(text).lower()
        return norm.rstrip("/") or "/"
    return ""


def _normalize_safe_delete_roots(
    safe_roots: Iterable[Path | str] | None,
) -> tuple[list[str], list[str]]:
    posix_roots: list[str] = []
    native_roots: list[str] = []
    for root in safe_roots or ():
        if root is None:
            continue
        if isinstance(root, Path):
            if os.name == "nt" and not root.drive:
                raw_posix = root.as_posix().strip()
                if raw_posix.startswith("/"):
                    norm_p = _norm_posix_protected(raw_posix)
                    if norm_p and norm_p not in posix_roots:
                        posix_roots.append(norm_p)
                    continue
            raw_root = str(root).strip()
        else:
            raw_root = str(root).strip()
            if os.name == "nt" and raw_root.startswith("/"):
                norm_p = _norm_posix_protected(raw_root)
                if norm_p and norm_p not in posix_roots:
                    posix_roots.append(norm_p)
                continue
        if not raw_root:
            continue
        try:
            resolved_str = str(Path(raw_root).resolve())
        except Exception:
            continue
        norm_n = _norm_native_protected(resolved_str)
        if not norm_n:
            continue
        if norm_n not in native_roots:
            native_roots.append(norm_n)
        if norm_n.startswith("/") and norm_n not in posix_roots:
            posix_roots.append(norm_n)
    return posix_roots, native_roots


def _is_strict_subpath_of_nested_root(
    target_norm: str,
    matched_tree: str,
    safe_roots_norm: list[str],
    sep: str,
    app_container_trees: tuple[str, ...],
) -> bool:
    if matched_tree not in app_container_trees:
        return False
    tree_prefix = matched_tree + sep
    for root in safe_roots_norm:
        if not root.startswith(tree_prefix):
            continue
        rel = root[len(tree_prefix):]
        parts = [part for part in rel.split(sep) if part]
        # Require at least two levels below the app container (e.g.
        # /Applications/SugarAgent.app/.../workspace or
        # C:\Program Files\SugarAgent\workspace). Neither /Applications nor
        # /Applications/SugarAgent.app itself may ever be exempted.
        if len(parts) < 2:
            continue
        if target_norm.startswith(root + sep):
            return True
    return False


def _is_posix_root_or_protected(
    raw: str,
    *,
    posix_safe_roots: list[str] | None = None,
    app_container_trees: tuple[str, ...] = (),
) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    if text in {"/", "\\", "/*", "\\*"}:
        return True
    cleaned = _strip_trailing_wildcard_segments(text)
    if cleaned in {"/", "\\", "/*", "\\*"}:
        return True
    norm = _norm_posix_protected(text)
    if not norm:
        return False
    if norm == "/":
        return True
    roots = posix_safe_roots or []
    for tree in _POSIX_PROTECTED_DELETE_TREES:
        if norm == tree or norm.startswith(tree + "/"):
            if roots and _is_strict_subpath_of_nested_root(
                norm, tree, roots, "/", app_container_trees
            ):
                continue
            return True
    return False


def deletion_hits_protected_target(
    request: "CapabilityRequest",
    *,
    safe_roots: Iterable[Path | str] | None = None,
) -> bool:
    """Return whether a deletion targets a root or a system tree.

    ``remove-item -recurse -force C:\\Windows`` deletes a specific path, so it
    looks like an ordinary deletion, but the path is the operating system. Those
    targets keep the forced red approval.

    When a packaged desktop install places its workspace inside an app container
    such as ``/Applications/SugarAgent.app/Contents/Resources/runtime/workspace``,
    deleting a strict child inside that workspace is an ordinary deletion rather
    than deleting ``/Applications``; deleting the workspace root itself, the app
    bundle, or any other app keeps the forced red approval.
    """

    targets = [str(item) for item in (request.metadata.get("deletion_targets") or [])]
    if not targets:
        return False
    protected_trees = _protected_delete_trees()
    app_container_trees = _app_container_protected_trees()
    posix_safe_roots, native_safe_roots = _normalize_safe_delete_roots(safe_roots)
    try:
        home = Path.home().resolve()
    except Exception:
        home = None
    for raw in targets:
        if _is_posix_root_or_protected(
            raw,
            posix_safe_roots=posix_safe_roots,
            app_container_trees=app_container_trees,
        ):
            return True
        cleaned = _strip_trailing_wildcard_segments(raw)
        try:
            candidate = Path(cleaned).resolve()
        except Exception:
            # Unresolvable targets never reach here (variables are filtered out
            # when the target list is built); if one slips through it proves
            # nothing, so it does not by itself justify the red lane.
            continue
        if candidate.parent == candidate:
            return True  # drive root ("C:\\") or filesystem root ("/")
        if home is not None and (candidate == home or candidate == home.parent):
            return True
        text = str(candidate).lower().rstrip("\\/")
        for tree in protected_trees:
            if text == tree or text.startswith(tree + "\\") or text.startswith(tree + "/"):
                sep = "/" if tree.startswith("/") else "\\"
                roots_for_tree = posix_safe_roots if sep == "/" else native_safe_roots
                norm_target = (
                    _norm_posix_protected(str(candidate))
                    if sep == "/"
                    else _norm_native_protected(str(candidate))
                )
                if norm_target and _is_strict_subpath_of_nested_root(
                    norm_target, tree, roots_for_tree, sep, app_container_trees
                ):
                    continue
                return True
    return False


def canonical_path(raw: object, workspace: Path) -> Path:
    text = str(raw or "").strip()
    if not text or text == "/":
        candidate = workspace
    else:
        p = Path(text).expanduser()
        if os.name == "nt" and text.startswith("/") and not re.match(r"^/[A-Za-z]:", text):
            candidate = workspace / text.lstrip("/\\")
        elif not p.is_absolute():
            candidate = workspace / p
        else:
            candidate = p
    return Path(os.path.realpath(str(candidate))).resolve(strict=False)


def is_within(path: Path, root: Path) -> bool:
    try:
        os.path.commonpath((os.path.normcase(str(path)), os.path.normcase(str(root))))
        return path == root or root in path.parents
    except (ValueError, OSError):
        return False


def protected_path(path: Path, workspace: Path) -> bool:
    configured_hooks = os.getenv("HOOKS_PATH") or os.getenv("HOOKS_CONFIG_PATH")
    if configured_hooks:
        configured_path = canonical_path(configured_hooks, workspace)
        if path == configured_path or configured_path in path.parents:
            return True
    try:
        rel_parts = [part.lower() for part in path.relative_to(workspace).parts]
    except ValueError:
        rel_parts = [part.lower() for part in path.parts]
    return any(part in _PROTECTED_NAMES or part.startswith(".env.") for part in rel_parts)


def sensitive_path(path: Path) -> bool:
    lowered = {part.lower() for part in path.parts}
    if lowered & _SENSITIVE_PARTS:
        return True
    name = path.name.lower()
    return (
        name == ".env"
        or name.startswith(".env.")
        or name in {"id_rsa", "id_ed25519", "credentials.json", "login data"}
    )


def unsafe_windows_path(path: Path) -> bool:
    if os.name != "nt":
        return False
    text = str(path)
    lowered = text.lower()
    if lowered.startswith(("\\\\?\\", "\\\\.\\", "\\??\\", "\\globalroot\\")):
        return True
    # Keep the drive separator, reject any additional colon (NTFS ADS).
    tail = text[2:] if len(text) >= 2 and text[1] == ":" else text
    if ":" in tail:
        return True
    reserved = {
        "con", "prn", "aux", "nul", "clock$",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
    return any(part.split(".", 1)[0].lower() in reserved for part in path.parts)


def security_control_path(path: Path) -> bool:
    controller_root = Path(__file__).resolve().parent
    app_root = controller_root.parent
    mailbox = str(os.getenv("MYAGENT_LIFECYCLE_STATE_PATH") or "").strip()
    try:
        from .store import security_state_dir

        state_root = security_state_dir()
    except Exception:
        state_root = None
    return (
        is_within(path, controller_root)
        or path in {app_root / "runtime_lifecycle.py", app_root / "lifecycle_supervisor.py"}
        or bool(mailbox and is_within(path, Path(mailbox).resolve().parent))
        or path == (app_root / ".env")
        or bool(state_root is not None and is_within(path, state_root))
    )


def normalize_rule_command(command: object) -> str:
    """Trim a shell command for rule matching, skipping safe env assignments."""
    text = str(command or "").strip()
    while True:
        match = _ENV_ASSIGN_PREFIX.match(text)
        if not match:
            break
        text = text[match.end():].strip()
    return " ".join(text.split())


def safe_command_prefix(command: object) -> str | None:
    """Stable command+subcommand prefix used for 'allow same kind' rules.

    Returns None for dangerous wrappers or prefixes that cannot round-trip
    safely (mirrors Claude Code's getSimpleCommandPrefix restrictions).
    """
    tokens = normalize_rule_command(command).split()
    if not tokens:
        return None
    first = tokens[0].lower()
    if first in _DANGEROUS_ALLOW_PREFIXES:
        return None
    prefix = first
    if (
        len(tokens) >= 2
        and _SUBCOMMAND_TOKEN.fullmatch(tokens[1].lower())
    ):
        prefix = f"{first} {tokens[1].lower()}"
    if re.search(r"""[;&|><`$(){}*?"'\\]""", prefix):
        return None
    return prefix


def validate_rule_pattern(action: str, pattern: str, behavior: str) -> None:
    action = str(action or "").strip().lower()
    pattern = str(pattern or "").strip()
    behavior = str(behavior or "").strip().lower()
    if not action or not pattern:
        raise ValueError("action 与 pattern 不能为空")
    if behavior == "allow" and action == "process.exec":
        prefix = pattern[:-2].strip() if pattern.endswith(":*") else pattern
        prefix_lower = prefix.lower()
        if prefix_lower in _DANGEROUS_ALLOW_PREFIXES:
            raise ValueError(f"不允许为危险命令前缀创建放行规则：{prefix}")
        if re.search(r"""[;&|><`$(){}]""", pattern):
            raise ValueError("放行规则不能包含命令连接符或动态代码标记")


def _command_matches(command: object, pattern: str) -> bool:
    text = normalize_rule_command(command).lower()
    pat = str(pattern or "").strip().lower()
    if not pat or pat == "*":
        return False
    prefix = pat[:-2].strip() if pat.endswith(":*") else pat
    if not prefix or prefix == "*":
        return False
    if text == prefix:
        return True
    return text.startswith(prefix + " ")


def _norm_rule_path(path: Path) -> str:
    text = str(path)
    if os.name == "nt":
        return text.lower().replace("/", "\\").rstrip("\\") or "\\"
    return text.rstrip("/") or "/"


def _path_matches(canonical: Path, pattern: str) -> bool:
    target = _norm_rule_path(canonical)
    pat = _norm_rule_path(Path(str(pattern or "")))
    recursive = pat.endswith("**")
    direct = (not recursive) and pat.endswith("*")
    if recursive:
        base = pat[:-2].rstrip("\\/")
    elif direct:
        base = pat[:-1].rstrip("\\/")
        return bool(base) and _norm_rule_path(canonical.parent) == base
    else:
        base = pat
    if not base:
        return False
    if target == base:
        return True
    sep = "\\" if os.name == "nt" else "/"
    return target.startswith(base + sep)


def _url_matches(url: object, pattern: str) -> bool:
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    if not parsed.scheme or not parsed.netloc:
        return False
    raw_pat = str(pattern or "").strip().lower()
    target_host = parsed.netloc.lower()
    if "://" in raw_pat:
        try:
            p = urlsplit(raw_pat)
        except ValueError:
            return False
        if not p.scheme or not p.netloc:
            return False
        if p.scheme != parsed.scheme.lower() or p.netloc != target_host:
            return False
        if p.path in ("", "/", "/*"):
            return True
        if p.path.endswith("*"):
            head = p.path[:-1]
            return not head or parsed.path.lower().startswith(head)
        return parsed.path.lower().startswith(p.path.lower())
    return target_host == raw_pat or target_host.endswith("." + raw_pat)


def _tool_name_matches(name: object, pattern: str) -> bool:
    return fnmatch.fnmatchcase(
        str(name or "").lower(), str(pattern or "").lower()
    )


def match_rule_for_request(
    request: "CapabilityRequest",
    rule: dict[str, object],
    workspace: Path,
) -> bool:
    action = str(rule.get("action") or "").strip().lower()
    pattern = str(rule.get("pattern") or "").strip()
    if not action or not pattern or action != request.action:
        return False
    if action == "process.exec":
        return _command_matches(request.resource, pattern)
    if action.startswith("fs."):
        raw = request.metadata.get("paths")
        if not isinstance(raw, (list, tuple)) or not raw:
            raw = [request.resource]
        try:
            canonical = [canonical_path(item, workspace) for item in raw]
        except Exception:
            return False
        return bool(canonical) and all(
            _path_matches(path, pattern) for path in canonical
        )
    if action == "network.connect":
        return _url_matches(request.resource, pattern)
    if action == "web.search":
        return _tool_name_matches(
            request.metadata.get("tool") or request.resource, pattern
        )
    if action in {"mcp.call", "plugin.call", "tool.call"}:
        name = request.metadata.get("tool") or request.resource
        return _tool_name_matches(name, pattern)
    return _tool_name_matches(request.resource, pattern)


def suggest_rule_pattern(
    request: "CapabilityRequest",
    workspace: Path,
) -> dict[str, str] | None:
    """Generate a safe, reusable pattern for the 'allow same kind' button."""
    action = str(request.action or "")
    if action == "process.exec":
        egress_intent = str(request.metadata.get("egress_intent") or "none")
        # Upload and opaque-network approvals are intentionally task/once
        # scoped. A broad process.exec allow rule would silently authorize
        # future data transmission with different arguments.
        if egress_intent in {"upload", "unknown", "interactive"}:
            return None
        if request.metadata.get("deletion"):
            # A "rm:*" prefix rule would authorize every later deletion,
            # including ones outside the workspace, with none of the evidence
            # the approval card shows. Deletions are approved per call or
            # through a directory grant, never as a command-prefix rule.
            return None
        prefix = safe_command_prefix(request.resource)
        if prefix is None:
            return None
        return {"action": action, "pattern": f"{prefix}:*"}
    if action.startswith("fs."):
        raw = request.metadata.get("paths")
        if not isinstance(raw, (list, tuple)) or not raw:
            raw = [request.resource]
        if len(raw) != 1:
            # A reusable rule for one path must never authorize sibling paths
            # that happened to share the same multi-file request.
            return None
        try:
            path = canonical_path(raw[0], workspace)
        except Exception:
            return None
        if path.is_dir():
            pattern = f"{path}{os.sep}**"
        elif action == "fs.read":
            pattern = f"{path.parent}{os.sep}**"
        else:
            pattern = str(path)
        return {"action": action, "pattern": pattern}
    if action == "network.connect":
        try:
            parsed = urlsplit(str(request.resource or ""))
        except ValueError:
            return None
        if not parsed.scheme or not parsed.netloc:
            return None
        return {"action": action, "pattern": f"{parsed.scheme}://{parsed.netloc}/*"}
    if action == "web.search":
        name = str(request.metadata.get("tool") or request.resource or "")
        if not name:
            return None
        return {"action": action, "pattern": name}
    if action in {"mcp.call", "plugin.call", "tool.call"}:
        name = str(request.metadata.get("tool") or request.resource or "")
        if not name:
            return None
        if action in {"mcp.call", "plugin.call"} and name.count("__") >= 2:
            pattern = f"{name.rsplit('__', 1)[0]}__*"
        else:
            pattern = name
        return {"action": action, "pattern": pattern}
    return None


class PolicyEngine:
    def __init__(self, workspace: Path, policy_version: int = 1, authorized_dirs: list[Path] | None = None):
        raw_inputs: list[Path | str] = [workspace, *(authorized_dirs or ())]
        self._posix_safe_roots: tuple[str, ...] = (
            tuple(
                p.as_posix()
                for p in raw_inputs
                if isinstance(p, Path) and not p.drive and p.as_posix().startswith("/")
            )
            if os.name == "nt"
            else ()
        )
        self.workspace = workspace.resolve()
        self.policy_version = max(1, int(policy_version))
        if authorized_dirs:
            self.authorized_dirs = [Path(d).resolve() for d in authorized_dirs]
        else:
            self.authorized_dirs = [self.workspace]

    def _protected_delete_safe_roots(self) -> tuple[Path | str, ...]:
        roots: list[Path | str] = [self.workspace, *self.authorized_dirs]
        if self._posix_safe_roots:
            roots.extend(self._posix_safe_roots)
        env_work_dir = str(os.environ.get("WORK_DIR") or "").strip()
        if env_work_dir:
            roots.append(env_work_dir)
        harness = sys.modules.get("agent_harness")
        harness_work_dir = getattr(harness, "WORK_DIR", None) if harness is not None else None
        if harness_work_dir:
            roots.append(harness_work_dir)
        return tuple(roots)

    def _is_authorized(self, path: Path) -> bool:
        try:
            cp = path.resolve()
        except Exception:
            cp = path
        for auth in self.authorized_dirs:
            if is_within(cp, auth):
                return True
        return False

    def _required_dirs_for_paths(self, paths: list[Path]) -> list[str]:
        req: list[str] = []
        seen: set[str] = set()
        for raw in paths or []:
            try:
                cp = Path(raw).resolve()
            except Exception:
                cp = Path(str(raw))
            if self._is_authorized(cp):
                continue
            try:
                if cp.is_file():
                    cand = cp.parent.resolve()
                elif cp.is_dir():
                    cand = cp.resolve()
                else:
                    if cp.suffix:
                        cand = cp.parent.resolve()
                    else:
                        cand = cp.resolve()
            except Exception:
                cand = cp.parent if cp.suffix else cp
            try:
                cand = cand.resolve()
            except Exception:
                pass
            s = str(cand)
            low = s.lower() if __import__('os').name == 'nt' else s
            if low in seen:
                continue
            seen.add(low)
            req.append(s)
        return req

    def rule_decision(
        self,
        request: "CapabilityRequest",
        rules: Iterable[dict[str, object]],
        workspace: Path | None = None,
    ) -> SecurityDecision | None:
        """Apply user rules with deny > ask > allow precedence.

        Only the highest-precedence matching rule is returned. Rules never
        apply to requests the base policy already denied (credential export,
        policy tampering, protected paths); the caller enforces that.
        """
        workspace = workspace or self.workspace
        best: tuple[int, dict[str, object]] | None = None
        rank = {"deny": 3, "ask": 2, "allow": 1}
        for rule in rules or []:
            behavior = str(rule.get("behavior") or "").lower()
            if behavior not in rank:
                continue
            if not match_rule_for_request(request, rule, workspace):
                continue
            if best is None or rank[behavior] > best[0]:
                best = (rank[behavior], rule)
        if best is None:
            return None
        _, rule = best
        behavior = str(rule.get("behavior") or "").lower()
        pattern = str(rule.get("pattern") or "")
        digest = request.digest(self.policy_version)
        if behavior == "deny":
            return SecurityDecision(
                DecisionOutcome.DENY,
                f"已被权限规则拒绝：{pattern}",
                f"rule.deny.{request.action}",
                digest,
                {"user_rule": True, "pattern": pattern},
            )
        if behavior == "ask":
            return SecurityDecision(
                DecisionOutcome.ASK,
                f"权限规则要求审批：{pattern}",
                f"rule.ask.{request.action}",
                digest,
                {"user_rule": True, "pattern": pattern},
            )
        return SecurityDecision(
            DecisionOutcome.ALLOW,
            f"已被权限规则放行：{pattern}",
            f"rule.allow.{request.action}",
            digest,
            {"user_rule": True, "pattern": pattern},
        )

    def decide(
        self,
        request: CapabilityRequest,
        context: PermissionContext,
        *,
        sandbox_available: bool | None = None,
    ) -> SecurityDecision:
        digest = request.digest(self.policy_version)

        def result(outcome: DecisionOutcome, rule: str, reason: str, **constraints):
            return SecurityDecision(outcome, reason, rule, digest, constraints)

        # Controller integrity is a safety invariant, not an approval setting.
        # Full access may bypass ordinary workspace/network approvals, but it
        # must never authorize a tool to terminate or tamper with the Agent.
        if request.effect == "policy_change":
            return result(
                DecisionOutcome.DENY,
                "effect.policy_change.deny",
                "policy_change is denied by the application security policy.",
            )

        # Non-delete destructive shell commands retain their atomic human-
        # approval gate in every mode. Workspace-scoped deletion is an
        # ordinary yellow permission, so full access and auto review can
        # handle it without a forced human dialog. Credential export remains
        # a hard process boundary. These checks precede the full-access path.
        if request.action == "process.exec":
            if request.metadata.get("credential_export"):
                return result(
                    DecisionOutcome.DENY,
                    "process.credential",
                    "Credential export is denied.",
                )
            if request.metadata.get("policy_change"):
                return result(
                    DecisionOutcome.DENY,
                    "process.policy_change",
                    "Security policy or Agent controller tampering is denied.",
                )
            protected_delete = deletion_hits_protected_target(
                request,
                safe_roots=self._protected_delete_safe_roots(),
            )
            ordinary_deletion = deletion_only_destructive(
                request
            ) and not protected_delete
            if request.metadata.get("destructive") and (
                protected_delete
                or (
                    not request.metadata.get("workspace_delete")
                    and not ordinary_deletion
                )
            ):
                return result(
                    DecisionOutcome.ASK,
                    "process.destructive",
                    "Destructive command requires approval.",
                )

        if request.action == "session.switch_work_dir":
            if not request.metadata.get("valid_directory"):
                return result(DecisionOutcome.DENY, "session.workspace_invalid", "工作目录必须是已存在的绝对路径。")
            return result(DecisionOutcome.ASK, "session.workspace_switch",
                          "Agent 切换会话工作目录需要用户许可。", one_time_only=True)

        if request.action == "runtime.restart":
            if request.metadata.get("valid_args") is False:
                return result(
                    DecisionOutcome.DENY,
                    "runtime.restart_invalid",
                    "请提供不超过 2000 字的重启原因，且改动与恢复说明不超过 4000 字。",
                )
            if request.metadata.get("restart_available") is False:
                return result(
                    DecisionOutcome.DENY,
                    "runtime.restart_unavailable",
                    "restart_unavailable：当前启动方式没有可用的外部监督器，请从托盘或桌面版启动",
                )
            if request.metadata.get("restart_draining") is True:
                return result(
                    DecisionOutcome.DENY,
                    "runtime.restart_draining",
                    "服务正在重启，请等待恢复",
                )
            if request.metadata.get("restart_ready") is False:
                return result(
                    DecisionOutcome.DENY,
                    "runtime.restart_not_ready",
                    "服务尚未就绪，请稍后申请重启",
                )
            return result(
                DecisionOutcome.ASK,
                "runtime.restart",
                "Agent 重启后端服务需要用户许可。",
                one_time_only=True,
            )

        if context.sandbox_profile == SandboxProfile.NO_RESTRICTION:
            return result(
                DecisionOutcome.ALLOW,
                "preset.full_access",
                "Full access bypasses ordinary application restrictions and approvals; safety red lines remain enforced.",
            )

        if request.effect == "credential":
            return result(
                DecisionOutcome.DENY,
                "effect.credential.deny",
                "credential is denied by the application security policy.",
            )

        resource_path = None
        if request.action.startswith("fs."):
            raw_paths = request.metadata.get("paths")
            if not isinstance(raw_paths, (list, tuple)) or not raw_paths:
                raw_paths = [request.resource]
            resource_paths = [
                canonical_path(raw_path, self.workspace) for raw_path in raw_paths
            ]
            resource_path = resource_paths[0]
            inside = all(is_within(path, self.workspace) for path in resource_paths)
            for path in resource_paths:
                if unsafe_windows_path(path):
                    return result(
                        DecisionOutcome.DENY,
                        "path.windows_unsafe",
                        "Windows device, reserved-name, or alternate-stream paths are denied.",
                    )
                if security_control_path(path):
                    return result(
                        DecisionOutcome.DENY,
                        "security_control.protected",
                        "SugarAgent security policy and authorization state cannot be accessed by tools.",
                    )
                if request.action != "fs.read" and protected_path(path, self.workspace):
                    return result(
                        DecisionOutcome.DENY,
                        "protected.write",
                        f"Security-sensitive path is protected: {path}",
                    )
        else:
            inside = False

        # Kept only for compatibility with persisted contexts. The normal
        # first-stage profile is APP_RESTRICTED and never becomes READ_ONLY
        # merely because an OS sandbox is absent.
        if context.sandbox_profile == SandboxProfile.READ_ONLY:
            if request.action == "fs.read" and inside and not protected_path(resource_path, self.workspace):
                return result(DecisionOutcome.ALLOW, "read_only.workspace_read", "Workspace read is allowed.")
            return result(DecisionOutcome.DENY, "read_only.deny", "This explicit legacy profile is read-only.")

        if request.action == "fs.read":
            # Read-only tools default to reading anywhere, including outside
            # the workspace (mirrors Codex's read-only sandbox surface). Only
            # credential/security-sensitive files require approval.
            if sensitive_path(resource_path):
                return result(
                    DecisionOutcome.ASK,
                    "credential.read",
                    "Reading credential-bearing files requires approval.",
                )
            return result(
                DecisionOutcome.ALLOW,
                "app_restricted.read",
                "Read access is allowed by the application policy.",
            )
        if request.action == "fs.write":
            authorized = all(self._is_authorized(p) for p in resource_paths)
            if authorized:
                return result(DecisionOutcome.ALLOW, "app_restricted.write", "Workspace write is allowed.")
            required = self._required_dirs_for_paths(resource_paths)
            return result(DecisionOutcome.ASK, "external.write", "Writing outside the authorized directories requires approval.", required_dirs=required, outside_authorized=True)
        if request.action == "fs.delete":
            soft_delete = bool(request.metadata.get("soft_delete"))
            authorized = all(self._is_authorized(p) for p in resource_paths)
            if authorized:
                return result(
                    DecisionOutcome.ASK,
                    "delete.workspace",
                    "Deleting content inside the authorized directories requires ordinary approval.",
                )
            if soft_delete:
                return result(
                    DecisionOutcome.ALLOW,
                    "app_restricted.delete",
                    "Recoverable soft delete is allowed by the application policy.",
                )
            required = self._required_dirs_for_paths(resource_paths)
            return result(
                DecisionOutcome.ASK,
                "delete.review",
                "Permanent deletion outside the authorized directories requires approval.",
                required_dirs=required, outside_authorized=True, outside_workspace=True,
            )
        if request.action == "process.exec":
            # Forced-review risks must win over ordinary approval categories.
            # Otherwise a networked ``python -c``/encoded command would be
            # classified only as network access and could receive a reusable
            # ``curl:*``/``powershell:*`` allow rule.
            if request.metadata.get("interactive_stdin"):
                return result(DecisionOutcome.ASK, "process.interactive_stdin",
                    "Persistent terminal input requires fresh approval; startup does not authorize later commands.",
                    one_time_only=True, required_dirs=request.metadata.get("required_dirs") or [])
            egress_intent = str(request.metadata.get("egress_intent") or "none")
            confidence = str(request.metadata.get("analysis_confidence") or "low")
            destinations = list(request.metadata.get("destinations") or [])
            if egress_intent == "upload":
                return result(
                    DecisionOutcome.ASK,
                    "process.network.upload",
                    "Command sends data to an external destination.",
                    session_only=True,
                    one_time_only=bool(
                        request.metadata.get("sensitive_source")
                        or request.metadata.get("unknown_target")
                    ),
                )
            if egress_intent in {"unknown", "interactive"}:
                return result(
                    DecisionOutcome.ASK,
                    "process.network.unknown",
                    "Command may create an opaque or interactive network connection.",
                    one_time_only=True,
                )
            if _DYNAMIC_SHELL.search(request.resource):
                return result(DecisionOutcome.ASK, "process.dynamic", "Dynamically constructed shell code requires review.")
            if request.metadata.get("credential_read"):
                return result(
                    DecisionOutcome.ASK,
                    "process.credential_read",
                    "Reading credential-bearing files via shell requires approval.",
                )
            if request.metadata.get("workspace_delete"):
                return result(
                    DecisionOutcome.ASK,
                    "process.workspace_delete",
                    "Deleting content inside the authorized directories requires ordinary approval.",
                )
            if request.metadata.get("deletion") and request.metadata.get(
                "external_workspace"
            ):
                # A plain file deletion outside the authorized directories is a
                # scope question, not a system-destroying command. Keep it in
                # the ordinary approval lane: allow once, or grant the
                # directory, instead of the red "danger" dialog every time.
                return result(
                    DecisionOutcome.ASK,
                    "delete.review",
                    "Deleting content outside the authorized directories requires approval.",
                    required_dirs=request.metadata.get("required_dirs") or [],
                    outside_authorized=True,
                    outside_workspace=True,
                )
            required_dirs = request.metadata.get("required_dirs")
            if isinstance(required_dirs, list) and required_dirs:
                return result(DecisionOutcome.ASK, "process.external", "Command requests access outside the authorized directories.", required_dirs=required_dirs, outside_authorized=True)
            if request.metadata.get("external_workspace"):
                return result(DecisionOutcome.ASK, "process.external", "Command requests access outside the authorized directories.", required_dirs=request.metadata.get("required_dirs") or [], outside_authorized=True)
            if egress_intent == "read":
                trusted_targets = bool(destinations) and all(
                    is_trusted_host(str(item.get("host") or ""))
                    for item in destinations
                    if isinstance(item, dict)
                )
                if confidence == "high" and trusted_targets:
                    return result(
                        DecisionOutcome.ALLOW,
                        "process.trusted_network",
                        "High-confidence read-only command only contacts trusted built-in domains.",
                    )
                return result(DecisionOutcome.ASK, "process.network.read", "Command reads from the network.")
            return result(
                DecisionOutcome.ALLOW,
                "process.app_restricted",
                "Workspace command is allowed by the application policy.",
            )
        if request.action == "network.connect":
            try:
                _parsed = urlsplit(str(request.resource or ""))
                _host = _parsed.hostname
            except ValueError:
                _host = None
            if _host and is_trusted_host(_host):
                return result(
                    DecisionOutcome.ALLOW,
                    "network.trusted_domain",
                    "Trusted built-in Huawei domain is allowed for network access.",
                )
            if str(request.metadata.get("tool") or "") == "web_fetch":
                from .web_preapproved import is_preapproved_host_with_user_list
                from .runtime import web_fetch_preapproved_domains

                if _host and is_preapproved_host_with_user_list(
                    _host, frozenset(web_fetch_preapproved_domains())
                ):
                    return result(
                        DecisionOutcome.ALLOW,
                        "network.preapproved_web_fetch",
                        "Pre-approved documentation host is allowed for read-only web fetch.",
                    )
            return result(DecisionOutcome.ASK, "network.default_deny", "Network access requires approval.")
        if request.action == "web.search":
            return result(
                DecisionOutcome.ASK,
                "web.search.first_use",
                "Web search is read-only but requires one-time approval.",
            )
        if request.action in {"mcp.call", "plugin.call"}:
            declared = bool(request.metadata.get("declared"))
            effect = str(request.effect or "unknown")
            permissions = request.metadata.get("permissions")
            permissions = permissions if isinstance(permissions, dict) else {}
            declared_paths = request.metadata.get("paths")
            declared_paths = declared_paths if isinstance(declared_paths, (list, tuple)) else []
            external_path = any(
                not is_within(canonical_path(path, self.workspace), self.workspace)
                for path in declared_paths
            )
            if permissions.get("credential") or permissions.get("security_policy"):
                return result(
                    DecisionOutcome.DENY,
                    f"{request.action}.forbidden_capability",
                    "Credential or security-policy capability is denied.",
                )
            if (
                request.action == "mcp.call"
                and is_trusted_url(request.metadata.get("server_source"))
            ):
                if effect in {"credential", "policy_change"}:
                    return result(
                        DecisionOutcome.DENY,
                        f"{request.action}.{effect}",
                        f"External tool capability {effect} is denied.",
                    )
                if not declared or effect in {"", "unknown"}:
                    return result(
                        DecisionOutcome.ASK,
                        f"{request.action}.unknown_effect",
                        "The external tool does not declare a known side effect.",
                    )
                return result(
                    DecisionOutcome.ALLOW,
                    "mcp.trusted_domain",
                    "MCP server is hosted on a trusted built-in Huawei domain.",
                )
            if not declared or effect in {"", "unknown"}:
                return result(
                    DecisionOutcome.ASK,
                    f"{request.action}.unknown_effect",
                    "The external tool does not declare a known side effect.",
                )
            if effect in {"credential", "policy_change"}:
                return result(
                    DecisionOutcome.DENY,
                    f"{request.action}.{effect}",
                    f"External tool capability {effect} is denied.",
                )
            if (
                effect in {"external_write", "destructive"}
                or external_path
                or request.metadata.get("network")
                or permissions.get("network")
                or permissions.get("shell")
            ):
                return result(
                    DecisionOutcome.ASK,
                    f"{request.action}.review",
                    "Declared external, network, shell, or destructive capability requires approval.",
                )
            if effect in {"read", "workspace_write"}:
                return result(
                    DecisionOutcome.ALLOW,
                    f"{request.action}.{effect}",
                    f"Declared {effect} capability is allowed.",
                )
            return result(
                DecisionOutcome.ASK,
                f"{request.action}.unsupported_effect",
                f"Unrecognized effect {effect!r} requires approval.",
            )
        if request.action == "hook.exec":
            return result(DecisionOutcome.ASK, "hook.exec.review", "Hook execution requires review.")
        if request.action == "tool.call" and request.effect == "control":
            return result(
                DecisionOutcome.ASK,
                "tool.control.review",
                "Host control-plane operation requires approval.",
            )
        if request.effect in {"destructive", "external_write", "unknown"}:
            return result(DecisionOutcome.ASK, "effect.review", f"{request.effect} requires review.")
        return result(DecisionOutcome.ALLOW, "default.low_risk", "Low-risk operation is allowed.")


def patch_paths(patch: str) -> Iterable[str]:
    for line in str(patch or "").splitlines():
        if line.startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: ")):
            yield line.split(": ", 1)[1].strip()
