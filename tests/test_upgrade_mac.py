"""Exercise the upgrade script only against disposable macOS bundles."""
from pathlib import Path
import plistlib
import subprocess
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS ditto, ps and plutil")
SCRIPT = Path(__file__).resolve().parents[1] / "packaging/scripts/upgrade-mac.sh"
RUNTIME = Path("Contents/Resources/runtime")
ENTRY = "Contents/MacOS/SugarAgent"
SITE = "python/lib/python3.10/site-packages"


def write(path, content, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(mode)


class Upgrade:
    def __init__(self, root):
        self.root = root.resolve()
        self.old = self.root / "Test [one].app"
        self.new = self.root / "stage/SugarAgent.app"
        self.backup = self.root / "backups"
        self.bin = self.root / "bin"
        write(self.old / RUNTIME / "app/main.py", "old")
        write(self.old / RUNTIME / "app/.env", "ASK_USER_ENABLED=0\n", 0o600)
        write(self.old / RUNTIME / "workspace/new notes.txt", "local")
        write(self.old / RUNTIME / "plugins/extra/plugin.py", "custom")
        write(self.old / RUNTIME / "plugins/builtin/plugin.py", "old")
        write(self.old / RUNTIME / SITE / "extra.py", "custom")
        write(self.old / RUNTIME / SITE / "builtin.py", "old")
        write(self.old / RUNTIME / SITE / "builtin-1.dist-info/METADATA", "Name: builtin")
        write(self.new / RUNTIME / "app/main.py", "new")
        write(self.new / RUNTIME / "plugins/builtin/plugin.py", "new")
        write(self.new / RUNTIME / SITE / "builtin.py", "new")
        write(self.new / RUNTIME / SITE / "builtin-2.dist-info/METADATA", "Name: builtin")
        write(self.new / RUNTIME / "python/bin/python3", "#!/bin/sh\nexit 0\n", 0o755)
        write(self.new / RUNTIME / "node/node", "#!/bin/sh\nexit 0\n", 0o755)
        write(self.new / RUNTIME / "runtime-manifest.json", "{}")
        write(self.new / "Contents/Resources/app.asar", "desktop")
        write(self.new / ENTRY, "#!/bin/sh\nexit 1\n", 0o755)
        (self.new / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "SugarAgent"}))
        self.stub("codesign", "exit 0")

    def stub(self, name, body):
        write(self.bin / name, "#!/bin/sh\n" + body + "\n", 0o755)

    def run(self, launch=False):
        archive = self.root / "fixture.zip"
        subprocess.run(["ditto", "-c", "-k", "--keepParent", self.new, archive], check=True)
        command = ["/bin/bash", SCRIPT, archive, "--app", self.old, "--backup-root", self.backup]
        if not launch:
            command.append("--no-launch")
        return subprocess.run(command, text=True, capture_output=True, timeout=18, env={
            "HOME": str(self.root), "TMPDIR": str(self.root), "TEST_APP": str(self.old), "LANG": "en_US.UTF-8",
            "PATH": f"{self.bin}:/bin:/usr/bin:/usr/sbin:/sbin", "BASH_ENV": str(self.root / "bash-env"),
        })

    def assert_original(self, result):
        assert result.returncode != 0, result.stdout
        assert (self.old / RUNTIME / "app/main.py").read_text() == "old"
        assert (self.old / RUNTIME / "app/.env").read_text() == "ASK_USER_ENABLED=0\n"
        assert not list(self.root.glob(".sugaragent-upgrade.*"))


@pytest.fixture
def upgrade(tmp_path):
    return Upgrade(tmp_path)


def test_preserve_settings_and_ignore_unrelated_arguments(upgrade):
    # The only match in argv belongs to a simulated editor.
    upgrade.stub("ps", 'echo " 9999999 /usr/bin/editor"')
    upgrade.stub("pgrep", 'echo 9999999')
    upgrade.stub("pkill", 'touch "$HOME/signalled"')
    write(upgrade.root / "bash-env", 'kill() { touch "$HOME/signalled"; }\n')
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    assert str(upgrade.backup) in result.stdout and "unbound variable" not in result.stderr
    assert not (upgrade.root / "signalled").exists()
    runtime = upgrade.old / RUNTIME
    for path in (runtime / "app/.env", next(upgrade.backup.glob("*/app/.env"))):
        assert path.read_text() == "ASK_USER_ENABLED=0\n"
        assert path.stat().st_mode & 0o777 == 0o600
    assert (runtime / "workspace/new notes.txt").read_text() == "local"
    assert (runtime / "plugins/extra/plugin.py").read_text() == "custom"
    assert (runtime / "plugins/builtin/plugin.py").read_text() == "new"
    assert (runtime / SITE / "extra.py").read_text() == "custom"
    assert (runtime / SITE / "builtin.py").read_text() == "new"
    assert not (runtime / SITE / "builtin-1.dist-info").exists()


