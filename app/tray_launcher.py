# -*- coding: utf-8 -*-
from __future__ import annotations

import ctypes
import argparse
import os
import socket
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit

import win32api
import win32con
import win32event
import win32gui
import win32process
import winerror
import dotenv
import psutil

from python_runtime import configure_agent_python_environment, preferred_python
from desktop_notify import show_desktop_notification
from platform_lifecycle import request_webui_activation
from proc_flags import NO_WINDOW, hidden_flags
from ui_activation import target_from_query, target_query_params

try:  # Optional capability: a packaging gap must never stop the tray itself.
    import tray_plugins
except Exception:  # pragma: no cover - defensive
    tray_plugins = None  # type: ignore[assignment]


APP_NAME = "Agent \u667a\u80fd\u4f1a\u8bdd\u52a9\u624b"
MSG_STARTING = "\u6b63\u5728\u542f\u52a8 Agent\uff0c\u8bf7\u7a0d\u5019..."
MSG_LOG = "\u7ec8\u7aef\u65e5\u5fd7"
MSG_RUNNING = "Agent \u6258\u76d8\u542f\u52a8\u5668\u5df2\u5728\u8fd0\u884c\uff0c\u6b63\u5728\u6253\u5f00 WebUI..."
MSG_PRESS_ENTER = "\u6309\u56de\u8f66\u9000\u51fa..."
MSG_DETECTED = "\u68c0\u6d4b\u5230 Agent \u5df2\u5728\u8fd0\u884c\uff0c\u63a5\u7ba1\u6258\u76d8\u83dc\u5355\u3002"
MSG_FAILED = "Agent \u542f\u52a8\u5931\u8d25\uff0c\u9000\u51fa\u7801"
MSG_CHECK_LOG = "\u8bf7\u67e5\u770b\u65e5\u5fd7"
MSG_READY = "Agent \u5df2\u542f\u52a8\uff0c\u6b63\u5728\u6253\u5f00 WebUI \u5e76\u6536\u8d77\u7ec8\u7aef\u7a97\u53e3..."
MSG_LOADING = "\u52a0\u8f7d\u4e2d"
MSG_TIMEOUT = "\u7b49\u5f85 Agent \u542f\u52a8\u8d85\u65f6\uff0c\u8bf7\u67e5\u770b\u65e5\u5fd7"
MSG_NOT_READY = "Agent \u5c1a\u672a\u5c31\u7eea\uff0c\u8bf7\u7a0d\u5019\u3002"
MSG_EMPTY_LOG = "Agent \u7ec8\u7aef\u65e5\u5fd7\u5c1a\u672a\u751f\u6210\u3002\n"
TITLE_TERMINAL = "Agent \u7ec8\u7aef\u4fe1\u606f"

MENU_TEXT_WEBUI = "\u6253\u5f00 Agent"
MENU_TEXT_ENV = "\u9ad8\u7ea7\u8bbe\u7f6e"
MENU_TEXT_MCP = "MCP \u914d\u7f6e"
MENU_TEXT_TERMINAL = "\u8fd0\u884c\u65e5\u5fd7"
MENU_TEXT_RESTART = "\u91cd\u542f"
MENU_TEXT_UPDATE = "\u66f4\u65b0"
MENU_TEXT_EXIT = "\u9000\u51fa Agent"

# Disabled by default: updating and restarting can interrupt active work.
TRAY_LIFECYCLE_MENU_ENV_VAR = "MYAGENT_TRAY_SHOW_UPDATE_RESTART"
_TRUE_ENV_VALUES = {"1", "true", "yes", "on"}

MSG_RESTART_CONFIRM = "\u91cd\u542f\u4f1a\u4e2d\u65ad\u5f53\u524d\u6b63\u5728\u8fd0\u884c\u7684\u4efb\u52a1\uff0c\u662f\u5426\u7ee7\u7eed\uff1f"
MSG_RESTARTING = "\u6b63\u5728\u91cd\u542f Agent..."
MSG_RESTARTED = "Agent \u5df2\u91cd\u542f\u3002"
MSG_RESTART_FAILED = "Agent \u91cd\u542f\u5931\u8d25\uff0c\u8bf7\u67e5\u770b\u7ec8\u7aef\u65e5\u5fd7\u3002"
MSG_UNEXPECTED_EXIT = "Agent \u540e\u7aef\u5f02\u5e38\u9000\u51fa\uff0c\u6b63\u5728\u81ea\u52a8\u6062\u590d..."
MSG_CRASH_LOOP_STOPPED = "Agent \u5728\u77ed\u65f6\u95f4\u5185\u591a\u6b21\u5f02\u5e38\u9000\u51fa\uff0c\u5df2\u505c\u6b62\u81ea\u52a8\u91cd\u542f\u3002"
MSG_UPDATE_CONFIRM = (
    "\u66f4\u65b0\u4f1a\u4e2d\u65ad\u5f53\u524d\u4efb\u52a1\uff0c\u5e76\u4ece Git \u8fdc\u7a0b\u62c9\u53d6\u6700\u65b0\u4ee3\u7801\u540e\u81ea\u52a8\u91cd\u542f\u3002\n\n"
    "\u672c\u5730\u4fee\u6539\u4e0d\u4f1a\u88ab\u5f3a\u5236\u8986\u76d6\u3002\u662f\u5426\u7ee7\u7eed\uff1f"
)
MSG_OPERATION_BUSY = "Agent \u6b63\u5728\u6267\u884c\u91cd\u542f\u6216\u66f4\u65b0\uff0c\u8bf7\u7a0d\u5019\u3002"

HOST = "127.0.0.1"


def _env_port() -> int:
    """桌面版/多实例：允许用 MYAGENT_SERVER_PORT 覆盖端口，默认 8192。"""

    try:
        return int(os.getenv("MYAGENT_SERVER_PORT") or 8192)
    except (TypeError, ValueError):
        return 8192


