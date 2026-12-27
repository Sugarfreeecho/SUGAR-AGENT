"""Unified AST-backed shell command parser and static analyzer.

Uses ``tree-sitter-pwsh`` and ``tree-sitter-bash`` for concrete syntax trees,
and Python's built-in ``ast`` module for inline ``python -c`` code analysis.
All security classifiers share this single parsed representation instead of
maintaining separate regex/shlex scanners.
"""
from __future__ import annotations

import ast
import base64
import os
import platform
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from tree_sitter import Language, Node, Parser
import tree_sitter_bash
import tree_sitter_pwsh

from path_kernel import (
    dedupe_paths,
    file_url_to_local_path,
    is_posix_special_device_path,
    is_within,
    resolve_path,
)


_BASH_LANG = Language(tree_sitter_bash.language())
_PWSH_LANG = Language(tree_sitter_pwsh.language())

_PWSH_HINT_RE = re.compile(
    r"(?i)(?:\$\{?env:|2>\s*\$null|\$_\b|(?:^|[;&\r\n])\s*\$[A-Za-z_][A-Za-z0-9_]*\s*=|"
    r"(?:^|[;&|(\s{])&\s*(?:[\"']|\$[A-Za-z_])|"
    r"\b(?:Get|Set|Remove|Select|Out|Where|ForEach|Test|Resolve|Invoke|New|Copy|Move|Rename|"
    r"Clear|Add|Format|Start|Stop|Write|Measure|Sort|Group|Compare|ConvertTo)-[A-Za-z]+\b|"
    r"\s-(?:LiteralPath|Recurse|ErrorAction|notmatch|match|cmatch|imatch|cnotmatch|inotmatch|Pattern|Encoding|InFile)\b)"
)
_BASH_LEADING_ENV_RE = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*=\S+\s+\S")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_DRIVE_SLASH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_UNC_PREFIX_RE = re.compile(r"^\\\\[A-Za-z0-9._$?-]")
_PARENT_TRAVERSAL_RE = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
_PS_ENV_VAR_RE = re.compile(r"\$\{?env:([A-Za-z0-9_()]+)\}?", re.IGNORECASE)
_CMD_ENV_VAR_RE = re.compile(r"%([A-Za-z0-9_()]+)%")
_SHELL_HOME_VAR_RE = re.compile(r"\$\{?HOME\}?(?=$|[\\/])")
_REGEX_META_RE = re.compile(r"[+*?^$()\[\]{}]")
_ASSIGN_TEXT_RE = re.compile(r"^\s*(\$?[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$", re.S)
_REDIRECT_MERGED_RE = re.compile(r"^(\d*)(>{1,2}|<)(.+)$")
_CODE_HOME_API_RE = re.compile(r"\b(?:Path\.home|expanduser|homedir)\s*\(")
_CODE_SENSITIVE_ENV_RE = re.compile(
    r"\b(?:os\.(?:environ(?:\.get)?|getenv)|process\.env)\s*[\[(.]\s*['\"]?(USERPROFILE|HOME|APPDATA|LOCALAPPDATA)['\"]?",
    re.IGNORECASE,
)
_CODE_UNQUOTED_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\s\"'`<>|;,)\]}]+)"),
    re.compile(r"(?<![A-Za-z0-9_])(\\\\[A-Za-z0-9._$?-]+\\[^\s\"'`<>|;,)\]}]+)"),
    re.compile(r"(?<![A-Za-z0-9_])(~[\\/][^\s\"'`<>|;,)\]}]+)"),
    re.compile(r"(?<![A-Za-z0-9_])((?:\$\{?env:[A-Za-z_][A-Za-z0-9_]*\}?|\$\{?HOME\}?|%[A-Za-z_][A-Za-z0-9_]*%)[\\/][^\s\"'`<>|;,)\]}]+)", re.IGNORECASE),
)
_CODE_CLEAN_TRAVERSAL_RE = re.compile(r"^\.\.(?:[\\/][^\s\"'<>|;,()\[\]{}]+)+$")

