import json
import sys
from pathlib import Path

from app.tray_plugins import (
    MAX_TRAY_ACTIONS,
    TrayGroup,
    discover_tray_actions,
    discover_tray_menu,
)
from app.tray_slot import parse_tray_rows


def _project(tmp_path: Path, *, plugin_id: str = "demo", tier: str = "extension",
             enabled=None, command=None, extra_plugins: int = 0) -> Path:
    """Build a throwaway project with one manifest-driven plugin."""

    app_dir = tmp_path / "app"
    (app_dir / "plugins").mkdir(parents=True)
    (app_dir / "plugins" / "tiers.json").write_text(
        json.dumps({"tiers": {tier: [plugin_id]}}), encoding="utf-8"
    )
    config_dir = tmp_path / ".config"
    config_dir.mkdir()
    if enabled is not None:
        (config_dir / "plugins-state.json").write_text(
            json.dumps({"plugins": {plugin_id: {"enabled": enabled}}}), encoding="utf-8"
        )

    def write_plugin(ident: str) -> None:
        root = tmp_path / "plugins" / ident
        (root / ".myagent-plugin").mkdir(parents=True)
        (root / "scripts").mkdir()
        (root / "scripts" / "run.ps1").write_text("# stub", encoding="utf-8")
        manifest = {
            "schema_version": 1,
            "id": ident,
            "name": f"Plugin {ident}",
            "version": "1.0.0",
            "capabilities": {
                "ui": {
                    "tray": [
                        {
                            "id": "main",
                            "label": f"Action {ident}",
                            "command": command or ["{python}", "scripts/run.ps1"],
                        }
                    ]
                }
            },
        }
        (root / ".myagent-plugin" / "plugin.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )

    write_plugin(plugin_id)
    for index in range(extra_plugins):
        write_plugin(f"extra{index}")
    return tmp_path


def test_expands_placeholders_and_contains_paths(tmp_path):
    project = _project(tmp_path)
    actions = discover_tray_actions(project, python_exe=sys.executable)

    assert len(actions) == 1
    action = actions[0]
    assert action.plugin_id == "demo"
    assert action.item_id == "main"
    assert action.label == "Action demo"
    assert action.argv[0] == sys.executable
    assert action.argv[1] == str((project / "plugins" / "demo" / "scripts" / "run.ps1").resolve())
    assert action.cwd == project / "plugins" / "demo"
    assert action.windowless is True


def test_standalone_plugin_stays_hidden_until_enabled(tmp_path):
    project = _project(tmp_path, tier="standalone")
    assert discover_tray_actions(project, python_exe=sys.executable) == []

    second = _project(tmp_path / "enabled", tier="standalone", enabled=True)
    assert len(discover_tray_actions(second, python_exe=sys.executable)) == 1


def test_state_disables_an_extension_plugin(tmp_path):
    project = _project(tmp_path, enabled=False)
    assert discover_tray_actions(project, python_exe=sys.executable) == []


def test_env_override_wins(tmp_path, monkeypatch):
    project = _project(tmp_path)
    monkeypatch.setenv("PLUGIN_DEMO_ENABLED", "0")
    assert discover_tray_actions(project, python_exe=sys.executable) == []
    monkeypatch.setenv("PLUGIN_DEMO_ENABLED", "1")
    assert len(discover_tray_actions(project, python_exe=sys.executable)) == 1


def test_rejects_path_that_escapes_the_plugin(tmp_path):
    project = _project(tmp_path, command=["{python}", "../evil.ps1"])
    assert discover_tray_actions(project, python_exe=sys.executable) == []


def test_skips_entry_when_interpreter_is_missing(tmp_path):
    project = _project(tmp_path)
    missing = str(tmp_path / "nope" / "python.exe")
    assert discover_tray_actions(project, python_exe=missing) == []


def test_action_count_is_capped(tmp_path):
    project = _project(tmp_path, extra_plugins=MAX_TRAY_ACTIONS + 3)
    assert len(discover_tray_actions(project, python_exe=sys.executable)) == MAX_TRAY_ACTIONS


def test_broken_manifest_does_not_raise(tmp_path):
    project = _project(tmp_path)
    (project / "plugins" / "demo" / ".myagent-plugin" / "plugin.json").write_text(
        "{not json", encoding="utf-8"
    )
    assert discover_tray_actions(project, python_exe=sys.executable) == []


def _group_plugin(tmp_path: Path, state_dir: Path, mode: str = "shield") -> Path:
    project = _project(tmp_path)
    manifest_path = project / "plugins" / "demo" / ".myagent-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["capabilities"]["ui"]["tray"] = [
        {
            "id": "power",
            "label": "Power",
            "items": [
                {
                    "id": "shield",
                    "label": "Shield",
                    "command": ["{python}", "scripts/run.ps1"],
                    "check": {"file": "{state}/mode.json", "key": "mode", "equals": "shield"},
                },
                {
                    "id": "awake",
                    "label": "Awake",
                    "command": ["{python}", "scripts/run.ps1"],
                    "check": {"file": "{state}/mode.json", "key": "mode", "equals": "awake"},
                },
            ],
        }
    ]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "mode.json").write_text(json.dumps({"mode": mode}), encoding="utf-8")
    return project