PORT = _env_port()
BASE_URL = f"http://{HOST}:{PORT}"
WM_TRAY = win32con.WM_USER + 20
WM_RESTORE_TRAY = win32con.WM_USER + 21
WM_RESTART_AGENT = win32con.WM_USER + 22
TASKBAR_CREATED = win32gui.RegisterWindowMessage("TaskbarCreated")

MENU_OPEN_WEBUI = 1001
MENU_OPEN_ENV = 1002
MENU_OPEN_MCP = 1003
MENU_VIEW_TERMINAL = 1004
MENU_EXIT = 1005
MENU_RESTART = 1006
MENU_UPDATE = 1007

# Plugin-contributed entries occupy a fixed, otherwise unused command range.
MENU_PLUGIN_BASE = 2000
MENU_PLUGIN_LIMIT = tray_plugins.MAX_TRAY_ACTIONS if tray_plugins else 0

SW_HIDE = 0
SW_SHOW = 5
CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6
GRACEFUL_STOP_TIMEOUT_SECONDS = 2
UNEXPECTED_EXIT_RESTART_LIMIT = 3
UNEXPECTED_EXIT_WINDOW_SECONDS = 60
UNEXPECTED_EXIT_POLL_SECONDS = 0.5
# Collapse accidental double-clicks without making a failed asynchronous
# browser launch suppress explicit retries for several seconds. Startup now has
# one launch owner, so this guard no longer needs to mask a cross-thread race.
UI_OPEN_DEDUPE_SECONDS = 1.5
# The backend can briefly be unable to answer while synchronous startup or
# session-index work occupies its event loop.  The old 0.8 second request
# timeout routinely expired even though /api/ui-activation eventually returned
# 200, which made the launcher open a duplicate page.  Keep this bounded, but
# long enough to survive those short stalls.
UI_ACTIVATION_TIMEOUT_SECONDS = 2.5
UI_TAB_SELECT_TIMEOUT_SECONDS = 4.0

ROOT = Path(__file__).resolve().parents[1]
PYTHON_EXE = preferred_python(ROOT)
MAIN_PY = ROOT / "app" / "main.py"
LOG_DIR = ROOT / "logs"
LOG_FILE = LOG_DIR / "agent_terminal.log"
PYTHONW_EXE = preferred_python(ROOT, windowed=True)
COLORED_LOG_VIEWER = ROOT / "app" / "colored_log_viewer.ps1"
UPDATER_PY = ROOT / "app" / "agent_updater.py"
TRAY_ICON_FILE = ROOT / "app" / "assets" / "sugar_tray.ico"
TRAY_ENV_FILE = ROOT / "app" / ".env"
WINDOW_CLASS_NAME = "MyAgentTrayLauncherWindow"


def _tray_lifecycle_menu_enabled() -> bool:
    """Return whether the tray's update and restart menu items should be shown.

    Read the app .env for every popup so a change saved through Advanced
    Settings takes effect without having to restart the tray launcher.
    """
    raw = os.getenv(TRAY_LIFECYCLE_MENU_ENV_VAR, "0")
    env_file = TRAY_ENV_FILE
    if env_file.is_file():
        try:
            configured = dotenv.dotenv_values(env_file).get(TRAY_LIFECYCLE_MENU_ENV_VAR)
            if configured is not None:
                raw = configured
        except OSError as exc:
            _append_log(f"Unable to read tray menu setting from {env_file}: {exc}")
    return str(raw or "").strip().lower() in _TRUE_ENV_VALUES


def _append_log(line: str = "") -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8", buffering=1) as f:
        f.write(line + "\n")


def _reset_log() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text("", encoding="utf-8")


def _is_port_listening() -> bool:
    try:
        with socket.create_connection((HOST, PORT), timeout=0.4):
            return True
    except OSError:
        return False


def _webui_browser_url(
    path: str, refresh: bool = False, session: str = "", target: dict | None = None,
) -> str:
    parts = urlsplit(f"{BASE_URL}{path}")
    query = parts.query
    params = {}
    if session:
        params["session"] = session
    params.update(target_query_params(target))
    if refresh:
        params["_"] = str(int(time.time()))
    if params:
        query += ("&" if query else "") + urlencode(params)
    return urlunsplit(parts._replace(query=query))


def _activation_browser_path(session: str = "", target: dict | None = None) -> str:
    params = {}
    if session:
        params["session"] = session
    params.update(target_query_params(target))
    return "/" + (f"?{urlencode(params)}" if params else "")


def _open_url_in_browser(path: str = "/", refresh: bool = True) -> None:
    url = _webui_browser_url(path, refresh)
    try:
        os.startfile(url)
    except OSError:
        webbrowser.open(url, new=0, autoraise=True)


def _request_existing_ui_activation(
    path: str = "/", session: str = "", target: dict | None = None,
) -> bool:
    """Ask a live WebUI page to foreground itself instead of opening a duplicate."""

    options = {
        "base_url": BASE_URL,
        "session": session,
        "timeout": UI_ACTIVATION_TIMEOUT_SECONDS,
    }
    if target:
        options["target"] = target
    return request_webui_activation(path, **options)


def _request_webui_activation_with_retry(
    path: str = "/", session: str = "", target: dict | None = None,
) -> bool:
    """Try the activation heartbeat twice before trusting a negative answer.

    A transient hiccup (backend busy or just restarting) used to look
    identical to "no page is open" and sent notification clicks straight to a
    fresh browser tab while the real page stayed open.
    """

    for attempt in range(2):
        if target:
            reused = _request_existing_ui_activation(path, session=session, target=target)
        else:
            reused = _request_existing_ui_activation(path, session=session)
        if reused:
            return True
        if attempt == 0:
            time.sleep(0.15)
    return False


def _activation_from_protocol_uri(raw_uri: str) -> dict:
    """Extract a session and optional plugin/settings target from a notify URI."""
    import re as _re
    from urllib.parse import parse_qs, urlparse

    try:
        query = urlparse(str(raw_uri or "")).query
        values = parse_qs(query).get("session") or []
    except ValueError:
        return {"session": "", "target": None}
    candidate = str(values[0] if values else "").strip()
    return {
        "session": _re.sub(r"[^A-Za-z0-9\-]", "", candidate)[:64],
        "target": target_from_query(query),
    }