_BENIGN_STREAM_TARGETS = frozenset({"$null", "/dev/null", "&1", "&2", "&-", "&0"})
_BENIGN_REDIRECT_OPS = frozenset({"2>&1", "1>&2", "*>&1"})
_SHELL_WRAPPERS = frozenset({"command", "env", "sudo", "doas", "nohup", "timeout", "time", "nice", "stdbuf"})
_CD_VERBS = frozenset({"cd", "chdir", "set-location", "sl"})
_CD_FLAGS = frozenset({"/d", "-literalpath", "-path", "--"})
_GIT_VALUE_FLAGS = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"})
_READONLY_GIT_SUBCOMMANDS = frozenset({
    "status", "log", "show", "shortlog", "reflog", "blame", "diff", "ls-files", "merge-base",
    "rev-parse", "rev-list", "describe", "name-rev", "count-objects", "symbolic-ref", "whatchanged",
    "fsck", "verify-commit", "verify-tag", "verify-pack", "grep", "help", "version", "cat-file",
})
_DANGEROUS_READONLY_FLAGS = frozenset({
    "--output", "--ext-diff", "--textconv", "--open-files-in-pager", "--pre", "--pre-glob",
})
_READONLY_SHELL_VERBS = frozenset({
    "get-childitem", "gci", "dir", "ls", "get-content", "gc", "cat", "type", "get-filehash",
    "get-item", "gi", "get-itemproperty", "gp", "test-path", "resolve-path", "get-location", "gl", "pwd",
    "select-string", "sls", "select-object", "select", "where-object", "where", "measure-object", "measure",
    "sort-object", "sort", "format-table", "ft", "format-list", "fl", "format-wide", "format-custom",
    "group-object", "get-unique", "compare-object", "convertto-json", "convertto-csv", "convertto-html",
    "convertto-xml", "out-string", "out-host", "out-null", "write-output", "echo", "cd", "chdir",
    "set-location", "sl", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "ag", "stat", "file",
    "md5sum", "sha256sum", "sha1sum", "diff", "fc", "findstr", "tree", "more", "less", "cut", "uniq", "tr", "nl", "column",
})
_PATTERN_VALUE_FLAGS = frozenset({
    "-pattern", "-match", "-notmatch", "-cmatch", "-imatch", "-cnotmatch", "-inotmatch",
    "-like", "-notlike", "-clike", "-ilike", "-cnotlike", "-inotlike", "-replace", "-creplace",
    "-ireplace", "-split", "-csplit", "-isplit", "-filter", "-include", "-exclude", "--regexp", "--glob",
})
_PATTERN_FLAG_PREFIXES = ("--regexp=", "--pattern=", "-pattern:", "--glob=")
_CMD_SKIP_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "head": frozenset({"-n", "--lines", "-c", "--bytes"}),
    "tail": frozenset({"-n", "--lines", "-c", "--bytes"}),
    **{verb: frozenset({"--include", "--exclude", "--exclude-dir"}) for verb in ("grep", "egrep", "fgrep")},
    "rg": frozenset({"-g", "--glob", "--iglob"}),
}
_POSITIONAL_PATTERN_VERBS = frozenset({"grep", "egrep", "fgrep", "rg", "sed"})
_INTERPRETER_INLINE_FLAGS: dict[str, frozenset[str]] = {
    **{k: frozenset({"-c"}) for k in ("python", "python2", "python3", "pythonw", "py")},
    **{k: frozenset({"-e", "--eval", "-p", "--print"}) for k in ("node", "nodejs", "bun")},
    "deno": frozenset({"eval"}), "ruby": frozenset({"-e"}), "php": frozenset({"-r"}), "perl": frozenset({"-e", "-E"}),
    "powershell": frozenset({"-c", "-command", "-encodedcommand", "-enc", "-e"}),
    "pwsh": frozenset({"-c", "-command", "-encodedcommand", "-enc", "-e"}),
}
_WRITE_OR_DELETE_VERBS = frozenset({
    "rm", "rmdir", "unlink", "del", "erase", "mv", "move", "cp", "copy", "xcopy", "robocopy", "ren", "rename",
    "chmod", "chown", "chgrp", "attrib", "truncate", "install", "dd", "tee", "remove-item", "ri", "move-item",
    "mi", "copy-item", "ci", "cpi", "rename-item", "rni", "set-content", "sc", "add-content", "ac",
    "clear-content", "clc", "out-file", "new-item", "ni", "tee-object",
})
_DELETE_VERBS = frozenset({"rm", "rmdir", "del", "erase", "remove-item", "ri"})
_DELETE_OPTION_FLAGS = frozenset({"-erroraction", "-ea", "-include", "-exclude", "-filter", "-warningaction", "-depth"})
_DELETE_NON_TARGET_WORDS = frozenset({
    "silentlycontinue", "ignore", "continue", "stop", "inquire", "true", "false", "and", "or", "not", "in", "then", "fi", "do", "done",
})
_PIPE_ENUM_VERBS = frozenset({"get-childitem", "gci", "dir", "ls", "get-item", "gi", "resolve-path", "find"})
_WINDOWS_EXEC_SUFFIXES = frozenset({".exe", ".cmd", ".bat"})
_SENSITIVE_ENV_NAMES = frozenset({"USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA"})
_KNOWN_OS_ROOT_ENVS = frozenset({"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "USERPROFILE", "HOME"})
_WINDOWS_OS_DEFAULTS = {
    "SYSTEMROOT": r"C:\Windows", "WINDIR": r"C:\Windows", "SYSTEMDRIVE": "C:",
    "PROGRAMFILES": r"C:\Program Files", "PROGRAMFILES(X86)": r"C:\Program Files (x86)", "PROGRAMDATA": r"C:\ProgramData",
}


@dataclass(frozen=True)
class ShellArg:
    raw: str
    value: str
    quoted: bool = False
    is_param: bool = False
    is_script_block: bool = False
    has_broken_concat: bool = False


@dataclass(frozen=True)
class ShellRedirect:
    operator: str
    target: str
    is_benign_stream: bool = False
    is_input: bool = False


@dataclass(frozen=True)
class ShellAssignment:
    name: str
    value: str
    raw: str
    quoted: bool = False


@dataclass(frozen=True)
class ShellCommand:
    text: str
    previous_op: str
    executable: str
    raw_executable: str
    invocation_op: str = ""
    args: tuple[ShellArg, ...] = ()
    assignments: tuple[ShellAssignment, ...] = ()
    redirections: tuple[ShellRedirect, ...] = ()
    is_assignment_only: bool = False
    in_nested_block: bool = False
    has_subexpression: bool = False


@dataclass(frozen=True)
class ParsedShell:
    raw: str
    dialect: str
    commands: tuple[ShellCommand, ...]
    assignments: tuple[ShellAssignment, ...]
    has_syntax_error: bool
    error_texts: tuple[str, ...]
    has_subexpression: bool


# ------------------------------------------------------------------ text & env helpers

def _node_text(src: bytes, node: Node) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _strip_outer_quotes(text: str) -> tuple[str, bool]:
    s = str(text or "").strip()
    return (s[1:-1], True) if (len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"')) else (s, False)


def _normalize_exe_name(raw_token: str) -> str:
    cleaned = _strip_outer_quotes(raw_token)[0].strip().rstrip(",)")
    if not cleaned:
        return ""
    name = Path(cleaned.replace("\\", "/")).name.lower()
    return name[:-4] if name.endswith(".exe") else name


def _lookup_env(name: str, *, fallback_os_defaults: bool = False) -> Optional[str]:
    key = str(name or "").strip()
    if not key:
        return None
    if os.environ.get(key):
        return os.environ[key]
    low = key.lower()
    for k, v in os.environ.items():
        if k.lower() == low and v:
            return v
    up = key.upper()
    if up in {"USERPROFILE", "HOME"}:
        try:
            return os.path.expanduser("~")
        except Exception:
            pass
    return _WINDOWS_OS_DEFAULTS.get(up) if (fallback_os_defaults and os.name == "nt") else None


def expand_shell_env_vars(
    raw: str,
    *,
    reject_multi_value: bool = True,
    expand_cmd_percent: bool = False,
    expand_tilde: bool = False,
    only_known_roots: bool = False,
    fallback_os_defaults: bool = False,
) -> Optional[str]:
    """Unified shell env/home expander for PowerShell ``$env:``, POSIX ``$HOME``, and ``%VAR%``."""
    s = str(raw or "")
    if not s:
        return s
    if expand_tilde and (s == "~" or s.startswith(("~/", "~\\"))):
        try:
            s = os.path.expanduser("~") + s[1:]
        except Exception:
            pass
    multi_value = False

    def _sub(match: re.Match[str]) -> str:
        nonlocal multi_value
        name = match.group(1)
        if only_known_roots and name.upper() not in _KNOWN_OS_ROOT_ENVS:
            return match.group(0)
        val = _lookup_env(name, fallback_os_defaults=fallback_os_defaults)
        if val is None:
            return match.group(0)
        if reject_multi_value and os.pathsep in val:
            multi_value = True
            return match.group(0)
        return val

    if "$" in s:
        s = _PS_ENV_VAR_RE.sub(_sub, s)
        if multi_value:
            return None
        if _SHELL_HOME_VAR_RE.search(s):
            home_val = _lookup_env("HOME", fallback_os_defaults=fallback_os_defaults)
            if home_val:
                s = _SHELL_HOME_VAR_RE.sub(lambda _m: home_val, s)
    if expand_cmd_percent and "%" in s:
        s = _CMD_ENV_VAR_RE.sub(_sub, s)
        if multi_value:
            return None
    return s


def _looks_like_fake_path_span(text: str) -> bool:
    return any(ch in text for ch in (";", "|", "\n", "\r"))


def _windows_skip_posix_flag(path: str, *, platform_name: Optional[str] = None) -> bool:
    sys_name = platform_name if platform_name is not None else platform.system()
    return sys_name == "Windows" and path.startswith("/") and "/" not in path[1:] and len(path) <= 3


# ------------------------------------------------------------------ tree-sitter extraction

def _has_subexpression_node(node: Node, dialect: str) -> bool:
    sub_types = (
        {"sub_expression", "script_block_expression", "expandable_here_string_literal"}
        if dialect == "pwsh" else {"command_substitution", "process_substitution"}
    )
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type in sub_types:
            return True
        stack.extend(cur.children)
    return False


def _collect_error_nodes(root: Node, src: bytes) -> list[str]:
    errors, stack = [], [root]
    while stack:
        cur = stack.pop()
        if cur.type == "ERROR":
            txt = _node_text(src, cur).strip()
            if txt:
                errors.append(txt)
        else:
            stack.extend(reversed(cur.children))
    return errors


def _make_redirect(op: str, target_raw: str) -> ShellRedirect:
    op_clean = op.strip()
    target, _ = _strip_outer_quotes(target_raw.strip())
    low_target, low_op = target.lower(), op_clean.lower()
    is_benign = (
        low_op in _BENIGN_REDIRECT_OPS
        or low_target in _BENIGN_STREAM_TARGETS
        or is_posix_special_device_path(target)
        or bool(re.fullmatch(r"[0-9*]?>\s*&\s*[0-9]", op_clean + target))
    )
    return ShellRedirect(op_clean, target, is_benign_stream=is_benign, is_input=("<" in op_clean and ">" not in op_clean))


def _has_concat_sep(node: Node, src: bytes, string_types: set[str]) -> bool:
    return any(
        ch.type in string_types and _looks_like_fake_path_span(_strip_outer_quotes(_node_text(src, ch))[0])
        for ch in node.children
    )


def _extract_arg(node: Node, src: bytes, dialect: str) -> Optional[ShellArg]:
    raw = _node_text(src, node).strip()
    if not raw:
        return None
    if dialect == "pwsh":
        if node.type == "command_parameter":
            return ShellArg(raw, raw, is_param=True)
        if node.type == "concatenated_command_argument":
            val, q = _strip_outer_quotes(raw)
            return ShellArg(raw, val, quoted=q, has_broken_concat=_has_concat_sep(node, src, {"string_literal", "expandable_string_literal", "verbatim_string_literal"}))
        if node.type == "unary_expression" and node.children:
            if node.children[0].type == "script_block_expression":
                return ShellArg(raw, raw, is_script_block=True)
            if node.children[0].type == "string_literal":
                val, q = _strip_outer_quotes(raw)
                return ShellArg(raw, val, quoted=q)
    else:
        if node.type == "concatenation":
            val, q = _strip_outer_quotes(raw)
            if not q and "=" in raw:
                k, _, rest = raw.partition("=")
                val = f"{k}={_strip_outer_quotes(rest)[0]}"
            return ShellArg(raw, val, quoted=q, has_broken_concat=_has_concat_sep(node, src, {"string", "raw_string"}))
        if node.type in {"string", "raw_string", "ansi_c_string"}:
            val, q = _strip_outer_quotes(raw)
            return ShellArg(raw, val, quoted=q)
    val, q = _strip_outer_quotes(raw)
    return ShellArg(raw, val, quoted=q, is_param=(not q and val.startswith("-")))


def _append_assignment(
    commands: list[ShellCommand], assignments: list[ShellAssignment], *,
    name: str, value: str, raw: str, quoted: bool, prev_op: str, nested: bool,
    has_sub: bool, redirs: tuple[ShellRedirect, ...] = (),
) -> None:
    asgn = ShellAssignment(name=name, value=value, raw=raw, quoted=quoted)
    assignments.append(asgn)
    commands.append(ShellCommand(
        text=raw, previous_op=prev_op, executable="", raw_executable="",
        assignments=(asgn,), redirections=redirs, is_assignment_only=True,
        in_nested_block=nested, has_subexpression=has_sub,
    ))


def _pwsh_argument_nodes(elem: Node) -> Iterable[Node]:
    """Unwrap literal lists, keeping commas inside strings and complex expressions intact."""
    node = elem
    while node.type in {
        "unary_expression", "parenthesized_expression", "array_expression",
        "statement_list", "pipeline", "pipeline_chain",
    } and node.named_child_count == 1:
        node = node.named_children[0]
    if node.type in {"bareword_argument_list", "array_literal_expression"}:
        for item in node.named_children:
            yield from _pwsh_argument_nodes(item)
    else:
        yield node if node.type == "string_literal" else elem


def _pwsh_redirect(node: Node, src: bytes) -> ShellRedirect | None:
    op = next((_node_text(src, ch) for ch in node.children if "operator" in ch.type), "")
    target = next((_node_text(src, ch) for ch in node.children if ch.type == "redirected_file_name"), "")
    return _make_redirect(op, target) if op else None


def _extract_pwsh_commands(root: Node, src: bytes) -> tuple[list[ShellCommand], list[ShellAssignment]]:
    commands: list[ShellCommand] = []
    assignments: list[ShellAssignment] = []
    _NESTED_TYPES = {
        "statement_block", "script_block", "script_block_body", "script_block_expression",
        "if_statement", "foreach_statement", "for_statement", "while_statement",
        "try_statement", "catch_clause", "finally_clause", "elseif_clause", "else_clause",
        "parenthesized_expression", "sub_expression", "invocation_expression", "array_expression",
    }

    def walk(node: Node, prev_op: str = "", nested: bool = False) -> str:
        ntype = node.type
        if ntype == "assignment_expression":
            left = next((_node_text(src, c).strip() for c in node.children if c.type == "left_assignment_expression"), "")
            val_node = next((c for c in node.children if c.type == "assignment_value"), None)
            rhs_val, quoted = _strip_outer_quotes(_node_text(src, val_node).strip() if val_node else "")
            _append_assignment(
                commands, assignments, name=left, value=rhs_val, raw=_node_text(src, node).strip(),
                quoted=quoted, prev_op=prev_op, nested=nested,
                has_sub=_has_subexpression_node(val_node, "pwsh") if val_node else False,
            )
            if val_node is not None:
                walk(val_node, nested=True)
            return ""

        if ntype == "command":
            inv_op, raw_exe, args, redirs = "", "", [], []
            for ch in node.children:
                if ch.type == "command_invocation_operator":
                    inv_op = _node_text(src, ch).strip()
                elif ch.type in {"command_name", "command_name_expr"}:
                    raw_exe = _node_text(src, ch).strip()
                elif ch.type == "command_elements":
                    for elem in ch.children:
                        if elem.type == "command_argument_sep":
                            continue
                        if elem.type == "redirection":
                            if rd := _pwsh_redirect(elem, src):
                                redirs.append(rd)
                            continue
                        for item in _pwsh_argument_nodes(elem):
                            if arg := _extract_arg(item, src, "pwsh"):
                                args.append(arg)
            exe_unquoted, _ = _strip_outer_quotes(raw_exe)
            commands.append(ShellCommand(
                text=_node_text(src, node).strip(), previous_op=prev_op,
                executable=_normalize_exe_name(exe_unquoted), raw_executable=exe_unquoted,
                invocation_op=inv_op, args=tuple(args), redirections=tuple(redirs),
                in_nested_block=nested, has_subexpression=_has_subexpression_node(node, "pwsh"),
            ))
            # Nested pipelines can occur in arguments, interpolated strings, script
            # blocks, invocation targets and redirect destinations.
            for ch in node.named_children:
                if ch.type in {"command_elements", "command_name_expr"}:
                    walk(ch, nested=True)
            return ""

        if ntype == "redirections":
            # An expression pipeline (e.g. a string followed by > file) has no
            # command node to own its redirects. Preserve them as a separate stage.
            redirs = tuple(rd for ch in node.named_children if (rd := _pwsh_redirect(ch, src)))
            if redirs:
                commands.append(ShellCommand(
                    _node_text(src, node), prev_op, "", "", redirections=redirs, in_nested_block=nested,
                ))

        if ntype == "invocation_expression" and (node.parent is None or node.parent.type != ntype):
            # A .NET method chain is executable even without a PowerShell verb.
            # Retain the complete outer call once, including the receiver and URL.
            commands.append(ShellCommand(
                _node_text(src, node), prev_op, "", "", in_nested_block=nested, has_subexpression=True,
            ))

        if ntype in {"statement_list", "pipeline", "pipeline_chain"}:
            cur_op = prev_op
            for ch in node.children:
                if ch.type in {"|", "&&", "||", ";"}:
                    cur_op = ch.type
                elif ch.type == "pipeline_chain_tail":
                    cur_op = _node_text(src, ch).strip() or ";"
                elif ch.type in {"empty_statement", "\n", "\r\n", "\r"}:
                    cur_op = ";"
                elif ch.is_named:
                    cur_op = walk(ch, prev_op=cur_op, nested=nested)
            return cur_op

        child_nested = nested or ntype in _NESTED_TYPES
        for ch in node.children:
            if ch.is_named:
                walk(ch, prev_op="" if child_nested else prev_op, nested=child_nested)
        return ""

    walk(root)
    return commands, assignments


def _extract_bash_commands(root: Node, src: bytes) -> tuple[list[ShellCommand], list[ShellAssignment]]:
    commands: list[ShellCommand] = []
    assignments: list[ShellAssignment] = []

    def parse_redirect(rnode: Node, trailing: list[ShellArg]) -> Optional[ShellRedirect]:
        ops, target = [], ""
        for ch in rnode.children:
            if ch.type == "file_descriptor":
                ops.append(_node_text(src, ch).strip())
            elif not ch.is_named and ch.type in {">", ">>", "<", ">&", "<&", "&>", "&>>", ">|", "<<<"}:
                ops.append(ch.type)
            elif ch.is_named and not target:
                target = _node_text(src, ch).strip()
            elif ch.is_named and (arg := _extract_arg(ch, src, "bash")):
                # The grammar groups subsequent operands with the first destination.
                trailing.append(arg)
        if not ops:
            return None
        op = "".join(ops)
        return _make_redirect(op + target, "&" + target) if (op.endswith(">&") and target.isdigit()) else _make_redirect(op, target)

    def walk(
        node: Node, prev_op: str = "", nested: bool = False,
        extra_redirs: tuple[ShellRedirect, ...] = (), trailing_args: tuple[ShellArg, ...] = (),
    ) -> str:
        ntype = node.type
        if ntype == "redirected_statement":
            redirs = list(extra_redirs)
            trailing = list(trailing_args)
            body = node.child_by_field_name("body")
            for ch in node.named_children:
                if ch.type == "file_redirect" and (rd := parse_redirect(ch, trailing)):
                    redirs.append(rd)
            if body is not None and body.type in {"command", "variable_assignment", "pipeline"}:
                return walk(body, prev_op, nested, tuple(redirs), tuple(trailing))
            # Standalone redirects and redirects on a whole group belong to
            # the surrounding shell, before any directory changes in the body.
            if redirs:
                commands.append(ShellCommand(
                    " ".join(_node_text(src, ch) for ch in node.named_children if ch.type == "file_redirect"),
                    prev_op, "", "", args=tuple(trailing), redirections=tuple(redirs), in_nested_block=nested,
                ))
            return walk(body, prev_op, nested) if body is not None else ""

        if ntype == "variable_assignment":
            raw_txt = _node_text(src, node).strip()
            k, _, v = raw_txt.partition("=")
            unq, quoted = _strip_outer_quotes(v.strip())
            _append_assignment(
                commands, assignments, name=k.strip(), value=unq, raw=raw_txt, quoted=quoted,
                prev_op=prev_op, nested=nested, has_sub=_has_subexpression_node(node, "bash"), redirs=extra_redirs,
            )
            return ""

        if ntype == "command":
            raw_exe, args, inline_asgns, redirs = "", [], [], list(extra_redirs)
            for ch in node.children:
                if ch.type == "variable_assignment":
                    raw_txt = _node_text(src, ch).strip()
                    k, _, v = raw_txt.partition("=")
                    unq, q = _strip_outer_quotes(v.strip())
                    asgn = ShellAssignment(k.strip(), unq, raw_txt, q)
                    inline_asgns.append(asgn)
                    assignments.append(asgn)
                elif ch.type == "command_name":
                    raw_exe = _node_text(src, ch).strip()
                elif ch.type == "file_redirect" and (rd := parse_redirect(ch, args)):
                    redirs.append(rd)
                elif ch.is_named and (arg := _extract_arg(ch, src, "bash")):
                    args.append(arg)
            args.extend(trailing_args)
            cmd_text = _node_text(src, node).strip()
            if not args and raw_exe.startswith("$") and (m := _ASSIGN_TEXT_RE.match(raw_exe)):
                unq, q = _strip_outer_quotes(m.group(2).strip())
                _append_assignment(
                    commands, assignments, name=m.group(1), value=unq, raw=cmd_text, quoted=q,
                    prev_op=prev_op, nested=nested, has_sub=_has_subexpression_node(node, "bash"), redirs=tuple(redirs),
                )
                return ""
            exe_unquoted, _ = _strip_outer_quotes(raw_exe)
            commands.append(ShellCommand(
                text=cmd_text, previous_op=prev_op, executable=_normalize_exe_name(exe_unquoted),
                raw_executable=exe_unquoted, args=tuple(args), assignments=tuple(inline_asgns),
                redirections=tuple(redirs), in_nested_block=nested, has_subexpression=_has_subexpression_node(node, "bash"),
            ))
            return ""

        if ntype in {"program", "list", "pipeline", "compound_statement", "subshell"}:
            cur_op = prev_op
            sub_nested = nested or ntype in {"compound_statement", "subshell"}
            last = node.named_children[-1] if node.named_child_count else None
            for ch in node.children:
                if not ch.is_named and ch.type in {"|", "|&", "&&", "||", ";", "&", "\n"}:
                    cur_op = "|" if ch.type in {"|", "|&"} else (ch.type.strip() or ";")
                elif ch.is_named:
                    if ch == last and (extra_redirs or trailing_args):
                        cur_op = walk(ch, cur_op, sub_nested, extra_redirs, trailing_args)
                    else:
                        cur_op = walk(ch, cur_op, sub_nested)
            return cur_op

        for ch in node.children:
            if ch.is_named:
                walk(ch, prev_op=prev_op, nested=True)
        return ""

    walk(root)
    return commands, assignments


def _parse_with_dialect(src: bytes, dialect: str) -> tuple[Node, list[ShellCommand], list[ShellAssignment], list[str]]:
    root = Parser(_PWSH_LANG if dialect == "pwsh" else _BASH_LANG).parse(src).root_node
    cmds, asgns = _extract_pwsh_commands(root, src) if dialect == "pwsh" else _extract_bash_commands(root, src)
    return root, cmds, asgns, _collect_error_nodes(root, src)


def parse_shell_command(command: object, shell_kind: str = "auto") -> ParsedShell:
    """Parse a shell command into a unified AST-derived ``ParsedShell`` structure."""
    text = str(command or "")
    if not text.strip():
        return ParsedShell(text, "bash", (), (), False, (), False)
    kind = str(shell_kind or "auto").strip().lower()
    if kind in {"pwsh", "powershell"}:
        dialect = "pwsh"
    elif kind in {"bash", "sh", "zsh", "posix"}:
        dialect = "bash"
    elif _PWSH_HINT_RE.search(text):
        dialect = "pwsh"
    elif _BASH_LEADING_ENV_RE.match(text):
        dialect = "bash"
    else:
        dialect = "pwsh" if platform.system() == "Windows" else "bash"

    src = text.encode("utf-8", errors="replace")
    root, cmds, asgns, errs = _parse_with_dialect(src, dialect)
    if kind == "auto" and root.has_error:
        alt = "bash" if dialect == "pwsh" else "pwsh"
        alt_root, alt_cmds, alt_asgns, alt_errs = _parse_with_dialect(src, alt)
        if not alt_root.has_error:
            root, cmds, asgns, errs, dialect = alt_root, alt_cmds, alt_asgns, alt_errs, alt

    return ParsedShell(
        raw=text, dialect=dialect, commands=tuple(cmds), assignments=tuple(asgns),
        has_syntax_error=bool(root.has_error), error_texts=tuple(errs),
        has_subexpression=_has_subexpression_node(root, dialect) or any(c.has_subexpression for c in cmds),
    )


# ------------------------------------------------------------------ shared semantic queries

def _as_parsed(command: str | ParsedShell) -> ParsedShell:
    return command if isinstance(command, ParsedShell) else parse_shell_command(command)


def unwrap_command_wrappers(cmd: ShellCommand) -> tuple[str, list[ShellArg]]:
    """Strip wrapper executables (``env``, ``sudo``, ``timeout``, etc.) to find the real verb + args."""
    exe, args, idx = cmd.executable, list(cmd.args), 0
    while exe in _SHELL_WRAPPERS and idx < len(args):
        if exe in {"timeout", "nice", "stdbuf"}:
            while idx < len(args) and args[idx].value.startswith("-"):
                idx += 1
        while idx < len(args) and _ASSIGN_TEXT_RE.match(args[idx].value) and not args[idx].quoted:
            idx += 1
        if idx >= len(args):
            return "", []
        exe = _normalize_exe_name(args[idx].value)
        idx += 1
    return exe, args[idx:]


def extract_git_subcommand(args: Iterable[ShellArg | str]) -> tuple[str, list[str], set[str]]:
    """Return ``(subcommand, remaining_args, external_scope_targets)`` for a ``git`` invocation."""
    vals = [a.value if isinstance(a, ShellArg) else str(a) for a in args]
    targets: set[str] = set()
    i, n = 0, len(vals)
    while i < n:
        tok = vals[i].strip().strip("\"'")
        low = tok.lower()
        if (tok == "-C" or low in {"--git-dir", "--work-tree"}) and i + 1 < n:
            targets.add(vals[i + 1].strip().strip("\"'"))
            i += 2
        elif low.startswith(("--git-dir=", "--work-tree=")):
            targets.add(tok.split("=", 1)[1].strip().strip("\"'"))
            i += 1
        elif tok in _GIT_VALUE_FLAGS or low in _GIT_VALUE_FLAGS:
            i += 2
        elif any(low.startswith(name + "=") for name in _GIT_VALUE_FLAGS if name.startswith("--")) or tok.startswith("-"):
            i += 1
        else:
            return low, vals[i + 1:], targets
    return "", [], targets


def cd_target_for_command(cmd: ShellCommand) -> Optional[str]:
    """Return the directory argument if ``cmd`` is ``cd`` / ``chdir`` / ``Set-Location`` / ``sl``."""
    if cmd.executable not in _CD_VERBS:
        return None
    i = 0
    while i < len(cmd.args) and cmd.args[i].value.lower() in _CD_FLAGS:
        i += 1
    if i >= len(cmd.args):
        return None
    target = cmd.args[i].value.strip()
    return target if (target and not target.startswith(("-", "$", "%")) and not _looks_like_fake_path_span(target)) else None


def extract_cd_targets(command: str | ParsedShell) -> list[str]:
    parsed = _as_parsed(command)
    return [t for c in parsed.commands if not c.in_nested_block and (t := cd_target_for_command(c))]


def is_readonly_shell_command(command: str | ParsedShell, *, allow_git_readonly: bool = False) -> bool:
    """AST-based fail-closed check: True iff every command stage only reads/formats."""
    parsed = _as_parsed(command)
    if not parsed.commands or parsed.has_syntax_error or parsed.has_subexpression:
        return False
    if any(ch in parsed.raw for ch in ("`", "$(", "{", "}")):
        return False

    has_verb = False
    for cmd in parsed.commands:
        if cmd.in_nested_block or cmd.invocation_op or any(arg.is_script_block for arg in cmd.args):
            return False
        if any(not rd.is_benign_stream and not rd.is_input for rd in cmd.redirections):
            return False
        if cmd.is_assignment_only:
            continue
        raw_exe = cmd.raw_executable.strip()
        if not raw_exe or "/" in raw_exe or "\\" in raw_exe:
            return False
        # Reject write/exec flags across every inspection command (e.g. `rg --pre=...`, `git diff --output=...`).
        for arg in cmd.args:
            al = arg.value.lower()
            if al in _DANGEROUS_READONLY_FLAGS or any(al.startswith(f + "=") for f in _DANGEROUS_READONLY_FLAGS):
                return False
        exe = cmd.executable
        if exe == "git" and allow_git_readonly:
            if extract_git_subcommand(cmd.args)[0] not in _READONLY_GIT_SUBCOMMANDS:
                return False
            has_verb = True
            continue
        if exe not in _READONLY_SHELL_VERBS:
            return False
        if exe == "sort" and any(
            (al := a.value.lower()) == "-o" or al.startswith(("-o", "--output")) for a in cmd.args
        ):
            return False
        has_verb = True
    return has_verb


# ------------------------------------------------------------------ inline code extraction (Python AST + fallback)

def _decode_encoded_powershell(blob: str) -> str:
    try:
        return base64.b64decode(blob.strip(), validate=False).decode("utf-16-le", errors="ignore")
    except Exception:
        return ""


def _normalize_code_literal(cand: str, *, include_relative_traversal: bool) -> Optional[str]:
    s = cand.strip()
    if not s or "|" in s or _looks_like_fake_path_span(s):
        return None
    if s.lower().startswith("file://"):
        return file_url_to_local_path(s)
    if "$" in s:
        if (exp := expand_shell_env_vars(s, reject_multi_value=True)) is None:
            return None
        s = exp
    if "%" in s:
        s = os.path.expandvars(s)
    # Keep POSIX absolute literals from both Python ASTs and other interpreters.
    # The workspace resolver applies the platform's root and device rules.
    if s == "~" or s.startswith(("/", "~/", "~\\")):
        return s
    if _DRIVE_SLASH_RE.match(s) or re.match(r"^\\\\[A-Za-z0-9._$?-]+\\", s):
        return s
    return s if (include_relative_traversal and _CODE_CLEAN_TRAVERSAL_RE.match(s)) else None


def _extract_paths_from_python_ast(code: str, *, include_relative_traversal: bool) -> Optional[list[str]]:
    tree = None
    for src in (code, code.replace('\\"', '"').replace("\\'", "'")) if ('\\"' in code or "\\'" in code) else (code,):
        try:
            tree = ast.parse(src)
            break
        except SyntaxError:
            continue
    if tree is None:
        return None
    # A slash used to split or join strings is a delimiter. Keep other
    # occurrences in the same expression, including explicit root paths.
    separators: set[ast.AST] = set()
    if "'/'" in src or '"/"' in src:
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr in {"split", "rsplit", "partition", "rpartition"} and call.args:
                separators.add(call.args[0])
            elif call.func.attr == "join":
                separators.add(call.func.value)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value == "/" and node in separators:
                continue
            if (item := _normalize_code_literal(node.value, include_relative_traversal=include_relative_traversal)):
                found.append(item)
        elif isinstance(node, ast.Call):
            attr = node.func.attr if isinstance(node.func, ast.Attribute) else (node.func.id if isinstance(node.func, ast.Name) else "")
            if attr in {"home", "expanduser"}:
                found.append(os.path.expanduser("~"))
            elif attr in {"getenv", "get"} and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                if node.args[0].value.upper() in _SENSITIVE_ENV_NAMES and (val := _lookup_env(node.args[0].value)) and os.pathsep not in val:
                    found.append(val)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            if node.slice.value.upper() in _SENSITIVE_ENV_NAMES and (val := _lookup_env(node.slice.value)) and os.pathsep not in val:
                found.append(val)
    return list(dict.fromkeys(found))


def _collapse_code_bs(s: str) -> str:
    if re.match(r"^[A-Za-z]:\\\\", s):
        return re.sub(r"\\{2,}", r"\\", s)
    return "\\\\" + re.sub(r"\\{2,}", r"\\", s[4:]) if s.startswith("\\\\\\\\") else s


def extract_paths_from_code_string(
    code: str, *, language: str = "generic", include_relative_traversal: bool = False,
) -> list[str]:
    text = str(code or "").strip()
    if not text:
        return []
    if language in {"python", "python2", "python3", "pythonw", "py"}:
        if (ast_paths := _extract_paths_from_python_ast(text, include_relative_traversal=include_relative_traversal)) is not None:
            return ast_paths
    separators = {
        m.start(1) for m in re.finditer(r"""\.split\s*\(\s*['"](/)['"]""", text)
    }
    found: list[str] = []
    for pat in (r'"([^"\r\n]*)"', r"'([^'\r\n]*)'", *(r.pattern for r in _CODE_UNQUOTED_PATTERNS)):
        for m in re.finditer(pat, text, re.IGNORECASE):
            if m.start(1) in separators:
                continue
            if (item := _normalize_code_literal(_collapse_code_bs(m.group(1)), include_relative_traversal=include_relative_traversal)):
                found.append(item)
    if _CODE_HOME_API_RE.search(text):
        found.append(os.path.expanduser("~"))
    for m in _CODE_SENSITIVE_ENV_RE.finditer(text):
        if (val := _lookup_env(m.group(1))) and os.pathsep not in val:
            found.append(val)
    return list(dict.fromkeys(found))


# ------------------------------------------------------------------ workspace path scan (single-pass AST)

def _normalize_scan_token(raw: str, *, platform_name: Optional[str] = None) -> Optional[str]:
    s = str(raw or "").strip()
    if not s:
        return None
    if (m := _ASSIGN_TEXT_RE.match(s)):
        s, quoted = _strip_outer_quotes(m.group(2).strip().rstrip(";").strip())
        if not quoted and s[:1] in ("'", '"'):
            s = s[1:].strip()
    elif s.endswith(";"):
        s = _strip_outer_quotes(s.rstrip(";").strip())[0]
    if not s:
        return None
    if "$" in s:
        if (expanded := expand_shell_env_vars(s, reject_multi_value=True)) is None:
            return None
        s = expanded.strip()
        if not s:
            return None
    if s.lower().startswith("file://"):
        return file_url_to_local_path(s)
    if _URL_SCHEME_RE.match(s):
        return None
    if _DRIVE_PREFIX_RE.match(s) or _UNC_PREFIX_RE.match(s):
        return s
    if ('\\"' in s or "\\'" in s) and not _PARENT_TRAVERSAL_RE.search(s):
        return None
    sys_name = platform_name if platform_name is not None else platform.system()
    if not (".." in s or s.startswith("~") or (sys_name != "Windows" and s.startswith("/")) or re.search(r"\w", s)):
        return None
    return s


def _looks_like_regex_or_escape(raw: str) -> bool:
    if not raw or _PARENT_TRAVERSAL_RE.search(raw):
        return False
    if "|" in raw:
        return True
    if _DRIVE_SLASH_RE.match(raw) or re.match(r"^\\\\[A-Za-z0-9._$?-]+\\", raw):
        return False
    return raw.startswith("\\") and not raw.startswith("\\\\") and bool(
        _REGEX_META_RE.search(raw) or re.fullmatch(r"\\[nrtbfavdsSwWbB0.]", raw)
    )


def _is_abs_path_candidate(tok: str, *, platform_name: Optional[str] = None) -> bool:
    s = str(tok or "").strip()
    if not s or "|" in s:
        return False
    if (exp := expand_shell_env_vars(s, reject_multi_value=True)) is None or not (s := exp.strip()):
        return False
    if _DRIVE_PREFIX_RE.match(s) or _UNC_PREFIX_RE.match(s) or s.startswith("~"):
        return True
    return s.startswith("/") and not _windows_skip_posix_flag(s, platform_name=platform_name)


def _scan_broken_text_for_paths(text: str, *, platform_name: Optional[str] = None) -> list[str]:
    """Recover path tokens from tree-sitter ERROR nodes or misaligned quote spans."""
    found: list[str] = []
    for pat in (r'"([^"\r\n]*)"', r"'([^'\r\n]*)'"):
        for m in re.finditer(pat, text):
            inner = m.group(1).strip()
            if inner and not _looks_like_fake_path_span(inner) and (
                inner.lower().startswith("file://") or _is_abs_path_candidate(inner, platform_name=platform_name) or ".." in inner
            ):
                found.append(inner)
    for stmt in re.split(r"[;|\r\n]+", text):
        for tok in re.split(r"\s+", stmt.strip()):
            cleaned = tok.strip().strip("\"'(),")
            if not cleaned:
                continue
            if cleaned.lower().startswith("file://"):
                if (local := file_url_to_local_path(cleaned)):
                    found.append(local)
            elif "=" in cleaned and not cleaned.startswith("="):
                if (val := _normalize_scan_token(cleaned, platform_name=platform_name)) and (
                    _is_abs_path_candidate(val, platform_name=platform_name) or ".." in val
                ):
                    found.append(val)
            elif _is_abs_path_candidate(cleaned, platform_name=platform_name) or _PARENT_TRAVERSAL_RE.search(cleaned) or cleaned in {"..", "~"}:
                found.append(cleaned)
    return list(dict.fromkeys(found))


def _iter_command_arg_candidates(cmd: ShellCommand, *, abs_only: bool, platform_name: Optional[str] = None) -> list[str]:
    out: list[str] = []
    verb = cmd.executable
    inline_flags = _INTERPRETER_INLINE_FLAGS.get(verb, frozenset())
    cmd_skip_flags = _CMD_SKIP_VALUE_FLAGS.get(verb, frozenset())
    is_ps = verb in {"powershell", "pwsh"}

    if cmd.raw_executable and not cmd.is_assignment_only:
        if (exe_norm := _normalize_scan_token(cmd.raw_executable, platform_name=platform_name)) and (
            _is_abs_path_candidate(exe_norm, platform_name=platform_name)
            or (not abs_only and (exe_norm.startswith((".", "~")) or "/" in exe_norm or "\\" in exe_norm))
        ):
            out.append(exe_norm)
    for asgn in cmd.assignments:
        if (norm := _normalize_scan_token(asgn.value, platform_name=platform_name)) and (
            _is_abs_path_candidate(norm, platform_name=platform_name) or (not abs_only and ".." in norm)
        ):
            out.append(norm)
    for rd in cmd.redirections:
        if not rd.is_benign_stream and rd.target:
            if (norm := _normalize_scan_token(rd.target, platform_name=platform_name)) and (
                _is_abs_path_candidate(norm, platform_name=platform_name) or not abs_only
            ):
                out.append(norm)

    has_pattern = verb in _POSITIONAL_PATTERN_VERBS
    pattern_flag = "--expression" if verb == "sed" else "--regexp"
    pattern_consumed, skip_next, i, n = False, False, 0, len(cmd.args)
    while i < n:
        arg = cmd.args[i]
        i += 1
        if arg.is_script_block or not (val := arg.value.strip()):
            continue
        if skip_next:
            skip_next = False
            continue
        low = val.lower()

        if inline_flags and low in inline_flags and i < n:
            if is_ps and low in {"-encodedcommand", "-enc", "-e"}:
                decoded = _decode_encoded_powershell(cmd.args[i].value)
                i += 1
                if decoded:
                    out.extend(extract_paths_from_code_string(decoded, language="powershell", include_relative_traversal=not abs_only))
            elif is_ps and low in {"-c", "-command"}:
                payload = " ".join(a.raw for a in cmd.args[i:])
                i = n
                for sub_cmd in parse_shell_command(payload, shell_kind="pwsh").commands:
                    out.extend(_iter_command_arg_candidates(sub_cmd, abs_only=abs_only, platform_name=platform_name))
                out.extend(extract_paths_from_code_string(payload, language="powershell", include_relative_traversal=not abs_only))
            else:
                out.extend(extract_paths_from_code_string(cmd.args[i].value, language=verb, include_relative_traversal=not abs_only))
                i += 1
            continue

        if arg.has_broken_concat:
            out.extend(_scan_broken_text_for_paths(arg.raw, platform_name=platform_name))
            continue
        if val in cmd_skip_flags:
            skip_next = True
            continue
        if has_pattern:
            # -e supplies pattern text. -f supplies a file that must itself be
            # checked. Both consume the pattern slot, unlike glob/filter options.
            if val in {"-e", pattern_flag}:
                pattern_consumed = skip_next = True
                continue
            if val.startswith(("-e", pattern_flag + "=")):
                pattern_consumed = True
                continue
            if val in {"-f", "--file"}:
                pattern_consumed = True
                if i >= n:
                    continue
                arg = cmd.args[i]
                i += 1
                val = arg.value
            elif val.startswith(("-f", "--file=")):
                pattern_consumed = True
                val = _strip_outer_quotes(val[2:] if val.startswith("-f") else val.partition("=")[2])[0]
        elif low in _PATTERN_VALUE_FLAGS:
            skip_next = True
            continue
        if low.startswith(_PATTERN_FLAG_PREFIXES):
            continue
        if verb == "dd" and (low.startswith("if=") or low.startswith("of=")):
            rhs = val.split("=", 1)[1].strip().strip("\"'")
            if rhs not in {"-", "/dev/stdin", "/dev/stdout", "/dev/stderr"} and (norm := _normalize_scan_token(rhs, platform_name=platform_name)):
                out.append(norm)
            continue
        if not arg.quoted and val.startswith("-") and not val.startswith(("-./", "-..\\")):
            continue
        if has_pattern and not pattern_consumed:
            pattern_consumed = True
            continue
        if not arg.quoted and (rm := _REDIRECT_MERGED_RE.match(val)):
            val = rm.group(3).strip().strip("\"'")
            if val in _BENIGN_STREAM_TARGETS:
                continue
        norm = _normalize_scan_token(val, platform_name=platform_name)
        if norm is None or _looks_like_regex_or_escape(norm):
            continue
        if _is_abs_path_candidate(norm, platform_name=platform_name) or (
            not abs_only and (norm.startswith((".", "~")) or "/" in norm or "\\" in norm)
        ):
            out.append(norm)
    return out


def extract_absolute_paths(command: str | ParsedShell, *, platform_name: Optional[str] = None) -> list[str]:
    """Extract absolute / UNC / home / file:// path literals from a shell command."""
    parsed = _as_parsed(command)
    found = [p for cmd in parsed.commands for p in _iter_command_arg_candidates(cmd, abs_only=True, platform_name=platform_name)]
    for err in parsed.error_texts:
        found.extend(p for p in _scan_broken_text_for_paths(err, platform_name=platform_name) if _is_abs_path_candidate(p, platform_name=platform_name))
    return list(dict.fromkeys(found))


def _is_allowed_windows_program_executable(
    parsed: ParsedShell, raw_path: str, resolved: Path, *, platform_name: Optional[str] = None,
) -> bool:
    sys_name = platform_name if platform_name is not None else platform.system()
    raw = str(raw_path or "").strip()
    if sys_name != "Windows" or not raw or raw.endswith(("/", "\\")) or resolved.suffix.lower() not in _WINDOWS_EXEC_SUFFIXES:
        return False
    roots = dedupe_paths(
        [v for v in (os.environ.get("PROGRAMFILES", ""), os.environ.get("PROGRAMFILES(X86)", ""), r"C:\Program Files", r"C:\Program Files (x86)") if v.strip()],
        resolve=True,
    )
    canon = resolved.resolve()
    if not any(is_within(canon, root) and canon != root.resolve() for root in roots):
        return False

    low_raw = raw.lower()
    bound_vars: set[str] = set()
    for asgn in parsed.assignments:
        if asgn.value.strip().lower() == low_raw:
            n = asgn.name.strip().lower()
            bound_vars.update((n, n[1:]) if n.startswith("$") else (n,))

    def matches(val: str) -> bool:
        low = val.strip().strip("\"'").lower()
        return low == low_raw or low in bound_vars or (low.startswith("$") and low[1:] in bound_vars) or (
            low.startswith("%") and low.endswith("%") and low[1:-1] in bound_vars
        )

    for cmd in parsed.commands:
        if any(not rd.is_input and not rd.is_benign_stream and matches(rd.target) for rd in cmd.redirections):
            return False
        if cmd.executable in _WRITE_OR_DELETE_VERBS and any(matches(arg.value) for arg in cmd.args):
            return False
    return True


def find_outside_workspace_tokens(
    command: str | ParsedShell, workspace: Path, *, base: Optional[Path] = None, resolve_token=None, platform_name: Optional[str] = None,
) -> list[str]:
    """Single-pass AST scan returning path tokens in ``command`` that resolve outside ``workspace``."""
    sys_name = platform_name if platform_name is not None else platform.system()
    wroot = workspace.resolve()
    cur_base = base if base is not None else wroot
    cd_shifted, outside, seen = False, [], set()

    def default_resolve(raw_tok: str, ws: Path, base: Optional[Path] = None) -> Path:
        s = str(raw_tok or "").strip()
        if "$" in s and (exp := expand_shell_env_vars(s, reject_multi_value=True)) is not None:
            s = exp
        return resolve_path(os.path.expandvars(s), ws, base=base, virtual_root=(sys_name == "Windows"), git_bash_drive=True, platform_name=sys_name)

    resolver = resolve_token or default_resolve
    parsed = _as_parsed(command)
    has_mid_cd = any(not c.in_nested_block and cd_target_for_command(c) is not None for c in parsed.commands[1:])

    def is_abs(tok: str) -> bool:
        return bool(_DRIVE_PREFIX_RE.match(tok) or tok.startswith(("\\\\", "~")) or (sys_name != "Windows" and tok.startswith("/")))

    def check(raw_tok: str, *, active_base: Path, pin: bool) -> None:
        if not raw_tok or is_posix_special_device_path(raw_tok) or _windows_skip_posix_flag(raw_tok, platform_name=sys_name):
            return
        try:
            cand = resolver(raw_tok, wroot, base=active_base)
        except Exception:
            if (is_abs(raw_tok) or _PARENT_TRAVERSAL_RE.search(raw_tok)) and raw_tok not in seen:
                seen.add(raw_tok)
                outside.append(raw_tok)
            return
        if is_within(cand, wroot, resolve=True) or _is_allowed_windows_program_executable(parsed, raw_tok, cand, platform_name=sys_name):
            return
        emitted = str(cand) if (pin and not is_abs(raw_tok)) else raw_tok
        if emitted not in seen:
            seen.add(emitted)
            outside.append(emitted)

    for cmd in parsed.commands:
        cd_target = None if cmd.in_nested_block else cd_target_for_command(cmd)
        # The shell opens redirections before it executes cd. Pin relative
        # paths now so a later resolution against the new cwd cannot hide them.
        for raw_cand in _iter_command_arg_candidates(cmd, abs_only=False, platform_name=sys_name):
            if raw_cand != cd_target:
                check(raw_cand, active_base=cur_base, pin=has_mid_cd or cd_shifted or cd_target is not None)
        if cd_target is not None:
            if (norm_cd := _normalize_scan_token(cd_target, platform_name=sys_name)) is not None:
                check(norm_cd, active_base=cur_base, pin=has_mid_cd or cd_shifted)
                try:
                    next_base = resolver(norm_cd, wroot, base=cur_base)
                    if is_within(next_base, wroot, resolve=True):
                        cur_base, cd_shifted = next_base, True
                except Exception:
                    pass

    for err in parsed.error_texts:
        for raw_cand in _scan_broken_text_for_paths(err, platform_name=sys_name):
            check(raw_cand, active_base=cur_base, pin=has_mid_cd or cd_shifted)
    return outside


def is_readonly_git_scope_ok(
    command: str | ParsedShell, workspace: Path, *, base: Optional[Path] = None, outside_tokens: Optional[list[str]] = None,
) -> bool:
    """True when every out-of-workspace token comes from a read-only git ``-C``/``--git-dir``/``--work-tree``."""
    parsed = _as_parsed(command)
    outside = outside_tokens if outside_tokens is not None else find_outside_workspace_tokens(parsed, workspace, base=base)
    if not outside:
        return True
    if parsed.has_syntax_error:
        return False
    targets: set[str] = set()
    for cmd in parsed.commands:
        if cmd.executable == "git":
            sub, _, git_targets = extract_git_subcommand(cmd.args)
            if sub not in _READONLY_GIT_SUBCOMMANDS:
                return False
            targets.update(git_targets)
    return bool(outside) and all(tok in targets for tok in outside)


# ------------------------------------------------------------------ deletion target extraction

def _delete_statement_targets(cmd: ShellCommand) -> list[str]:
    targets, skip_next = [], False
    args = list(cmd.args[1:]) if (cmd.executable == "git" and cmd.args and cmd.args[0].value.lower() == "rm") else list(cmd.args)
    for arg in args:
        if arg.is_script_block:
            continue
        cleaned = arg.value.strip() if arg.quoted else arg.value.strip().strip("(){};,")
        if not cleaned:
            continue
        low = cleaned.lower()
        if skip_next:
            skip_next = False
            continue
        if not arg.quoted and (cleaned.startswith("-") or (os.name == "nt" and re.fullmatch(r"/[a-zA-Z]{1,2}", cleaned))):
            skip_next = low in _DELETE_OPTION_FLAGS
            continue
        if not arg.quoted and low in _DELETE_NON_TARGET_WORDS:
            continue
        expanded = expand_shell_env_vars(
            cleaned, reject_multi_value=False, expand_cmd_percent=True, expand_tilde=True,
            only_known_roots=True, fallback_os_defaults=True,
        )
        if expanded and expanded[0] not in "$%" and "%" not in expanded:
            targets.append(expanded)
    return targets


def extract_deletion_targets(command: str | ParsedShell, workspace: Path, workdir_base: Optional[Path], resolve_token) -> list[str]:
    """Resolve delete targets via AST while tracking ``cd`` changes and pipe-fed deletions."""
    parsed = _as_parsed(command)
    current_base = workdir_base if workdir_base is not None else workspace.resolve()
    resolved_targets: list[str] = []
    pipe_chain: list[ShellCommand] = []
    _POSIX_TREES = ("/etc", "/usr", "/bin", "/sbin", "/lib", "/var", "/boot", "/system", "/library", "/applications")

    def add_tok(token: str) -> None:
        s = str(token or "").strip()
        if not s:
            return
        if s in {"/", "\\", "/*", "\\*"}:
            resolved_targets.append("/")
            return
        low = s.lower().rstrip("/")
        if low.startswith("/") and any(low == t or low.startswith(t + "/") for t in _POSIX_TREES):
            resolved_targets.append(s)
            return
        try:
            resolved_targets.append(str(resolve_token(s, workspace, base=current_base)))
        except Exception:
            pass

    for cmd in parsed.commands:
        if cmd.previous_op == "|":
            pipe_chain.append(cmd)
        elif not cmd.in_nested_block:
            pipe_chain = [cmd]

        if not cmd.in_nested_block and (cd_raw := cd_target_for_command(cmd)):
            cd_exp = expand_shell_env_vars(
                cd_raw, reject_multi_value=False, expand_cmd_percent=True, expand_tilde=True,
                only_known_roots=True, fallback_os_defaults=True,
            )
            if cd_exp and not cd_exp.startswith(("$", "%")):
                try:
                    current_base = resolve_token(cd_exp, workspace, base=current_base)
                except Exception:
                    pass
            continue

        is_del = (
            cmd.executable in _DELETE_VERBS
            or (cmd.executable == "git" and bool(cmd.args) and cmd.args[0].value.lower() == "rm")
            or bool(re.search(r"\b(?:os\.(?:remove|unlink)|shutil\.rmtree|\.unlink)\s*\(", cmd.text, re.I))
        )
        if not is_del:
            continue
        for tok in _delete_statement_targets(cmd):
            add_tok(tok)
        if len(pipe_chain) >= 2:
            for upstream in pipe_chain[:-1]:
                if upstream.executable in _PIPE_ENUM_VERBS:
                    for tok in _delete_statement_targets(upstream):
                        add_tok(tok)
    return resolved_targets