def test_group_becomes_submenu_with_checked_children(tmp_path):
    state_dir = tmp_path / "state"
    project = _group_plugin(tmp_path / "project", state_dir, mode="awake")
    entries = discover_tray_menu(
        project, python_exe=sys.executable, state_dir=state_dir
    )

    assert len(entries) == 1
    group = entries[0]
    assert isinstance(group, TrayGroup)
    assert group.label == "Power"
    assert [child.item_id for child in group.children] == ["shield", "awake"]
    assert [child.checked for child in group.children] == [False, True]


def test_checked_is_false_when_state_file_is_missing(tmp_path):
    state_dir = tmp_path / "state"
    project = _group_plugin(tmp_path / "project", state_dir, mode="shield")
    (state_dir / "mode.json").unlink()
    entries = discover_tray_menu(project, python_exe=sys.executable, state_dir=state_dir)
    assert [child.checked for child in entries[0].children] == [False, False]


def test_parser_reports_actionable_warnings():
    rows, warnings = parse_tray_rows(
        [
            {"id": "bad id", "label": "Bad", "command": ["{python}"]},
            {"id": "ok", "label": "Ok", "command": []},
            {"id": "group", "label": "Group", "items": [{"id": "x", "label": "X", "items": []}]},
        ]
    )
    assert rows == []
    assert any("id is invalid" in warning for warning in warnings)
    assert any("command must be" in warning for warning in warnings)
    assert any("nested tray groups" in warning for warning in warnings)


def test_parser_normalises_check_spec():
    rows, warnings = parse_tray_rows(
        [{
            "id": "shield",
            "label": "Shield",
            "command": ["{python}", "run.py"],
            "check": {"file": "{state}/x.json", "key": "mode", "equals": "shield"},
        }]
    )
    assert warnings == []
    assert rows[0]["check"] == {
        "file": "{state}/x.json",
        "key": "mode",
        "equals": "shield",
    }


def test_loader_surfaces_tray_warnings_and_ui_exposes_slot(tmp_path):
    from app.plugins import load_plugin, plugin_ui_contributions

    project = _group_plugin(tmp_path / "project", tmp_path / "state")
    plugin = load_plugin(project / "plugins" / "demo")
    contributions = plugin_ui_contributions(plugin)
    tray_slots = [row for row in contributions if row["slot"] == "tray"]
    assert tray_slots and tray_slots[0]["kind"] == "group"
    assert [item["label"] for item in tray_slots[0]["items"]] == ["Shield", "Awake"]
    assert plugin.compatibility.warnings == ()

    manifest_path = project / "plugins" / "demo" / ".myagent-plugin" / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["capabilities"]["ui"]["tray"] = [{"id": "broken", "label": "Broken", "command": "nope"}]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    broken = load_plugin(project / "plugins" / "demo")
    assert any("command must be" in warning for warning in broken.compatibility.warnings)


def test_rejects_absolute_paths_and_placeholder_traversal(tmp_path):
    outside = tmp_path / "secret.json"
    outside.write_text(json.dumps({"mode": "shield"}), encoding="utf-8")

    for bad_cmd in (
        [sys.executable, "scripts/run.ps1"],
        ["{python}", "{plugin}/../../secret.py"],
        ["{python}", "{root}/../../outside.py"],
        ["{python}", "{state}/../../escape.json"],
        ["{python}", "{python}/../evil.py"],
    ):
        project = _project(tmp_path / f"case_{abs(hash(tuple(bad_cmd)))}", command=bad_cmd)
        assert discover_tray_actions(project, python_exe=sys.executable) == []

    # Check-file traversal or raw absolute path outside plugin/state must not read files.
    state_dir = tmp_path / "state_box" / "nested"
    state_dir.mkdir(parents=True)
    (tmp_path / "state_box" / "escaped.json").write_text(json.dumps({"mode": "shield"}), encoding="utf-8")

    for bad_check in ("{state}/../escaped.json", str(outside), "{root}/secret.json"):
        proj = _project(tmp_path / f"chk_{abs(hash(bad_check))}")
        mp = proj / "plugins" / "demo" / ".myagent-plugin" / "plugin.json"
        manifest = json.loads(mp.read_text(encoding="utf-8"))
        manifest["capabilities"]["ui"]["tray"][0]["check"] = {
            "file": bad_check,
            "key": "mode",
            "equals": "shield",
        }
        mp.write_text(json.dumps(manifest), encoding="utf-8")
        actions = discover_tray_actions(proj, python_exe=sys.executable, state_dir=state_dir)
        assert len(actions) == 1
        assert actions[0].checked is False


