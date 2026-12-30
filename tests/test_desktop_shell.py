import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from app.proc_flags import hidden_flags


ROOT = Path(__file__).resolve().parents[1]


def test_electron_shell_runtime():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    result = subprocess.run(
        [node, "--test", str(ROOT / "tests/js/desktop_shell_runtime.cjs"),
         str(ROOT / "tests/js/backend_log.cjs"),
         str(ROOT / "tests/js/persistent_layout.cjs"),
         str(ROOT / "tests/js/desktop_notifications.cjs"),
         str(ROOT / "tests/js/desktop_local_paths.cjs"),
         str(ROOT / "tests/js/desktop_path_delegation.cjs"),
         str(ROOT / "tests/js/desktop_shortcuts.cjs")],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
        creationflags=hidden_flags(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_startup_feedback_in_real_electron(tmp_path):
    if os.name != "nt":
        pytest.skip("This desktop smoke uses the bundled Windows Electron runtime")
    electron = ROOT / "packaging/node_modules/electron/dist/electron.exe"
    if not electron.is_file():
        pytest.skip("Packaging dependencies are unavailable")
    env = os.environ.copy()
    env.pop("ELECTRON_RUN_AS_NODE", None)

    def run(executable):
        return subprocess.run(
            [str(executable), "--disable-gpu", str(ROOT / "tests/js/desktop_startup_electron.cjs"),
             f"--capture={tmp_path / 'startup.png'}"],
            capture_output=True, encoding="utf-8", timeout=30, env=env,
            creationflags=hidden_flags(),
        )

    result = run(electron)
    if "install_dir_access.cc" in result.stderr:
        runtime = tmp_path / "electron"
        shutil.copytree(electron.parent, runtime)
        result = run(runtime / "electron.exe")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "native busy cursor and UI transition passed" in result.stdout


@pytest.mark.skipif(
    os.name != "nt" or os.getenv("MYAGENT_TEST_DESKTOP_NOTIFY") != "1",
    reason="Native Windows notification smoke is opt-in",
)
def test_native_electron_notification_from_hidden_window(tmp_path):
    electron = ROOT / "packaging/node_modules/electron/dist/electron.exe"
    if not electron.is_file():
        pytest.skip("Packaging dependencies are unavailable")
    env = os.environ.copy()
    env.pop("ELECTRON_RUN_AS_NODE", None)

    def run(executable):
        return subprocess.run(
            [str(executable), "--disable-gpu", str(ROOT / "tests/js/desktop_notification_electron.cjs")],
            capture_output=True, encoding="utf-8", timeout=30, env=env,
            creationflags=hidden_flags(),
        )

    result = run(electron)
    if "install_dir_access.cc" in result.stderr:
        runtime = tmp_path / "electron"
        shutil.copytree(electron.parent, runtime)
        result = run(runtime / "electron.exe")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "notification delivered while the window was hidden" in result.stdout


@pytest.mark.parametrize("desktop,session", [(False, "abc-123"), (True, "abc-123"), (True, ""), (True, '"invalid')])
def test_toast_selects_matching_application_protocol(tmp_path, desktop, session):
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("Windows PowerShell is unavailable")
    source = (ROOT / "app/notify_ui_closed.ps1").read_text(encoding="utf-8")
    # Evaluate the real notification configuration without emitting a toast or
    # touching the registry. The script is ASCII so PowerShell 5.1 can read it.
    configuration = source.split("# Fallback: the well-known AppID", 1)[0]
    configuration += '\n@{uri=$OpenUiLaunchUri; aumid=$SugarAgentAumid} | ConvertTo-Json -Compress\n'
    script = tmp_path / "toast-config.ps1"
    script.write_text(configuration, encoding="ascii")
    env = os.environ.copy()
    env["SUGARAGENT_DESKTOP"] = "1" if desktop else "0"
    env["SUGARAGENT_NOTIFY_SESSION"] = session
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=env, capture_output=True, text=True, timeout=15, creationflags=hidden_flags(),
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    scheme = "sugaragent-desktop" if desktop else "sugaragent"
    suffix = "?session=abc-123" if session == "abc-123" else ""
    assert payload["uri"] == f"{scheme}://open-ui{suffix}"
    assert payload["aumid"] == ("com.sugaragent.desktop" if desktop else "SugarAgent.MyAgent.UI")


@pytest.mark.parametrize(
    ("target_env", "suffix"),
    [
        ({"SUGARAGENT_NOTIFY_PLUGIN": "demo", "SUGARAGENT_NOTIFY_PAGE": "console"},
         "&plugin=demo&page=console"),
        ({"SUGARAGENT_NOTIFY_SECTION": "plugin:demo:accounts"},
         "&section=plugin%3Ademo%3Aaccounts"),
        # Uppercase IDs must be rejected consistently with ui_activation.py and Electron.
        ({"SUGARAGENT_NOTIFY_PLUGIN": "BadPlugin"},
         ""),
    ],
)
def test_toast_carries_validated_navigation_target(tmp_path, target_env, suffix):
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("Windows PowerShell is unavailable")
    source = (ROOT / "app/notify_ui_closed.ps1").read_text(encoding="utf-8")
    configuration = source.split("# Fallback: the well-known AppID", 1)[0]
    configuration += '\n$OpenUiLaunchUri\n'
    script = tmp_path / "toast-target.ps1"
    script.write_text(configuration, encoding="ascii")
    env = os.environ.copy()
    env.update({"SUGARAGENT_DESKTOP": "1", "SUGARAGENT_NOTIFY_SESSION": "abc-123"})
    for name in ("SUGARAGENT_NOTIFY_PLUGIN", "SUGARAGENT_NOTIFY_PAGE", "SUGARAGENT_NOTIFY_SECTION"):
        env.pop(name, None)
    env.update(target_env)
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=env, capture_output=True, text=True, timeout=15, creationflags=hidden_flags(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"sugaragent-desktop://open-ui?session=abc-123{suffix}"


def test_toast_xml_escapes_target_query_separator():
    source = (ROOT / "app/notify_ui_closed.ps1").read_text(encoding="utf-8")
    assert "$safeLaunchUri = [System.Security.SecurityElement]::Escape($OpenUiLaunchUri)" in source
    assert 'launch="$safeLaunchUri"' in source

@pytest.mark.skipif(os.sys.platform != "darwin", reason="fresh Mac desktop layout")
def test_persistent_layout_path_and_host_site_probes(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    home = tmp_path.resolve()
    runtime = home / "SugarAgent.app/Contents/Resources/runtime"
    user = home / "Library/Application Support/SugarAgent"
    (runtime / "app").mkdir(parents=True)
    for name in ("mac_profile.py", "workspace_paths.py", "config_paths.py", "host_site.py"):
        shutil.copy2(ROOT / "app" / name, runtime / "app" / name)
    probe = """const { persistentLayout } = require('./packaging/electron/persistent-layout')
const [runtime,user,python,HOME] = process.argv.slice(1)
const {spawnSync} = require('node:child_process')
console.log(JSON.stringify(persistentLayout({runtime,user,python,spawnSync,env:{HOME},platform:process.platform})))
"""
    launch = [node, "-e", probe, runtime, user, os.sys.executable, home]
    data = json.loads(subprocess.check_output(launch, cwd=ROOT))
    assert data["writable"] is False
    assert Path(data["cwd"]) == user / "runtime-data-v1"
    env = {"HOME": str(home)}
    command = [os.sys.executable, "-B", runtime / "app/workspace_paths.py", "--project-root", runtime]
    paths = json.loads(subprocess.check_output(command, env=env))
    assert Path(paths["sessions_dir"]) == Path(data["workDir"]) / "sessions"
    result = subprocess.check_output([os.sys.executable, "-B", "-c",
                                      "import host_site; print(host_site.ensure_host_site_on_path())"],
                                     cwd=runtime / "app", env=env, text=True)
    assert result.strip() == data["hostSite"]
    dotenv = Path(data["cwd"]) / "app/.env"
    dotenv.write_text(f"AGENT_HOST_SITE_DIR={runtime}/python\n")
    dotenv.chmod(0o600)
    assert subprocess.run(launch, cwd=ROOT, capture_output=True).returncode != 0
    assert subprocess.run(command, env=env, capture_output=True).returncode != 0
    assert not (runtime / ".config").exists()
    assert not (runtime / "app/.env").exists()
