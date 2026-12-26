#!/usr/bin/env python3
"""SugarAgent OS sandbox launcher for macOS (Seatbelt) and Linux (Landlock + netns).

Deliberately dependency-free so it ships directly next to the application.
Tickets specify the capabilities that were available at approval time.
Recheck them immediately before launch, including after a cached health probe.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import posixpath
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, Mapping


PROTOCOL_VERSION = 1
SESSION_KEY_ENV = "SUGAR_AGENT_EGRESS_SESSION_KEY"
COMMAND_DIGEST_ENV = "SUGAR_AGENT_EGRESS_COMMAND_DIGEST"

# Linux Landlock LSM constants (identical syscall numbers on x86_64 and aarch64).
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1 << 0
_LANDLOCK_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38

_LL_EXECUTE = 1 << 0
_LL_WRITE_FILE = 1 << 1
_LL_READ_FILE = 1 << 2
_LL_READ_DIR = 1 << 3
_LL_REMOVE_DIR = 1 << 4
_LL_REMOVE_FILE = 1 << 5
_LL_MAKE_CHAR = 1 << 6
_LL_MAKE_DIR = 1 << 7
_LL_MAKE_REG = 1 << 8
_LL_MAKE_SOCK = 1 << 9
_LL_MAKE_FIFO = 1 << 10
_LL_MAKE_BLOCK = 1 << 11
_LL_MAKE_SYM = 1 << 12
_LL_REFER = 1 << 13      # ABI >= 2
_LL_TRUNCATE = 1 << 14   # ABI >= 3

_LL_FILE_ONLY_MASK = _LL_EXECUTE | _LL_WRITE_FILE | _LL_READ_FILE | _LL_TRUNCATE
_LL_READ_DIR_MASK = _LL_EXECUTE | _LL_READ_FILE | _LL_READ_DIR
_LL_WRITE_DIR_MASK_V1 = (
    _LL_EXECUTE | _LL_WRITE_FILE | _LL_READ_FILE | _LL_READ_DIR
    | _LL_REMOVE_DIR | _LL_REMOVE_FILE | _LL_MAKE_CHAR | _LL_MAKE_DIR
    | _LL_MAKE_REG | _LL_MAKE_SOCK | _LL_MAKE_FIFO | _LL_MAKE_BLOCK | _LL_MAKE_SYM
)

_LINUX_SYSTEM_READ_DIRS = (
    "/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin", "/etc", "/proc", "/sys", "/dev", "/run",
)
# stdout/stderr are inherited descriptors. On Linux they can point to pipefs,
# which cannot be a Landlock PATH_BENEATH target.
_LINUX_DEVICE_WRITE_PATHS = ("/dev/null", "/dev/zero", "/dev/tty")
_MACOS_DEVICE_WRITE_PATHS = (*_LINUX_DEVICE_WRITE_PATHS, "/dev/stdout", "/dev/stderr", "/dev/dtracehelper")


class _LandlockRulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class _LandlockPathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _decode_ticket(raw: str) -> dict:
    try:
        padded = raw + "=" * (-len(raw) % 4)
        envelope = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        payload = envelope["payload"]
        signature = str(envelope["signature"])
        key = base64.urlsafe_b64decode(os.environ[SESSION_KEY_ENV].encode("ascii"))
    except Exception as exc:
        raise ValueError("invalid ticket envelope") from exc
    expected = hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("ticket signature mismatch")
    if int(payload.get("version") or 0) != PROTOCOL_VERSION:
        raise ValueError("unsupported ticket protocol")
    now = int(time.time())
    if now < int(payload.get("issued_at") or 0) - 30 or now > int(payload.get("expires_at") or 0):
        raise ValueError("ticket expired or not active")
    command_digest = str(os.environ.get(COMMAND_DIGEST_ENV) or "")
    if not command_digest or not hmac.compare_digest(str(payload.get("command_digest") or ""), command_digest):
        raise ValueError("command digest mismatch")
    if not str(payload.get("ticket_id") or "") or not str(payload.get("nonce") or ""):
        raise ValueError("ticket identity is missing")
    return payload


def _claim_nonce(payload: dict) -> None:
    nonce = str(payload["nonce"])
    session = str(payload.get("session_id") or "anonymous")
    root = Path(tempfile.gettempdir()) / "sugaragent-egress-nonces" / hashlib.sha256(session.encode()).hexdigest()[:24]
    root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in root.glob("*.used"):
        try:
            if now - old.stat().st_mtime > 600:
                old.unlink()
        except OSError:
            pass
    marker = root / (hashlib.sha256(nonce.encode()).hexdigest() + ".used")
    try:
        fd = os.open(str(marker), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ValueError("ticket nonce was already used") from exc
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(str(payload.get("expires_at") or ""))


# ------------------------------------------------------------------ macOS Seatbelt (SBPL)

def _escape_sbpl(value: str) -> str:
    if any(ch in value for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"invalid control character in sandbox path: {value!r}")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _expand_posix_paths(paths: Iterable[str], *, resolve_real: bool = True) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        s = str(raw or "")
        if not s or not s.startswith("/"):
            continue
        candidates = [s]
        if resolve_real:
            try:
                real = os.path.realpath(s)
                if real.startswith("/") and real not in candidates:
                    candidates.append(real)
            except OSError:
                pass
        for item in candidates:
            norm = posixpath.normpath("/" + item.lstrip("/"))
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
    return out


def _build_macos_seatbelt_profile(
    payload: Mapping[str, Any],
    *,
    home_dir: str | None = None,
    resolve_real: bool = True,
) -> str:
    """Build a macOS Seatbelt SBPL profile enforcing filesystem + optional network isolation.

    Seatbelt evaluates rules in order with LAST-MATCH-WINS semantics:
    1. ``(allow default)`` preserves system frameworks, dyld, and IPC.
    2. ``(deny file-write*)`` then allowlists only ``write_dirs`` / ``scratch_dirs`` / stdio devices.
    3. When ``strict_read`` is set, user home reads are denied except explicit ``write_dirs`` + ``read_dirs``.
    4. ``deny_read_dirs`` is appended LAST for both read and write so protected trees always win.
    5. ``(deny network*)`` is appended when ``network == "deny"``.
    """
    lines: list[str] = ["(version 1)", "(allow default)"]
    fs = payload.get("filesystem")
    if isinstance(fs, Mapping):
        write_dirs = _expand_posix_paths(
            [*(fs.get("write_dirs") or ()), *(fs.get("scratch_dirs") or ())],
            resolve_real=resolve_real,
        )
        read_dirs = _expand_posix_paths(
            [*(fs.get("read_dirs") or ()), *(fs.get("runtime_read_dirs") or ())],
            resolve_real=resolve_real,
        )
        deny_dirs = _expand_posix_paths(fs.get("deny_read_dirs") or (), resolve_real=resolve_real)
        strict_read = bool(fs.get("strict_read"))

        lines.append("(deny file-write*)")
        write_clauses = [f'(literal "{_escape_sbpl(dev)}")' for dev in _MACOS_DEVICE_WRITE_PATHS]
        write_clauses.extend(f'(subpath "{_escape_sbpl(p)}")' for p in write_dirs)
        lines.append("(allow file-write* " + " ".join(write_clauses) + ")")

        if strict_read:
            home = home_dir if home_dir is not None else os.path.expanduser("~")
            home_paths = _expand_posix_paths([home], resolve_real=resolve_real)
            if home_paths:
                deny_home = " ".join(f'(subpath "{_escape_sbpl(p)}")' for p in home_paths)
                lines.append(f"(deny file-read* {deny_home})")
            allow_reads = _expand_posix_paths([*write_dirs, *read_dirs], resolve_real=False)
            if allow_reads:
                read_clauses = " ".join(f'(subpath "{_escape_sbpl(p)}")' for p in allow_reads)
                lines.append(f"(allow file-read* {read_clauses})")

        if deny_dirs:
            deny_clauses = " ".join(f'(subpath "{_escape_sbpl(p)}")' for p in deny_dirs)
            lines.append(f"(deny file-read* {deny_clauses})")
            lines.append(f"(deny file-write* {deny_clauses})")

    if str(payload.get("network") or "deny") == "deny":
        lines.append("(deny network*)")
    return "\n".join(lines)


# ------------------------------------------------------------------ Linux Landlock LSM

def _linux_landlock_abi() -> int:
    if not sys.platform.startswith("linux"):
        return 0
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.syscall.restype = ctypes.c_long
        abi = int(libc.syscall(_SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(_LANDLOCK_CREATE_RULESET_VERSION)))
        return abi if abi > 0 else 0
    except Exception:
        return 0


def _build_linux_landlock_plan(
    payload: Mapping[str, Any],
    *,
    home_dir: str | None = None,
    resolve_real: bool = True,
) -> dict[str, list[str]]:
    """Build a Landlock allowlist plan (system roots + ticket read_dirs / write_dirs)."""
    fs = payload.get("filesystem") if isinstance(payload.get("filesystem"), Mapping) else {}
    deny_set = set(_expand_posix_paths(fs.get("deny_read_dirs") or (), resolve_real=resolve_real))
    home = home_dir if home_dir is not None else os.path.expanduser("~")
    home_set = set(_expand_posix_paths([home], resolve_real=resolve_real))

    def safe_roots(path: str) -> Iterable[str]:
        if path == "/" or path in home_set or "/" in deny_set:
            return
        if any(path == d or path.startswith(d + "/") for d in deny_set):
            return
        # Landlock allows entire hierarchies. Never grant the parent of a
        # protected node, even for READ_DIR. Split only the affected branches.
        if any(d.startswith(path + "/") for d in deny_set):
            if not resolve_real:
                return
            try:
                with os.scandir(path) as children:
                    for child in children:
                        if not child.is_symlink():
                            yield from safe_roots(child.path)
            except FileNotFoundError:
                return
        else:
            yield path

    def roots(paths: Iterable[str]) -> list[str]:
        expanded = _expand_posix_paths(paths, resolve_real=False)
        canonical = (os.path.realpath(p) if resolve_real else p for p in expanded)
        return list(dict.fromkeys(root for path in canonical for root in safe_roots(path)))

    write_paths = roots([*(fs.get("write_dirs") or ()), *(fs.get("scratch_dirs") or ()), *_LINUX_DEVICE_WRITE_PATHS])
    read_paths = roots([*_LINUX_SYSTEM_READ_DIRS, *(fs.get("read_dirs") or ()), *(fs.get("runtime_read_dirs") or ())])
    return {"read_paths": read_paths, "write_paths": write_paths}


def _apply_linux_landlock(plan: Mapping[str, Any]) -> None:
    """Enforce Landlock filesystem allowlist on the current process before exec."""
    abi = _linux_landlock_abi()
    if abi <= 0:
        raise OSError("Linux Landlock LSM is unavailable on this kernel")
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.syscall.restype = ctypes.c_long

    handled = _LL_WRITE_DIR_MASK_V1
    if abi >= 2:
        handled |= _LL_REFER
    if abi >= 3:
        handled |= _LL_TRUNCATE

    ruleset_attr = _LandlockRulesetAttr(handled_access_fs=handled)
    ruleset_fd = int(libc.syscall(
        _SYS_LANDLOCK_CREATE_RULESET,
        ctypes.byref(ruleset_attr),
        ctypes.c_size_t(ctypes.sizeof(ruleset_attr)),
        ctypes.c_uint32(0),
    ))
    if ruleset_fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"landlock_create_ruleset failed: {os.strerror(err)}")

    try:
        def _add(path: str, access_mask: int) -> None:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
            except (FileNotFoundError, NotADirectoryError):
                return
            try:
                mode = os.fstat(fd).st_mode
                if stat.S_ISLNK(mode):
                    return
                effective_access = access_mask if stat.S_ISDIR(mode) else (access_mask & _LL_FILE_ONLY_MASK)
                rule = _LandlockPathBeneathAttr(allowed_access=effective_access, parent_fd=fd)
                rc = int(libc.syscall(
                    _SYS_LANDLOCK_ADD_RULE,
                    ctypes.c_int(ruleset_fd),
                    ctypes.c_int(_LANDLOCK_RULE_PATH_BENEATH),
                    ctypes.byref(rule),
                    ctypes.c_uint32(0),
                ))
                if rc < 0:
                    err = ctypes.get_errno()
                    raise OSError(err, f"landlock_add_rule({path}) failed: {os.strerror(err)}")
            finally:
                os.close(fd)

        for p in plan.get("read_paths") or ():
            _add(str(p), _LL_READ_DIR_MASK)
        for p in plan.get("write_paths") or ():
            _add(str(p), handled)

        if int(libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)) != 0:
            err = ctypes.get_errno()
            raise OSError(err, f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)}")
        rc = int(libc.syscall(_SYS_LANDLOCK_RESTRICT_SELF, ctypes.c_int(ruleset_fd), ctypes.c_uint32(0)))
        if rc < 0:
            err = ctypes.get_errno()
            raise OSError(err, f"landlock_restrict_self failed: {os.strerror(err)}")
    finally:
        os.close(ruleset_fd)


# ------------------------------------------------------------------ backend probing & launch

def _backend() -> tuple[str, str, list[str], str]:
    if sys.platform.startswith("linux"):
        unshare = shutil.which("unshare")
        has_netns = False
        if unshare:
            try:
                probe = subprocess.run(
                    [unshare, "--user", "--map-root-user", "--net", "--", "true"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3,
                )
                has_netns = probe.returncode == 0
            except Exception:
                has_netns = False
        has_landlock = _linux_landlock_abi() > 0
        if has_netns and has_landlock:
            return (
                "partial",
                "linux-landlock-netns",
                ["deny-network", "process-tree", "ipv4", "ipv6", "dns", "filesystem-grants", "network-in-sandbox"],
                "Landlock enforces filesystem allowlist; approved network commands are not destination-limited",
            )
        if has_landlock:
            return (
                "partial",
                "linux-landlock",
                ["filesystem-grants", "network-in-sandbox"],
                "Landlock enforces filesystem allowlist; unprivileged network namespaces are unavailable",
            )
        if has_netns:
            return (
                "partial",
                "linux-network-namespace",
                ["deny-network", "process-tree", "ipv4", "ipv6", "dns"],
                "Landlock LSM unavailable (kernel < 5.13); approved network commands are not destination-limited",
            )
        return "degraded", "application-policy", [], "neither Landlock LSM nor unprivileged network namespaces are available"
    if sys.platform == "darwin":
        sandbox = shutil.which("sandbox-exec")
        if not sandbox:
            return "degraded", "application-policy", [], "sandbox-exec is unavailable"
        return (
            "partial",
            "macos-sandbox-profile",
            ["deny-network", "process-tree", "ipv4", "ipv6", "dns", "filesystem-grants", "network-in-sandbox"],
            "Seatbelt enforces filesystem isolation on all launches; approved network commands are not destination-limited",
        )
    if os.name == "nt":
        return "degraded", "application-policy", [], "Use the compiled Windows AppContainer helper (sugaragent-egress-helper.exe)"
    return "degraded", "application-policy", [], "unsupported operating system"


def _health() -> int:
    level, backend, capabilities, reason = _backend()
    print(json.dumps({
        "protocol": PROTOCOL_VERSION,
        "enforcement": level,
        "backend": backend,
        "capabilities": capabilities,
        "reason": reason,
    }, separators=(",", ":")))
    return 0 if level in {"partial", "strong"} else 1


def _exec_with_landlock(args: list[str]) -> int:
    try:
        marker = args.index("--")
        plan_idx = args.index("--filesystem")
        raw_plan = args[plan_idx + 1]
        command = args[marker + 1 :]
        if not command:
            raise ValueError("missing command")
        padded = raw_plan + "=" * (-len(raw_plan) % 4)
        filesystem = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, IndexError) as exc:
        print(f"egress helper: {exc}", file=sys.stderr)
        return 64
    try:
        _apply_linux_landlock(_build_linux_landlock_plan({"filesystem": filesystem}))
        os.execvpe(command[0], command, dict(os.environ))
    except FileNotFoundError:
        print(f"egress helper: executable not found: {command[0]}", file=sys.stderr)
        return 127
    except OSError as exc:
        print(f"egress helper: landlock launch failed: {exc}", file=sys.stderr)
        return 126
    return 126


def _launch(args: list[str]) -> int:
    try:
        marker = args.index("--")
        ticket_index = args.index("--ticket")
        ticket = args[ticket_index + 1]
        command = args[marker + 1 :]
        if not command:
            raise ValueError("missing command")
        payload = _decode_ticket(ticket)
        _claim_nonce(payload)
    except (ValueError, IndexError) as exc:
        print(f"egress helper: {exc}", file=sys.stderr)
        return 64

    level, _backend_name, capabilities, reason = _backend()
    if level not in {"partial", "strong"}:
        print(f"egress helper: enforcement unavailable: {reason}", file=sys.stderr)
        return 69
    required = set(payload.get("required_capabilities") or ())
    if "filesystem" in payload:
        required.add("filesystem-grants")
    missing = required.difference(capabilities)
    if missing or ("filesystem-grants" in required and not isinstance(payload.get("filesystem"), Mapping)):
        print(f"egress helper: incomplete sandbox policy or missing capabilities: {sorted(missing)}", file=sys.stderr)
        return 69

    child_env = dict(os.environ)
    child_env.pop(SESSION_KEY_ENV, None)
    child_env.pop(COMMAND_DIGEST_ENV, None)
    network = str(payload.get("network") or "deny")

    if sys.platform == "darwin":
        profile = _build_macos_seatbelt_profile(payload)
        command = [shutil.which("sandbox-exec") or "/usr/bin/sandbox-exec", "-p", profile, *command]
    elif sys.platform.startswith("linux"):
        has_landlock = "filesystem-grants" in capabilities and isinstance(payload.get("filesystem"), Mapping)
        if has_landlock:
            # Expand overlapping hierarchies inside the worker to keep argv bounded.
            fs_b64 = base64.urlsafe_b64encode(_canonical(payload["filesystem"])).decode("ascii")
            command = [sys.executable, str(Path(__file__).resolve()), "_landlock", "--filesystem", fs_b64, "--", *command]
        if network == "deny" and "deny-network" in capabilities:
            command = [shutil.which("unshare") or "unshare", "--user", "--map-root-user", "--net", "--", *command]

    try:
        return subprocess.call(command, env=child_env)
    except FileNotFoundError:
        print(f"egress helper: executable not found: {command[0]}", file=sys.stderr)
        return 127
    except OSError as exc:
        print(f"egress helper: launch failed: {exc}", file=sys.stderr)
        return 126


def main(argv: list[str]) -> int:
    if argv == ["health", "--json"]:
        return _health()
    if argv and argv[0] == "_landlock":
        return _exec_with_landlock(argv[1:])
    if argv and argv[0] == "launch":
        return _launch(argv[1:])
    print("usage: sugaragent-egress-helper health --json | launch --ticket TICKET -- command ...", file=sys.stderr)
    return 64


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