def test_power_modes_shield_wake_lock_state_guard_and_background_busy(tmp_path, monkeypatch):
    import importlib.util

    scripts_dir = Path(__file__).resolve().parents[1] / "plugins" / "power-modes" / "scripts"
    spec = importlib.util.spec_from_file_location("power_modes_under_test", scripts_dir / "power_modes.py")
    pm = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(pm)

    monkeypatch.setattr(pm, "state_dir", lambda: tmp_path)
    pm._state_cache["mtime"] = None

    # 1. only_if_mode prevents a stale daemon write from clobbering a concurrent mode switch.
    pm.write_state(mode=pm.MODE_AWAKE)
    pm.write_state(only_if_mode=pm.MODE_SHIELD, mode=pm.MODE_NONE)
    assert pm.current_mode() == pm.MODE_AWAKE

    # 2. MODE_SHIELD must hold ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED while active.
    pm.write_state(mode=pm.MODE_SHIELD)
    recorded_flags = []

    class FakeShield:
        def close(self):
            pass

    monkeypatch.setattr(pm, "_mutex_handle", lambda: (1234, False))
    monkeypatch.setattr(pm, "_close_handle", lambda _h: None)
    monkeypatch.setattr(pm, "ShieldWindow", FakeShield)
    monkeypatch.setattr(pm, "_set_thread_state", lambda flags: recorded_flags.append(flags) or True)
    monkeypatch.setattr(pm, "_run_shield", lambda _s: "dismissed")

    assert pm.run_daemon() == 0
    assert (pm.ES_CONTINUOUS | pm.ES_SYSTEM_REQUIRED | pm.ES_DISPLAY_REQUIRED) in recorded_flags
    assert pm.current_mode() == pm.MODE_NONE

    # 3. backend_busy must honor background_active_count and use the proxy-bypassing opener.
    class FakeResp:
        def __init__(self, body):
            self._body = json.dumps(body).encode("utf-8")

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        pm._DIRECT_OPENER,
        "open",
        lambda _url, timeout=3: FakeResp({"ok": True, "active_run_count": 0, "background_active_count": 1}),
    )
    assert pm.backend_busy() is True
    monkeypatch.setattr(
        pm._DIRECT_OPENER,
        "open",
        lambda _url, timeout=3: FakeResp({"ok": True, "active_run_count": 0, "background_active_count": 0}),
    )
    assert pm.backend_busy() is False

    # 4. 64-bit Win32 prototypes declared on power_modes kernel32/powrprof handles.
    assert pm._kernel32.CreateMutexW.argtypes is not None
    assert pm._kernel32.CreateMutexW.restype is not None
    assert pm._kernel32.CloseHandle.argtypes is not None
    assert pm._kernel32.SetThreadExecutionState.argtypes is not None
    assert pm._powrprof.SetSuspendState.argtypes is not None


def test_shield_window_prototypes_multimonitor_move_and_hint_clear(monkeypatch):
    import importlib.util

    scripts_dir = Path(__file__).resolve().parents[1] / "plugins" / "power-modes" / "scripts"
    spec = importlib.util.spec_from_file_location("shield_window_under_test", scripts_dir / "shield_window.py")
    sw = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(sw)

    for name in (
        "ShowWindow",
        "UpdateWindow",
        "DestroyWindow",
        "InvalidateRect",
        "SetForegroundWindow",
        "SetFocus",
        "GetCursorPos",
        "TranslateMessage",
        "DispatchMessageW",
        "PostQuitMessage",
        "CreateWindowExW",
        "DefWindowProcW",
    ):
        assert getattr(sw.user32, name).argtypes is not None, f"missing argtypes on user32.{name}"

    monkeypatch.setattr(sw, "_make_dpi_aware", lambda: None)
    monkeypatch.setattr(sw.ShieldWindow, "_register_class", classmethod(lambda cls: None))

    win = sw.ShieldWindow()
    # Negative screen coordinates (left/top secondary monitor) must not trigger false dismissal.
    win._origin = (-1200, -300)
    assert win._check_cursor_move((-1180, -290)) is False
    assert win._dismissed is False
    assert win._check_cursor_move((-1100, -290)) is True
    assert win._dismissed is True

    # Hint timeout must trigger InvalidateRect + UpdateWindow exactly once.
    invalidated = []
    updated = []
    monkeypatch.setattr(sw.user32, "InvalidateRect", lambda hwnd, rect, erase: invalidated.append((hwnd, erase)) or True)
    monkeypatch.setattr(sw.user32, "UpdateWindow", lambda hwnd: updated.append(hwnd) or True)
    win.hwnd = 0x1234
    win._hint_until = 0.0
    win._hint_cleared = False
    win._maybe_clear_hint()
    win._maybe_clear_hint()
    assert invalidated == [(0x1234, True)]
    assert updated == [0x1234]