@pytest.mark.parametrize("missing", [ENTRY, RUNTIME / "python/bin/python3", RUNTIME / "node/node",
                                     RUNTIME / "runtime-manifest.json", "Contents/Resources/app.asar",
                                     "Contents/Info.plist", "signature"])
def test_invalid_zip_rejected_before_shutdown(upgrade, missing):
    if missing == "signature":
        upgrade.stub("codesign", "exit 1")
    else:
        (upgrade.new / missing).unlink()
    upgrade.stub("ps", 'touch "$HOME/scanned"')
    upgrade.assert_original(upgrade.run())
    assert not (upgrade.root / "scanned").exists()


@pytest.mark.parametrize("failure", ["sort", "find", "mv", "signal", "launch"])
def test_failed_upgrade_keeps_old_bundle(upgrade, failure):
    if failure in {"sort", "find"}:
        upgrade.stub(failure, "exit 1")
    if failure in {"mv", "signal"}:
        action = 'kill -TERM "$PPID"' if failure == "signal" else "exit 1"
        upgrade.stub("mv", f'case "$1" in */unpacked/SugarAgent.app) {action} ;; esac\nexec /bin/mv "$@"')
    result = upgrade.run(launch=failure == "launch")
    upgrade.assert_original(result)
    if failure in {"mv", "signal", "launch"}:
        assert "回滚到旧版本" in result.stderr


def test_busy_backend_prevents_copy_and_swap(upgrade):
    upgrade.stub("ps", '''main="$TEST_APP/Contents/MacOS/SugarAgent"
python="$TEST_APP/Contents/Resources/runtime/python/bin/python3"
case "$2" in
    9999998) echo "$main" ;;
    9999999) echo "$python" ;;
    *) echo " 9999998 $main"; echo " 9999999 $python" ;;
esac''')
    upgrade.stub("sleep", "exit 0")
    write(upgrade.root / "bash-env", 'kill() { echo "$*" >> "$HOME/signalled"; }\n')
    upgrade.assert_original(upgrade.run())
    assert (upgrade.root / "signalled").read_text().strip() == "-TERM 9999998"
    assert not list(upgrade.backup.glob("*/workspace"))


@pytest.mark.parametrize("health", ["ready", "unavailable", "wrong_pid", "not_ready"])
def test_launch_checks_new_desktop_and_actual_backend_port(upgrade, health):
    status = upgrade.root / "Library/Application Support/SugarAgent/desktop-status.json"
    status.parent.mkdir(parents=True)
    desktop = """#!/bin/sh
printf '{"desktopPid":%s,"port":8196,"backendPid":98765,"runtimeDir":"%s/Contents/Resources/runtime","backendState":"ready"}' \
  "$$" "$TEST_APP" > "$HOME/Library/Application Support/SugarAgent/desktop-status.json"
exec /bin/sleep 3
"""
    if health == "wrong_pid":
        desktop = desktop.replace("$$", "9999999")
    write(upgrade.new / ENTRY, desktop, 0o755)
    upgrade.stub("lsof", 'echo "$*" > "$HOME/socket"')
    probe = '''echo "$*" > "$HOME/probe"
while [ "$1" != "-o" ]; do shift; done
echo '{"ok":true,"instance_id":"new","protocol":"myagent-lifecycle-v1"}' > "$2"
printf 200'''
    if health == "unavailable":
        probe = probe.replace("200", "503")
    if health == "not_ready":
        probe = probe.replace("true", "false")
    upgrade.stub("curl", probe)
    result = upgrade.run(launch=True)
    if health != "ready":
        upgrade.assert_original(result)
        assert (upgrade.root / "probe").exists() == (health != "wrong_pid")
        return
    assert result.returncode == 0, result.stderr
    assert "新实例已就绪（端口 8196）" in result.stdout
    assert "-p 98765 -iTCP:8196" in (upgrade.root / "socket").read_text()
    assert "127.0.0.1:8196/api/ready" in (upgrade.root / "probe").read_text()
    assert (upgrade.old / RUNTIME / "app/main.py").read_text() == "new"