def _session_from_protocol_uri(raw_uri: str) -> str:
    """Backward-compatible session-only view of a notification URI."""

    return _activation_from_protocol_uri(raw_uri)["session"]


def _bring_window_to_foreground(hwnd: int) -> bool:
    """Raise ``hwnd`` to the foreground, verifying the system actually did it.

    Escalates because the tray is a background process and Windows' foreground
    lock commonly rejects a plain SetForegroundWindow from one:
      1. SetForegroundWindow (allowed right after a user interaction).
      2. SwitchToThisWindow (explicitly designed for programmatic switching).
      3. A transient ALT key press, which makes Windows grant foreground
         rights to this process — without touching window state.

    Never state-changing: an already-foreground window is a strict no-op, and
    the fallbacks above only raise — a window must never be sent backwards
    (the previous minimize/restore hammer did exactly that).
    """
    try:
        if int(win32gui.GetForegroundWindow() or 0) == int(hwnd):
            return True  # already foreground: strict no-op
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        pass
    if int(win32gui.GetForegroundWindow() or 0) == int(hwnd):
        return True
    try:
        import ctypes

        ctypes.windll.user32.SwitchToThisWindow(int(hwnd), True)
    except Exception:
        pass
    if int(win32gui.GetForegroundWindow() or 0) == int(hwnd):
        return True
    try:
        import ctypes

        user32 = ctypes.windll.user32
        KEYEVENTF_KEYUP = 0x0002
        VK_MENU = 0x12
        user32.keybd_event(VK_MENU, 0, 0, 0)  # ALT down
        try:
            win32gui.SetForegroundWindow(hwnd)
        finally:
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)  # ALT up
    except Exception:
        pass
    return int(win32gui.GetForegroundWindow() or 0) == int(hwnd)


_BROWSER_WINDOW_CLASSES = {"Chrome_WidgetWin_1", "MozillaWindowClass"}
_BROWSER_PROCESS_NAMES = {"msedge.exe", "chrome.exe", "firefox.exe"}


def _visible_browser_windows() -> list[int]:
    """Visible browser windows, excluding similarly-classed desktop apps."""

    matches: list[int] = []

    def collect(hwnd, _extra):
        try:
            class_name = str(win32gui.GetClassName(hwnd) or "")
            if not win32gui.IsWindowVisible(hwnd) or class_name not in _BROWSER_WINDOW_CLASSES:
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if psutil.Process(pid).name().lower() in _BROWSER_PROCESS_NAMES:
                matches.append(int(hwnd))
        except (win32gui.error, psutil.Error, OSError):
            return True
        return True

    try:
        win32gui.EnumWindows(collect, None)
    except win32gui.error:
        pass
    return matches


def _visible_webui_windows() -> list[int]:
    """Browser windows whose selected tab title contains a WebUI keyword."""

    matches: list[int] = []
    for hwnd in _visible_browser_windows():
        try:
            title = str(win32gui.GetWindowText(hwnd) or "")
            if "General Agent" in title or "SugarAgent" in title:
                matches.append(hwnd)
        except win32gui.error:
            continue
    return matches


def _focus_existing_webui_window() -> bool:
    """Foreground a browser already showing a keyword-matched WebUI tab."""

    for hwnd in _visible_webui_windows():
        if _bring_window_to_foreground(hwnd):
            return True
    return False


