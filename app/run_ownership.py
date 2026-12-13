"""Cross-process identity for the active ReAct run fence.

The fence token rejects late writes.  PID alone is not enough to decide whether
the writer still exists because operating systems reuse PIDs after a crash.
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunFenceOwner:
    status: str  # absent, live, dead, legacy, or unknown/unverifiable
    pid: Optional[int] = None
    run_id: str = ""


def _process_start_time(pid: int) -> tuple[str, Optional[float]]:
    """Return (live/dead/unknown, creation time) without requiring psutil."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class FileTime(ctypes.Structure):
            _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        get_times = kernel32.GetProcessTimes
        get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(FileTime)] * 4
        get_times.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        handle = open_process(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ("dead" if ctypes.get_last_error() in {87, 1168} else "unknown", None)
        try:
            created, exited, kernel, user = FileTime(), FileTime(), FileTime(), FileTime()
            if not get_times(handle, created, exited, kernel, user):
                return "unknown", None
            if (exited.high << 32) | exited.low:
                return "dead", None
            ticks = (created.high << 32) | created.low
            return "live", ticks / 10_000_000 - 11_644_473_600
        finally:
            close_handle(handle)
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            start_ticks = int(stat.rsplit(")", 1)[1].split()[19])
            boot_line = next(
                line for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines()
                if line.startswith("btime ")
            )
            return "live", int(boot_line.split()[1]) + start_ticks / os.sysconf("SC_CLK_TCK")
        except FileNotFoundError:
            return "dead", None
        except (OSError, ValueError, IndexError, StopIteration):
            return "unknown", None
    try:
        import psutil

        return "live", float(psutil.Process(pid).create_time())
    except Exception as exc:
        try:
            import psutil

            if isinstance(exc, psutil.NoSuchProcess):
                return "dead", None
        except ImportError:
            pass
        return "unknown", None


def current_process_identity() -> tuple[int, Optional[float]]:
    pid = os.getpid()
    status, started_at = _process_start_time(pid)
    return pid, started_at if status == "live" else None


def inspect_run_fence(path: Path) -> RunFenceOwner:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return RunFenceOwner("absent")
    except (OSError, ValueError, TypeError):
        return RunFenceOwner("unknown")
    if not isinstance(data, dict):
        return RunFenceOwner("unknown")
    run_id = str(data.get("run_id") or "")
    if "owner_pid" not in data and "owner_started_at" not in data:
        return RunFenceOwner("legacy", run_id=run_id)
    try:
        pid = int(data.get("owner_pid"))
        if pid <= 0:
            raise ValueError("invalid process identity")
    except (TypeError, ValueError):
        return RunFenceOwner("unknown", run_id=run_id)
    try:
        started_at = float(data.get("owner_started_at"))
        if not math.isfinite(started_at) or started_at <= 0:
            raise ValueError("invalid process start time")
    except (TypeError, ValueError):
        return RunFenceOwner("unknown", pid, run_id)
    status, actual_start = _process_start_time(pid)
    if status != "live" or actual_start is None:
        return RunFenceOwner(status, pid, run_id)
    # A live process with a reused PID must not be mistaken for the old owner.
    return RunFenceOwner("live" if abs(actual_start - started_at) < 0.01 else "dead", pid, run_id)


def inspect_session_run_fence(session_path: Path | str) -> RunFenceOwner:
    """Inspect a session directory's active_run_fence.json with fail-closed fallback."""
    try:
        path = Path(session_path) / "active_run_fence.json"
    except (OSError, TypeError, ValueError):
        return RunFenceOwner("unknown")
    return inspect_run_fence(path)


def capture_supervisor_identity(
    env: Optional[Mapping[str, str]] = None,
) -> Optional[tuple[int, float]]:
    """Capture (pid, start_time) for MYAGENT_SUPERVISOR_PID when verifiable.

    Returns ``None`` when no supervisor PID is configured (standalone mode) or
    when the host cannot verify process liveness. Returns ``(pid, -1.0)`` if
    the configured supervisor has already exited before startup completed.
    """
    source = os.environ if env is None else env
    raw = str(source.get("MYAGENT_SUPERVISOR_PID") or "").strip()
    if not raw:
        return None
    try:
        pid = int(raw)
    except (TypeError, ValueError):
        return None
    if pid <= 0 or pid == os.getpid():
        return None
    status, started_at = _process_start_time(pid)
    if status == "dead":
        return pid, -1.0
    if status == "live" and started_at is not None:
        return pid, float(started_at)
    return None


def is_supervisor_alive(pid: int, expected_started_at: float) -> bool:
    """Return False once the tracked supervisor has exited or its PID was reused."""
    if expected_started_at < 0:
        return False
    status, actual_start = _process_start_time(pid)
    if status == "dead":
        return False
    if (
        status == "live"
        and actual_start is not None
        and abs(float(actual_start) - float(expected_started_at)) >= 0.01
    ):
        return False
    # Treat transient "unknown" conservatively to avoid killing a healthy backend.
    return True


def start_supervisor_watchdog(
    on_supervisor_gone: Callable[[], None],
    *,
    env: Optional[Mapping[str, str]] = None,
    poll_interval: float = 1.0,
    force_exit_timeout: float = 25.0,
    on_force_exit: Optional[Callable[[], None]] = None,
) -> Optional[threading.Event]:
    """Watch MYAGENT_SUPERVISOR_PID and trigger shutdown if the supervisor dies.

    Prevents a detached desktop/tray backend from becoming an orphan that keeps
    holding ports, sidecars, and session run fences after the supervisor crashes
    or is force-killed.
    """
    identity = capture_supervisor_identity(env)
    if identity is None:
        return None
    sup_pid, sup_started_at = identity
    interval = max(0.1, float(poll_interval))
    stop_event = threading.Event()

    def _watch() -> None:
        while not stop_event.is_set():
            if not is_supervisor_alive(sup_pid, sup_started_at):
                logger.warning(
                    "Supervisor process %s is no longer running; shutting down orphaned backend",
                    sup_pid,
                )
                try:
                    on_supervisor_gone()
                except Exception:
                    logger.exception("Supervisor watchdog shutdown callback failed")
                if force_exit_timeout > 0 and not stop_event.wait(force_exit_timeout):
                    logger.error(
                        "Orphaned backend did not exit within %.1fs after supervisor %s died; forcing exit",
                        force_exit_timeout,
                        sup_pid,
                    )
                    force_fn = on_force_exit or (lambda: os._exit(0))
                    try:
                        force_fn()
                    except Exception:
                        os._exit(0)
                return
            if stop_event.wait(interval):
                return

    thread = threading.Thread(
        target=_watch,
        name=f"supervisor-watchdog-{sup_pid}",
        daemon=True,
    )
    thread.start()
    return stop_event
