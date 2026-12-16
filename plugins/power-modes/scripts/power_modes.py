"""三种电源模式的守护进程（供 power-modes 插件使用）。

模式（互斥）：
    shield     护屏：铺满全屏的纯黑遮罩，挂住唤醒锁保持系统唤醒与联网
    awake      常亮：挂住显示器与系统唤醒锁，屏幕不熄灭、不进待机
    autosleep  任务完成后睡眠：等 Agent 全部任务（含后台任务/子代理）结束后关屏并进入睡眠，不关机
    none       关闭所有模式

设计要点：
* 状态写在 ``%LOCALAPPDATA%\\SugarAgent\\state\\power-mode.json``，托盘菜单据此显示勾选；
* 单实例守护：命名互斥体保证同一时间只有一个 daemon；
* 遮罩由 ``shield_window.ShieldWindow`` 在守护进程内直接创建（Win32），
  实测比 ``powershell.exe + WinForms`` 快一个数量级；
* autosleep 是一次性动作——触发睡眠后模式自动回落 ``none``，避免唤醒后立刻又睡；
* 后端不可达时不睡眠（状态未知 ≠ 空闲）。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

# The embedded interpreter does not always put the script directory on sys.path,
# so make the sibling module importable however this file is started.
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from shield_window import ShieldWindow  # noqa: E402

MODE_NONE = "none"
MODE_SHIELD = "shield"
MODE_AWAKE = "awake"
MODE_AUTOSLEEP = "autosleep"
MODES = (MODE_NONE, MODE_SHIELD, MODE_AWAKE, MODE_AUTOSLEEP)

DEFAULT_IDLE_SECONDS = 180
#: How long a non-shield mode may sleep between state checks. The shield itself
#: pumps messages continuously, so this only bounds switching latency.
POLL_SECONDS = 0.25
STATUS_POLL_SECONDS = 5.0
MUTEX_NAME = "SugarAgentPowerModes"
ERROR_ALREADY_EXISTS = 183

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.CloseHandle.restype = wintypes.BOOL
_kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
_kernel32.SetThreadExecutionState.restype = wintypes.DWORD

_powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
_powrprof.SetSuspendState.argtypes = [wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN]
_powrprof.SetSuspendState.restype = wintypes.BOOLEAN

# Localhost health checks must never route through an HTTP_PROXY / system proxy.
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def state_dir() -> Path:
    base = os.getenv("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "SugarAgent" / "state"


def state_path() -> Path:
    return state_dir() / "power-mode.json"


def log_path() -> Path:
    return state_dir() / "power-modes.log"


def log(message: str) -> None:
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        path = log_path()
        if path.exists() and path.stat().st_size > 512_000:
            path.unlink()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp} {message}\n")
    except OSError:
        pass


_state_cache: dict = {"mtime": None, "data": {}}


def read_state(*, force: bool = False) -> dict:
    """Cached read: the daemon may call this tens of times per second."""

    try:
        stat = state_path().stat()
    except OSError:
        _state_cache["mtime"] = None
        _state_cache["data"] = {}
        return {}
    if not force and _state_cache["mtime"] == stat.st_mtime_ns:
        return dict(_state_cache["data"])
    try:
        data = json.loads(state_path().read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    _state_cache["mtime"] = stat.st_mtime_ns
    _state_cache["data"] = data
    return dict(data)


def write_state(*, only_if_mode: Optional[str] = None, **updates) -> dict:
    data = read_state(force=True)
    if only_if_mode is not None:
        existing_mode = str(data.get("mode") or MODE_NONE).strip().lower()
        if existing_mode != only_if_mode:
            return data
    data.update(updates)
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    target = state_path()
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        log(f"state dir failed: {exc}")
        return data
    temp = target.with_name(f".{target.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        temp.write_text(payload, encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(temp, target)
                _state_cache["mtime"] = None  # force a reload on next read
                return data
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02)
    except OSError as exc:
        log(f"state write failed: {exc}")
        try:
            temp.unlink()
        except OSError:
            pass
    return data


def current_mode() -> str:
    mode = str(read_state().get("mode") or MODE_NONE).strip().lower()
    return mode if mode in MODES else MODE_NONE


def idle_seconds_setting() -> int:
    try:
        value = int(read_state().get("idle_seconds") or DEFAULT_IDLE_SECONDS)
    except (TypeError, ValueError):
        value = DEFAULT_IDLE_SECONDS
    return max(15, min(3600, value))


def _set_thread_state(flags: int) -> bool:
    try:
        return bool(_kernel32.SetThreadExecutionState(wintypes.DWORD(flags)))
    except Exception as exc:  # pragma: no cover - platform guard
        log(f"SetThreadExecutionState failed: {exc}")
        return False


def backend_busy() -> Optional[bool]:
    """True/False when the backend answers, None when the state is unknown."""

    try:
        port = int(os.getenv("MYAGENT_SERVER_PORT") or 8192)
    except (TypeError, ValueError):
        port = 8192
    url = f"http://127.0.0.1:{port}/api/runtime-status"
    try:
        with _DIRECT_OPENER.open(url, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    try:
        active_runs = int(payload.get("active_run_count") or 0)
        background_active = int(payload.get("background_active_count") or 0)
        return (active_runs + background_active) > 0
    except (TypeError, ValueError):
        return None


def sleep_now() -> bool:
    """Suspend the machine (screen off, session preserved, no shutdown)."""

    try:
        ok = bool(_powrprof.SetSuspendState(False, False, False))
        log(f"SetSuspendState -> {ok}")
        return ok
    except Exception as exc:  # pragma: no cover - platform guard
        log(f"SetSuspendState failed: {exc}")
        return False


def _mutex_handle():
    ctypes.set_last_error(0)
    handle = _kernel32.CreateMutexW(None, True, MUTEX_NAME)
    already = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    return handle, already


def _close_handle(handle) -> None:
    if not handle:
        return
    try:
        _kernel32.CloseHandle(handle)
    except Exception:
        pass


def _run_shield(shield: ShieldWindow) -> str:
    """Pump the overlay until dismissal or a mode change; return the outcome."""

    try:
        shield.show()
    except Exception as exc:
        log(f"shield show failed: {exc}")
        return "failed"
    write_state(only_if_mode=MODE_SHIELD, shield_pid=os.getpid())
    log("shield shown")
    while current_mode() == MODE_SHIELD:
        if not shield.pump(0.03):
            log("shield dismissed by user")
            return "dismissed"
    return "mode_changed"


def run_daemon() -> int:
    handle, already = _mutex_handle()
    if already:
        _close_handle(handle)
        log("daemon already running; exit")
        return 0
    log(f"daemon start pid={os.getpid()}")
    shield = ShieldWindow()
    last_mode = ""
    idle_started: Optional[float] = None
    last_status_poll = 0.0
    try:
        while True:
            mode = current_mode()
            if mode != last_mode:
                log(f"mode -> {mode}")
                last_mode = mode
                idle_started = None
            if mode == MODE_NONE:
                shield.close()
                _set_thread_state(ES_CONTINUOUS)
                break
            if mode == MODE_SHIELD:
                # Hold both system and display wake locks so Windows does not
                # enter Modern Standby (which drops Wi-Fi and pauses tasks)
                # while the pure-black overlay is shielding the screen.
                _set_thread_state(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
                )
                outcome = _run_shield(shield)
                shield.close()
                if outcome in {"dismissed", "failed"}:
                    # Keep the tray checkmark honest without clobbering a
                    # concurrent switch to another mode.
                    write_state(only_if_mode=MODE_SHIELD, mode=MODE_NONE)
                    if current_mode() == MODE_NONE:
                        break
                continue
            if mode == MODE_AWAKE:
                shield.close()
                _set_thread_state(
                    ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
                )
                time.sleep(POLL_SECONDS)
                continue
            # autosleep
            shield.close()
            _set_thread_state(ES_CONTINUOUS)
            now = time.monotonic()
            if now - last_status_poll >= STATUS_POLL_SECONDS:
                last_status_poll = now
                busy = backend_busy()
                if busy is None:
                    log("runtime status unavailable; stay awake")
                    idle_started = None
                elif busy:
                    idle_started = None
                elif idle_started is None:
                    idle_started = now
                    log("tasks idle; counting down")
                else:
                    waited = now - idle_started
                    if waited >= idle_seconds_setting():
                        log(f"idle {waited:.0f}s >= threshold; sleeping")
                        write_state(
                            only_if_mode=MODE_AUTOSLEEP,
                            mode=MODE_NONE,
                            last_sleep_at=time.strftime("%Y-%m-%d %H:%M:%S"),
                        )
                        if sleep_now():
                            break
                        idle_started = now
            time.sleep(POLL_SECONDS)
    finally:
        shield.close()
        _set_thread_state(ES_CONTINUOUS)
        log("daemon exit")
        _close_handle(handle)
    return 0


def ensure_daemon() -> None:
    handle, already = _mutex_handle()
    _close_handle(handle)
    if already:
        return
    pythonw = Path(sys.executable)
    candidates = [pythonw.with_name("pythonw.exe"), pythonw]
    exe = next((path for path in candidates if path.exists()), pythonw)
    try:
        subprocess.Popen(
            [str(exe), str(Path(__file__).resolve()), "daemon"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        log("daemon spawned")
    except Exception as exc:
        log(f"daemon spawn failed: {exc}")


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "status"
    if command == "daemon":
        return run_daemon()
    if command == "set":
        mode = (argv[2] if len(argv) > 2 else "").strip().lower()
        if mode not in MODES:
            print(f"unknown mode: {mode!r}; expected one of {', '.join(MODES)}")
            return 2
        idle = None
        if "--idle-seconds" in argv:
            try:
                idle = int(argv[argv.index("--idle-seconds") + 1])
            except (IndexError, ValueError):
                idle = None
        updates = {"mode": mode}
        if idle is not None:
            updates["idle_seconds"] = idle
        write_state(**updates)
        if mode == MODE_NONE:
            print("mode: none")
            return 0
        ensure_daemon()
        print(f"mode: {mode}")
        return 0
    if command == "status":
        print(json.dumps(read_state(), ensure_ascii=False, indent=2))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