def _select_webui_browser_tab() -> int:
    """Select the first keyword-matched browser tab, without scanning URLs.

    Only matching tabs are selected. Other tabs are never cycled through just
    to inspect their addresses.
    """

    handles = _visible_browser_windows()
    if not handles:
        return 0
    handle_list = ",".join(str(int(hwnd)) for hwnd in handles)
    script = rf"""
Add-Type -AssemblyName UIAutomationClient
$handles = @({handle_list})
$tabCondition = New-Object System.Windows.Automation.PropertyCondition(
    [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
    [System.Windows.Automation.ControlType]::TabItem
)
foreach ($rawHandle in $handles) {{
    try {{
        $window = [System.Windows.Automation.AutomationElement]::FromHandle(
            [IntPtr][int64]$rawHandle
        )
        if ($null -eq $window) {{ continue }}
        $tabs = $window.FindAll(
            [System.Windows.Automation.TreeScope]::Descendants,
            $tabCondition
        )
        foreach ($tab in $tabs) {{
            $name = [string]$tab.Current.Name
            if ($name -notmatch 'General Agent|SugarAgent') {{ continue }}
            $pattern = $tab.GetCurrentPattern(
                [System.Windows.Automation.SelectionItemPattern]::Pattern
            )
            $pattern.Select()
            try {{ $tab.SetFocus() }} catch {{}}
            [Console]::Out.WriteLine([string]$rawHandle)
            exit 0
        }}
    }} catch {{}}
}}
exit 1
"""
    try:
        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                script,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=UI_TAB_SELECT_TIMEOUT_SECONDS,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _append_log(f"WebUI tab selection unavailable: {type(exc).__name__}: {exc}")
        return 0
    if completed.returncode != 0:
        return 0
    try:
        return int(str(completed.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        return 0


def _focus_existing_webui_tab() -> bool:
    """Focus a keyword-matched tab in a verified browser window."""

    if _focus_existing_webui_window():
        return True
    hwnd = _select_webui_browser_tab()
    if not hwnd:
        return False
    if _bring_window_to_foreground(hwnd):
        _append_log("UI activation: selected and focused existing WebUI browser tab")
        return True
    return False


def _find_existing_tray_window() -> int:
    try:
        return int(win32gui.FindWindow(WINDOW_CLASS_NAME, None) or 0)
    except win32gui.error:
        return 0


def _notify_existing_instance(open_browser: bool = True) -> bool:
    hwnd = _find_existing_tray_window()
    if not hwnd:
        return False
    try:
        win32gui.PostMessage(hwnd, WM_RESTORE_TRAY, int(bool(open_browser)), 0)
        return True
    except win32gui.error as exc:
        _append_log(f"Unable to notify existing tray launcher: {exc}")
        return False


def _activate_webui_from_external(session: str = "", target: dict | None = None) -> bool:
    """Reuse a live WebUI for notification/protocol activation when possible.

    ``session`` deep-links the activation: an already-open page navigates to
    that conversation (through the activation heartbeat channel); a fresh
    browser window opens with ``/?session=...``.  ``target`` additionally
    opens a plugin page or settings tab after the page becomes visible.
    """

    session = str(session or "").strip()
    # The resident launcher owns the strongest activation path: it signals the
    # browser page through the backend and then foregrounds the browser window.
    # Its tray IPC cannot carry a session or plugin target, so targeted jumps
    # bypass it.
    if not session and not target and _notify_existing_instance(open_browser=True):
        return True
    # Direct backend launches may not have a tray process. Reuse the same page
    # heartbeat contract before falling back to the default browser handler.
    # Focus must verify success: a reused page inside an unfocusable host
    # (embedded automation browser) falls through to a real browser window.
    reused = _request_webui_activation_with_retry("/", session=session, target=target)
    if (reused or (not session and not target)) and _focus_existing_webui_tab():
        return True
    _append_log(
        f"UI activation: no keyword-matched, focusable browser tab (reused={reused}); "
        f"opening a browser page (session={session or '-'})"
    )
    _open_url_in_browser(
        _activation_browser_path(session, target),
        refresh=False,
    )
    return False


def _request_existing_restart() -> bool:
    hwnd = _find_existing_tray_window()
    if not hwnd:
        return False
    try:
        win32gui.PostMessage(hwnd, WM_RESTART_AGENT, 0, 0)
        return True
    except win32gui.error as exc:
        _append_log(f"Unable to request Agent restart: {exc}")
        return False


def _stop_listener_on_port() -> None:
    """A port number is not evidence that a process belongs to this launcher."""
    raise RuntimeError(f"Port {PORT} is occupied without a known tray owner; no process was terminated")


def _spawn_daemon() -> None:
    daemon_python = PYTHONW_EXE
    env = os.environ.copy()
    configure_agent_python_environment(env, ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    subprocess.Popen(
        [str(daemon_python), str(Path(__file__).resolve()), "--daemon"],
        cwd=str(ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
    )


def run_starter() -> int:
    print("=" * 50)
    print(f"              {APP_NAME}")
    print("=" * 50)
    print(MSG_STARTING)
    print(f"{MSG_LOG}: {LOG_FILE}")

    if not MAIN_PY.exists():
        print(f"Missing: {MAIN_PY}")
        input(MSG_PRESS_ENTER)
        return 1

    if _is_port_listening():
        # Repeated launches request user confirmation from the owning tray.
        # An unknown port owner must never be killed as a stale backend.
        if _request_existing_restart():
            # The resident tray owns the restart and its _start_agent() path
            # already auto-opens/reuses the UI. Sending a second restore
            # request here races that worker and creates duplicate windows.
            notice = "已发送重启请求，请在应用中确认。"
            print(notice)
            _append_log(notice)
            return 0
        try:
            _stop_listener_on_port()
        except RuntimeError as exc:
            print(str(exc))
            _append_log(str(exc))
            return 1
        stop_deadline = time.monotonic() + 5
        while _is_port_listening() and time.monotonic() < stop_deadline:
            time.sleep(0.1)

    _reset_log()
    _append_log("=" * 50)
    _append_log(f"              {APP_NAME}")
    _append_log("=" * 50)
    _append_log(MSG_STARTING)
    _append_log(f"{MSG_LOG}: {LOG_FILE}")

    _spawn_daemon()

    deadline = time.monotonic() + 120
    dots = 0
    while time.monotonic() < deadline:
        if _is_port_listening():
            print(f"\n{MSG_READY}")
            _append_log(MSG_READY)
            # The daemon tray's auto-open worker is the single owner of the
            # initial browser launch.
            return 0
        print("." if dots else MSG_LOADING, end="", flush=True)
        dots = (dots + 1) % 24
        time.sleep(0.5)

    print(f"\n{MSG_TIMEOUT}: {LOG_FILE}")
    _append_log(f"{MSG_TIMEOUT}: {LOG_FILE}")
    input(MSG_PRESS_ENTER)
    return 1


class TrayLauncher:
    def __init__(self) -> None:
        self.hwnd = None
        self.hicon = None
        self.proc = None
        self.exiting = False
        self.lifecycle_busy = False
        self._lifecycle_lock = threading.Lock()
        self._ui_open_lock = threading.Lock()
        self._last_ui_open_at = None
        self._tray_action_map = {}
        self._watchdog_thread = None
        self.mutex = win32event.CreateMutex(None, True, "MyAgentTrayLauncher")
        self.already_running = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS
        self.console_hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        self._ctrl_handler = self._make_ctrl_handler()
        ctypes.windll.kernel32.SetConsoleCtrlHandler(self._ctrl_handler, True)

    def run(self) -> int:
        if self.already_running:
            _append_log(MSG_RUNNING)
            if not _notify_existing_instance(open_browser=True):
                _open_url_in_browser("/", refresh=False)
            return 0
        if not self._check_files():
            return 1

        self._create_window()
        self._add_tray_icon()
        if self._is_listening():
            _append_log(MSG_DETECTED)
        else:
            self._start_agent()
        self._watch_startup()
        self._start_process_watchdog()
        win32gui.PumpMessages()
        return 0

    def _print_banner(self) -> None:
        print("=" * 50)
        print(f"              {APP_NAME}")
        print("=" * 50)
        print(MSG_STARTING)
        print(f"{MSG_LOG}: {LOG_FILE}")

    def _check_files(self) -> bool:
        ok = True
        if not PYTHON_EXE.exists():
            print(f"Missing: {PYTHON_EXE}")
            ok = False
        if not MAIN_PY.exists():
            print(f"Missing: {MAIN_PY}")
            ok = False
        return ok

    def _create_window(self) -> None:
        message_map = {
            WM_TRAY: self._on_tray,
            WM_RESTORE_TRAY: self._on_restore_tray,
            WM_RESTART_AGENT: self._on_external_restart,
            TASKBAR_CREATED: self._on_taskbar_created,
            win32con.WM_COMMAND: self._on_command,
            win32con.WM_DESTROY: self._on_destroy,
        }
        wnd_class = win32gui.WNDCLASS()
        wnd_class.hInstance = win32api.GetModuleHandle(None)
        wnd_class.lpszClassName = WINDOW_CLASS_NAME
        wnd_class.lpfnWndProc = message_map
        try:
            win32gui.RegisterClass(wnd_class)
        except win32gui.error:
            pass
        self.hwnd = win32gui.CreateWindow(
            wnd_class.lpszClassName,
            APP_NAME,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            wnd_class.hInstance,
            None,
        )

    def _add_tray_icon(self) -> None:
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 0))
        except win32gui.error:
            pass
        if self.hicon:
            try:
                win32gui.DestroyIcon(self.hicon)
            except win32gui.error:
                pass
            self.hicon = None
        self.hicon = self._create_icon()
        nid = (
            self.hwnd,
            0,
            win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
            WM_TRAY,
            self.hicon,
            APP_NAME,
        )
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        except win32gui.error as exc:
            _append_log(f"Unable to add tray icon: {exc}")
            raise

    def _create_icon(self) -> int:
        if not TRAY_ICON_FILE.exists():
            _append_log(f"Missing tray icon: {TRAY_ICON_FILE}")
            return win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
        return win32gui.LoadImage(
            0,
            str(TRAY_ICON_FILE),
            win32con.IMAGE_ICON,
            0,
            0,
            win32con.LR_LOADFROMFILE | win32con.LR_DEFAULTSIZE,
        )

    def _start_agent(self) -> None:
        if self.exiting:
            raise RuntimeError("Agent launcher is exiting")
        from lifecycle_supervisor import RestartMailbox
        if not getattr(self, "_restart_mailbox", None):
            self._restart_mailbox = RestartMailbox()
            self._restart_mailbox.start_heartbeat()
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log = LOG_FILE.open("a", encoding="utf-8", buffering=1)
        log.write("\n" + "=" * 80 + "\n")
        log.write(time.strftime("Agent started by tray launcher at %Y-%m-%d %H:%M:%S\n"))
        env = os.environ.copy()
        configure_agent_python_environment(env, ROOT)
        env["PYTHONIOENCODING"] = "utf-8"
        env["OPEN_BROWSER"] = "0"
        env["MYAGENT_TRAY_PID"] = str(os.getpid())
        env["MYAGENT_SUPERVISOR_PID"] = str(os.getpid())
        env["MYAGENT_SERVER_PORT"] = str(PORT)
        operation = getattr(self, "_pending_restart_operation", None)
        env.update(self._restart_mailbox.environment(operation=operation))
        self._backend_instance_id = env["MYAGENT_LIFECYCLE_INSTANCE_ID"]
        try:
            self.proc = subprocess.Popen(
                [str(PYTHON_EXE), str(MAIN_PY)],
                cwd=str(ROOT),
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                # 后端自身必须没有可见控制台：托盘由 pythonw 运行，缺这个标志
                # Windows 会给 main.py 新建一个可见控制台窗口。
                creationflags=hidden_flags(new_process_group=True),
            )
        finally:
            log.close()
        threading.Thread(
            target=self._auto_open_webui_when_ready,
            name="agent-auto-open-webui",
            daemon=True,
        ).start()

    def _auto_open_webui_when_ready(self) -> None:
        """Open the WebUI once the launched Agent port starts listening.

        The spawned Agent runs with OPEN_BROWSER=0 (the tray owns UI
        launch), so without this the frontend stays closed after every
        tray-driven start.  ``_open_url`` reuses the activation path, so an
        already-open page is foregrounded instead of duplicated.
        """
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            if self.exiting:
                return
            if self._backend_ready():
                try:
                    self._open_url("/", refresh=True)
                except Exception as exc:
                    _append_log(f"Tray auto-open error: {exc}")
                return
            time.sleep(0.5)

    def _start_process_watchdog(self) -> None:
        if self._watchdog_thread and self._watchdog_thread.is_alive():
            return
        self._watchdog_thread = threading.Thread(
            target=self._watch_agent_process,
            name="agent-process-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watch_agent_process(self) -> None:
        """Boundedly restart a backend that exits outside a lifecycle action."""

        restart_times: list[float] = []
        recovery_pending = False
        while not self.exiting:
            time.sleep(UNEXPECTED_EXIT_POLL_SECONDS)
            self._poll_restart_requests()
            proc = self.proc
            if not recovery_pending and (proc is None or proc.poll() is None):
                continue
            if not self._claim_lifecycle_action():
                continue
            try:
                if self.exiting or self.proc is not proc:
                    continue
                now = time.monotonic()
                restart_times = [
                    stamp
                    for stamp in restart_times
                    if now - stamp <= UNEXPECTED_EXIT_WINDOW_SECONDS
                ]
                if len(restart_times) >= UNEXPECTED_EXIT_RESTART_LIMIT:
                    _append_log(
                        f"{MSG_CRASH_LOOP_STOPPED} last_exit_code={getattr(proc, 'returncode', 'spawn_failed')}"
                    )
                    if proc is not None and proc.poll() is None:
                        self._stop_agent()
                    self.proc = None
                    return
                restart_times.append(now)
                attempt = len(restart_times)
                _append_log(
                    f"{MSG_UNEXPECTED_EXIT} exit_code={getattr(proc, 'returncode', 'spawn_failed')} "
                    f"attempt={attempt}/{UNEXPECTED_EXIT_RESTART_LIMIT}"
                )
                if proc is not None and proc.poll() is None:
                    self._stop_agent()
                self.proc = None
                if self._is_listening():
                    _append_log(
                        "Unexpected backend exit was already replaced by another listener."
                    )
                    continue
                time.sleep(min(2.0, 0.25 * (2 ** (attempt - 1))))
                if self.exiting:
                    return
                self._start_agent()
                if self._watch_startup():
                    recovery_pending = False
                    _append_log(
                        f"Agent auto-recovery succeeded pid={self.proc.pid if self.proc else 'unknown'}"
                    )
                else:
                    recovery_pending = True
                    _append_log("Agent auto-recovery start failed.")
            except Exception as exc:
                recovery_pending = True
                _append_log(
                    f"Agent auto-recovery failed: {type(exc).__name__}: {exc}"
                )
            finally:
                with self._lifecycle_lock:
                    self.lifecycle_busy = False

    def _watch_startup(self) -> bool:
        deadline = time.monotonic() + 120
        dots = 0
        while time.monotonic() < deadline:
            if self.proc and self.proc.poll() is not None:
                _append_log(f"{MSG_FAILED}: {self.proc.returncode}")
                _append_log(f"{MSG_CHECK_LOG}: {LOG_FILE}")
                return False
            if self._backend_ready():
                _append_log(MSG_READY)
                return True
            dots = (dots + 1) % 24
            time.sleep(0.5)
        _append_log(f"{MSG_TIMEOUT}: {LOG_FILE}")
        return False

    def _is_listening(self) -> bool:
        return _is_port_listening()

    def _backend_ready(self) -> bool:
        from lifecycle_supervisor import backend_ready
        instance_id = getattr(self, "_backend_instance_id", "")
        return bool(instance_id and backend_ready(BASE_URL, instance_id))

    def _poll_restart_requests(self) -> None:
        mailbox = getattr(self, "_restart_mailbox", None)
        if mailbox is None or not self._claim_lifecycle_action():
            return
        try:
            operation = mailbox.tick()
            if not operation:
                return
            operation = mailbox.prepare(operation, BASE_URL)
            if operation:
                self._pending_restart_operation = operation
                self._restart_agent_worker()
        except Exception as exc:
            _append_log(f"Restart mailbox failed: {exc}")
        finally:
            with self._lifecycle_lock:
                self.lifecycle_busy = False

    def _on_tray(self, hwnd, msg, wparam, lparam):
        try:
            if lparam == win32con.WM_LBUTTONDBLCLK:
                self._open_url("/", refresh=True)
            elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                self._show_menu()
        except Exception as exc:
            print(f"Tray handler error: {exc}")
        return True

    def _on_external_restart(self, hwnd, msg, wparam, lparam):
        self._request_restart()
        return 0

    def _on_restore_tray(self, hwnd, msg, wparam, lparam):
        try:
            self._add_tray_icon()
            if int(wparam or 0):
                self._open_url("/", refresh=True)
        except Exception as exc:
            _append_log(f"Tray restore error: {exc}")
        return True

    def _on_taskbar_created(self, hwnd, msg, wparam, lparam):
        try:
            self._add_tray_icon()
        except Exception as exc:
            _append_log(f"Taskbar tray restore error: {exc}")
        return True

    def _show_menu(self) -> None:
        menu = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_OPEN_WEBUI, MENU_TEXT_WEBUI)
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_OPEN_ENV, MENU_TEXT_ENV)
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_OPEN_MCP, MENU_TEXT_MCP)
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_VIEW_TERMINAL, MENU_TEXT_TERMINAL)

            # Plugin-contributed entries stay above the lifecycle block so the
            # fixed host actions keep a predictable position.
            plugin_entries = self._collect_tray_entries()
            if plugin_entries:
                win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
                self._append_plugin_entries(menu, plugin_entries)

            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")

            if _tray_lifecycle_menu_enabled():
                lifecycle_flags = win32con.MF_GRAYED if self.lifecycle_busy else win32con.MF_STRING
                win32gui.AppendMenu(menu, lifecycle_flags, MENU_RESTART, MENU_TEXT_RESTART)
                win32gui.AppendMenu(menu, lifecycle_flags, MENU_UPDATE, MENU_TEXT_UPDATE)
                win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_EXIT, MENU_TEXT_EXIT)

            # Windows renders the default item in bold, giving the primary action
            # a clear visual hierarchy while retaining native theme and DPI support.
            win32gui.SetMenuDefaultItem(menu, MENU_OPEN_WEBUI, 0)
            pos = win32gui.GetCursorPos()
            win32gui.SetForegroundWindow(self.hwnd)
            popup_flags = (
                win32con.TPM_LEFTALIGN
                | win32con.TPM_RIGHTBUTTON
                | win32con.TPM_RETURNCMD
                | win32con.TPM_NONOTIFY
            )
            command = win32gui.TrackPopupMenu(
                menu,
                popup_flags,
                pos[0],
                pos[1],
                0,
                self.hwnd,
                None,
            )
            win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
            if command:
                self._dispatch_command(int(command))
        finally:
            win32gui.DestroyMenu(menu)

    def _on_command(self, hwnd, msg, wparam, lparam):
        self._dispatch_command(win32api.LOWORD(wparam))
        return True

    def _dispatch_command(self, command: int) -> None:
        _append_log(f"Tray menu command selected: {command}")
        if command == MENU_OPEN_WEBUI:
            self._open_url("/", refresh=True)
        elif command == MENU_OPEN_ENV:
            self._open_url("/settings#env", refresh=True)
        elif command == MENU_OPEN_MCP:
            self._open_url("/settings#mcp", refresh=True)
        elif command == MENU_VIEW_TERMINAL:
            self._open_terminal_viewer()
        elif command in self._tray_action_map:
            self._launch_tray_action(self._tray_action_map[command])
        elif command == MENU_RESTART:
            self._request_restart()
        elif command == MENU_UPDATE:
            self._request_update()
        elif command == MENU_EXIT:
            self._exit_agent()

    def _collect_tray_entries(self):
        """Rebuild plugin tray entries on every popup.

        Enabling or disabling a plugin in settings therefore takes effect on the
        next right-click, without restarting the tray supervisor. Checked states
        are re-read from the plugin's own state file for the same reason.
        """

        self._tray_action_map = {}
        if tray_plugins is None:
            return []
        try:
            return tray_plugins.discover_tray_menu(
                ROOT,
                python_exe=str(PYTHON_EXE),
                pythonw_exe=str(PYTHONW_EXE),
            )
        except Exception as exc:  # a broken plugin must not break the menu
            _append_log(f"Tray plugin actions unavailable: {exc}")
            return []

    def _append_plugin_entries(self, menu, entries) -> None:
        """Append flat actions and submenu groups, recording their command ids."""

        mapping = {}
        next_command = MENU_PLUGIN_BASE
        command_cap = MENU_PLUGIN_BASE + MENU_PLUGIN_LIMIT
        for entry in entries:
            if next_command >= command_cap:
                break
            if isinstance(entry, tray_plugins.TrayGroup):
                submenu = win32gui.CreatePopupMenu()
                added = 0
                for child in entry.children:
                    if next_command >= command_cap:
                        break
                    flags = win32con.MF_STRING
                    if child.checked:
                        flags |= win32con.MF_CHECKED
                    win32gui.AppendMenu(submenu, flags, next_command, child.label)
                    mapping[next_command] = child
                    next_command += 1
                    added += 1
                if added:
                    win32gui.AppendMenu(menu, win32con.MF_POPUP, int(submenu), entry.label)
                else:
                    win32gui.DestroyMenu(submenu)
                continue
            flags = win32con.MF_STRING
            if entry.checked:
                flags |= win32con.MF_CHECKED
            win32gui.AppendMenu(menu, flags, next_command, entry.label)
            mapping[next_command] = entry
            next_command += 1
        self._tray_action_map = mapping

    def _launch_tray_action(self, action) -> None:
        try:
            tray_plugins.launch(action)
        except Exception as exc:
            _append_log(
                f"Tray plugin action failed: {action.plugin_id}/{action.item_id}: {exc}"
            )
            self._show_message(f"插件动作启动失败：{action.label}", error=True)
            return
        _append_log(f"Tray plugin action launched: {action.plugin_id}/{action.item_id}")

    def _claim_ui_open_slot(self) -> bool:
        """Return True only for the first browser-launch request in the window.

        This is now only a short double-click/concurrent-notification guard.
        Startup itself has one launch owner: ``_auto_open_webui_when_ready``.
        """
        with self._ui_open_lock:
            now = time.monotonic()
            if (
                self._last_ui_open_at is not None
                and now - self._last_ui_open_at < UI_OPEN_DEDUPE_SECONDS
            ):
                return False
            self._last_ui_open_at = now
            return True

    def _release_ui_open_slot(self) -> None:
        """Release the slot so a failed launch can be retried immediately."""
        with self._ui_open_lock:
            self._last_ui_open_at = None

    def _open_url(
        self, path: str, refresh: bool = False, session: str = "", target: dict | None = None,
    ) -> None:
        if not self._is_listening():
            self._show_console()
            print(MSG_NOT_READY)
            return
        session = str(session or "").strip()
        if path == "/" and _focus_existing_webui_tab():
            if session or target:
                _request_webui_activation_with_retry(path, session=session, target=target)
            return
        activation_reused = (
            path == "/" and _request_webui_activation_with_retry(path, session=session, target=target)
        )
        if activation_reused and _focus_existing_webui_tab():
            return
        if activation_reused:
            # A heartbeat is not proof that a keyword-matched browser tab
            # can be selected and foregrounded (it may be stale or embedded).
            _append_log(
                "WebUI heartbeat found but no keyword-matched, focusable browser tab; "
                "opening a new browser page"
            )
        url = _webui_browser_url(path, refresh, session, target)
        if not self._claim_ui_open_slot():
            _append_log(
                "Duplicate UI open request ignored; the browser was launched a moment ago"
            )
            return
        try:
            self._open_named_browser_window(url)
        except Exception:
            self._release_ui_open_slot()
            raise

    def _open_named_browser_window(self, url: str) -> None:
        _open_url_in_browser(url.replace(BASE_URL, "", 1) or "/", refresh=False)

    def _open_terminal_viewer(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if not LOG_FILE.exists():
            LOG_FILE.write_text(MSG_EMPTY_LOG, encoding="utf-8")
        if COLORED_LOG_VIEWER.exists():
            args = [
                "-NoExit",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(COLORED_LOG_VIEWER),
                "-Path",
                str(LOG_FILE),
            ]
        else:
            log_path = str(LOG_FILE).replace("'", "''")
            ps = (
                "chcp 65001 > $null; "
                "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new(); "
                f"$Host.UI.RawUI.WindowTitle='{TITLE_TERMINAL}'; "
                f"Get-Content -LiteralPath '{log_path}' -Encoding UTF8 -Wait"
            )
            args = ["-NoExit", "-ExecutionPolicy", "Bypass", "-Command", ps]
        subprocess.Popen(
            ["powershell.exe", *args],
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )

    def _hide_console(self) -> None:
        if self.console_hwnd:
            ctypes.windll.user32.ShowWindow(self.console_hwnd, SW_HIDE)

    def _show_console(self) -> None:
        if self.console_hwnd:
            ctypes.windll.user32.ShowWindow(self.console_hwnd, SW_SHOW)
            ctypes.windll.user32.SetForegroundWindow(self.console_hwnd)

    def _confirm(self, message: str) -> bool:
        result = win32gui.MessageBox(
            self.hwnd,
            message,
            APP_NAME,
            win32con.MB_YESNO | win32con.MB_ICONQUESTION | win32con.MB_DEFBUTTON2,
        )
        return result == win32con.IDYES

    def _show_message(self, message: str, *, error: bool = False) -> None:
        title = "SugarAgent 错误" if error else "SugarAgent"
        threading.Thread(
            target=show_desktop_notification,
            args=(title, message),
            name="tray-system-notification",
            daemon=True,
        ).start()

    def _claim_lifecycle_action(self) -> bool:
        with self._lifecycle_lock:
            if self.lifecycle_busy:
                return False
            self.lifecycle_busy = True
            return True

    def _request_restart(self) -> None:
        if self.lifecycle_busy:
            self._show_message(MSG_OPERATION_BUSY)
            return
        def request():
            try:
                from lifecycle_supervisor import request_manual_restart
                request_manual_restart(BASE_URL)
                self._open_url("/", refresh=False)
            except Exception as exc:
                self._show_message(f"无法提交重启确认：{exc}", error=True)
        threading.Thread(target=request, name="agent-restart-request", daemon=True).start()

    def _restart_agent_worker(self) -> None:
        _append_log(MSG_RESTARTING)
        try:
            previous_pid = self.proc.pid if self.proc and self.proc.poll() is None else None
            self._stop_agent()
            operation = getattr(self, "_pending_restart_operation", None)
            if operation:
                self._restart_mailbox.starting(operation)
            self._start_agent()
            if self._watch_startup():
                current_pid = self.proc.pid if self.proc and self.proc.poll() is None else None
                _append_log(f"{MSG_RESTARTED} old_pid={previous_pid} new_pid={current_pid}")
                self._show_message(MSG_RESTARTED)
            else:
                operation = getattr(self, "_pending_restart_operation", None)
                if operation:
                    self._restart_mailbox.fail(operation, "新服务未能通过实例就绪检查")
                self._show_message(MSG_RESTART_FAILED, error=True)
        except Exception as exc:
            operation = getattr(self, "_pending_restart_operation", None)
            if operation:
                self._restart_mailbox.fail(operation, exc)
            _append_log(f"{MSG_RESTART_FAILED} {type(exc).__name__}: {exc}")
            self._show_message(MSG_RESTART_FAILED, error=True)
        finally:
            self._pending_restart_operation = None
            with self._lifecycle_lock:
                self.lifecycle_busy = False

    def _request_update(self) -> None:
        if self.lifecycle_busy:
            self._show_message(MSG_OPERATION_BUSY)
            return
        if not UPDATER_PY.exists():
            self._show_message(f"Missing: {UPDATER_PY}", error=True)
            return
        if not self._confirm(MSG_UPDATE_CONFIRM):
            return
        if not self._claim_lifecycle_action():
            self._show_message(MSG_OPERATION_BUSY)
            return

        env = os.environ.copy()
        configure_agent_python_environment(env, ROOT)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            subprocess.Popen(
                [
                    str(PYTHON_EXE),
                    str(UPDATER_PY),
                    "--root",
                    str(ROOT),
                    "--launcher-pid",
                    str(os.getpid()),
                ],
                cwd=str(ROOT),
                env=env,
                creationflags=subprocess.CREATE_NEW_CONSOLE | subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except Exception as exc:
            with self._lifecycle_lock:
                self.lifecycle_busy = False
            _append_log(f"Unable to launch updater: {type(exc).__name__}: {exc}")
            self._show_message("\u65e0\u6cd5\u542f\u52a8\u66f4\u65b0\u7a0b\u5e8f\uff0c\u8bf7\u67e5\u770b\u7ec8\u7aef\u65e5\u5fd7\u3002", error=True)
            return

        self._exit_agent()

    def _exit_agent(self) -> None:
        self.exiting = True
        try:
            self._stop_agent()
        except (RuntimeError, OSError) as exc:
            _append_log(f"Exit cleanup could not stop the listener: {exc}")
        finally:
            if getattr(self, "_restart_mailbox", None):
                self._restart_mailbox.close()
            win32gui.DestroyWindow(self.hwnd)

    def _stop_agent(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(CTRL_BREAK_EVENT)
                self.proc.wait(timeout=GRACEFUL_STOP_TIMEOUT_SECONDS)
            except Exception:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    try:
                        self.proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
        elif self._is_listening():
            raise RuntimeError(f"无法确认端口 {PORT} 的进程身份，未终止该监听进程")
        self.proc = None
        if not self._wait_until_port_stops(timeout_seconds=5):
            raise RuntimeError(f"Port {PORT} is still listening after stopping Agent.")

    def _wait_until_port_stops(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if not self._is_listening():
                return True
            time.sleep(0.2)
        return not self._is_listening()

    def _stop_process_on_port(self) -> None:
        _stop_listener_on_port()

    def _on_destroy(self, hwnd, msg, wparam, lparam):
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 0))
        except win32gui.error:
            pass
        if self.hicon:
            win32gui.DestroyIcon(self.hicon)
        win32gui.PostQuitMessage(0)
        return True

    def _make_ctrl_handler(self):
        def handler(ctrl_type):
            if ctrl_type in (
                CTRL_C_EVENT,
                CTRL_BREAK_EVENT,
                CTRL_CLOSE_EVENT,
                CTRL_LOGOFF_EVENT,
                CTRL_SHUTDOWN_EVENT,
            ):
                if not self.exiting:
                    self._hide_console()
                    return True
            return False

        return ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)(handler)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--activate-ui", action="store_true")
    parser.add_argument("protocol_uri", nargs="?", default="")
    args, _ = parser.parse_known_args()
    try:
        if args.activate_ui:
            activation = _activation_from_protocol_uri(args.protocol_uri)
            _activate_webui_from_external(
                session=activation["session"], target=activation["target"],
            )
            raise SystemExit(0)
        if args.daemon:
            raise SystemExit(TrayLauncher().run())
        raise SystemExit(run_starter())
    except SystemExit:
        raise
    except Exception as exc:
        _append_log(f"Tray launcher fatal error: {type(exc).__name__}: {exc}")
        raise
