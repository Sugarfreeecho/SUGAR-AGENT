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
        self.user = self.root / "Library/Application Support/SugarAgent"
        self.live = self.user / "runtime-data-v1"
        for name in ("mac_profile.py", "mac_migrate.py", "mac_replace.py"):
            write(self.new / RUNTIME / "app" / name, (SCRIPT.parents[2] / "app" / name).read_text())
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
        write(self.new / RUNTIME / "python/bin/python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', 0o755)
        write(self.new / RUNTIME / "node/node", "#!/bin/sh\nexit 0\n", 0o755)
        write(self.new / RUNTIME / "runtime-manifest.json", '{"persistentLayout":2}')
        write(self.new / "Contents/Resources/app.asar", "desktop")
        write(self.new / ENTRY, "#!/bin/sh\nexit 1\n", 0o755)
        (self.new / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "SugarAgent"}))
        self.stub("codesign", "exit 0")
        self.stub("ps", "exit 0")

    def stub(self, name, body):
        write(self.bin / name, "#!/bin/sh\n" + body + "\n", 0o755)

    def invoke(self, script, *extra):
        archive = self.root / "fixture.zip"
        if not archive.exists():
            subprocess.run(["ditto", "-c", "-k", "--keepParent", self.new, archive], check=True)
        command = ["/bin/bash", SCRIPT.with_name(script), archive, "--app", self.old, *extra]
        return subprocess.run(command, text=True, capture_output=True, timeout=18, env={
            "HOME": str(self.root), "TMPDIR": str(self.root), "TEST_APP": str(self.old), "LANG": "en_US.UTF-8",
            "PATH": f"{self.bin}:/bin:/usr/bin:/usr/sbin:/sbin", "BASH_ENV": str(self.root / "bash-env"),
        })

    def migrate(self, *extra):
        return self.invoke("migrate-mac.sh", "--backup-root", self.backup, *extra)

    def swap(self, *extra):
        return self.invoke("upgrade-mac.sh", *extra)

    def run(self, launch=False, *, full_copy=False):
        # Two explicit, independent CLI invocations. The swap command has no
        # data migration option and receives no backup directory.
        imported = self.migrate(*(["--full-copy"] if full_copy else []))
        if imported.returncode:
            return imported
        return self.swap("--launch" if launch else "--no-launch")

    def assert_original(self, result):
        assert result.returncode != 0, result.stdout
        assert (self.old / RUNTIME / "app/main.py").read_text() == "old"
        assert (self.old / RUNTIME / "app/.env").read_text() == "ASK_USER_ENABLED=0\n"
        assert not list(self.root.glob(".sugaragent-upgrade.*"))


@pytest.fixture
def upgrade(tmp_path):
    return Upgrade(tmp_path)


def test_builtin_plugin_keeps_state_without_reviving_removed_code(upgrade):
    old = upgrade.old / RUNTIME / "plugins/builtin"
    write(old / "state", "private", 0o600)
    write(old / "data/notes.json", '{"pending":true}', 0o600)
    write(old / "removed.py", "never load")
    write(old / ".myagent-plugin/plugin.json", '{"id":"builtin","version":1}')
    write(upgrade.new / RUNTIME / "plugins/builtin/.myagent-plugin/plugin.json", '{"id":"builtin","version":2}')
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    data = upgrade.live / "workspace/.config/plugins/builtin/data"
    assert not (old / "state").exists()
    assert (data / "state").read_text() == "private"
    assert (data / "notes.json").stat().st_mode & 0o777 == 0o600
    assert (old / "plugin.py").read_text() == "new"
    assert not (old / "removed.py").exists()
    assert '"version":2' in (old / ".myagent-plugin/plugin.json").read_text()
    assert next(upgrade.backup.glob("*/legacy/plugins/builtin/removed.py")).is_file()


def test_python_shared_namespace_restores_only_missing_distribution(upgrade):
    old = upgrade.old / RUNTIME / SITE
    new = upgrade.new / RUNTIME / SITE
    write(new / "google/core/api.py", "new")
    write(old / "google/core/api.py", "old")
    write(old / "google/removed.py", "obsolete")
    write(old / "builtin-1.dist-info/RECORD", "google/core/api.py,,\ngoogle/removed.py,,\n")
    write(old / "google/user_pkg/__init__.py", "custom")
    write(old / "google/user.py", "manual")
    write(old / "user_pkg-1.dist-info/METADATA", "Name: user-pkg")
    write(old / "user_pkg-1.dist-info/RECORD", "google/user_pkg/__init__.py,,\nuser_pkg-1.dist-info/RECORD,,\n")
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    assert (old / "google/core/api.py").read_text() == "new"
    assert not (old / "google/user_pkg").exists()
    old = upgrade.live / "python-overlay"
    assert (old / "google/user_pkg/__init__.py").read_text() == "custom"
    assert (old / "google/user.py").read_text() == "manual"
    assert not (old / "google/removed.py").exists()
    assert (old / "user_pkg-1.dist-info/METADATA").is_file()


def test_preserve_settings_and_ignore_unrelated_arguments(upgrade):
    # The only match in argv belongs to a simulated editor.
    upgrade.stub("ps", 'echo " 9999999 /usr/bin/editor"')
    upgrade.stub("pgrep", 'echo 9999999')
    upgrade.stub("pkill", 'touch "$HOME/signalled"')
    write(upgrade.root / "bash-env", 'kill() { touch "$HOME/signalled"; }\n')
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    assert str(upgrade.backup) not in result.stdout and "unbound variable" not in result.stderr
    assert not (upgrade.root / "signalled").exists()
    runtime = upgrade.old / RUNTIME
    assert not (runtime / "app/.env").exists()
    assert not (runtime / "workspace").exists()
    for path in (upgrade.live / "app/.env", next(upgrade.backup.glob("*/legacy/app/.env"))):
        assert path.read_text() == "ASK_USER_ENABLED=0\n"
        assert path.stat().st_mode & 0o777 == 0o600
    assert (upgrade.live / "workspace/new notes.txt").read_text() == "local"
    assert (upgrade.live / "plugins/extra/plugin.py").read_text() == "custom"
    assert (runtime / "plugins/builtin/plugin.py").read_text() == "new"
    assert (upgrade.live / "python-overlay/extra.py").read_text() == "custom"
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
    upgrade.assert_original(upgrade.swap())
    assert not (upgrade.root / "scanned").exists()


@pytest.mark.parametrize("failure", ["copy", "verify", "mv", "signal", "launch"])
def test_failed_upgrade_keeps_old_bundle(upgrade, failure):
    if failure == "copy":
        upgrade.stub("cp", 'case "$1" in -*R*) echo "No space left on device" >&2; exit 1;; esac\nexec /bin/cp "$@"')
    if failure == "verify":
        upgrade.stub("codesign", 'test ! -f "$HOME/verified" || exit 1\ntouch "$HOME/verified"')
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
    assert not (upgrade.root / "signalled").exists()  # migration never stops a running app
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


@pytest.mark.parametrize("unsafe", ["link", "identity", "conflict", "abi"])
def test_ambiguous_state_aborts_before_swap(upgrade, unsafe):
    old = upgrade.old / RUNTIME / "plugins/builtin"
    new = upgrade.new / RUNTIME / "plugins/builtin"
    write(old / "state.json", '{"user":true}')
    if unsafe == "link":
        (new / "state.json").symlink_to(upgrade.root / "outside")
    if unsafe == "identity":
        write(old / ".myagent-plugin/plugin.json", '{"id":"private"}')
        write(new / ".myagent-plugin/plugin.json", '{"id":"other"}')
    if unsafe == "conflict":
        write(new / "state.json", '{"default":true}')
    if unsafe == "abi":
        (upgrade.new / RUNTIME / "python/lib/python3.10").rename(upgrade.new / RUNTIME / "python/lib/python3.11")
    upgrade.assert_original(upgrade.run())
    assert not (upgrade.root / "outside").exists()
    assert (old / "state.json").read_text() == '{"user":true}'


@pytest.mark.parametrize("mode", ["clone", "fallback", "full"])
def test_backup_copy_modes_are_independent_and_leave_old_restore_points(upgrade, mode):
    write(upgrade.backup / "prior/workspace/keep", "unchanged")
    workspace = upgrade.old / RUNTIME / "workspace"
    (workspace / "alias").symlink_to("new notes.txt")
    if mode == "fallback":
        upgrade.stub("cp", 'case "$1" in -*c*) exit 1 ;; esac\nexec /bin/cp "$@"')
    result = upgrade.run(full_copy=mode == "full")
    assert result.returncode == 0, result.stderr
    workspace = upgrade.live / "workspace"
    saved = next(upgrade.backup.glob("*/legacy/workspace/new notes.txt"))
    assert (saved.parent / "alias").is_symlink()
    assert (workspace / "alias").is_symlink()
    assert saved.stat().st_ino != (workspace / "new notes.txt").stat().st_ino
    (workspace / "new notes.txt").write_text("updated")
    assert saved.read_text() == "local"
    assert (upgrade.backup / "prior/workspace/keep").read_text() == "unchanged"
    report = (saved.parents[2] / "copy-methods.tsv").read_text()
    assert ("clone-requested" if mode == "clone" else "copy") + "\tlegacy" in report


def test_upgrade_keeps_sqlite_sidecars_as_one_plugin_state(upgrade):
    root = upgrade.old / RUNTIME / "plugins/builtin"
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        write(root / name, name)
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        assert (upgrade.live / "workspace/.config/plugins/builtin/data" / name).read_text() == name


def test_external_pilot_profile_is_backed_up_without_moving_it(upgrade):
    import json
    home = upgrade.root / "Library/Application Support/SugarAgent"
    folder = home / "runtime-data-v1"
    (upgrade.old / RUNTIME / "workspace").rename(upgrade.root / "legacy-fixture")
    write(home / ".sugaragent-profile", "v1\n", 0o600)
    for path in (folder, folder / "workspace", folder / "python-site"):
        path.mkdir(mode=0o700)
    write(folder / "workspace/sample", "original")
    write(folder / "python-site/extra.py", "user-module")
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    backup = next(upgrade.backup.iterdir())
    copy = backup / "desktop-profile/runtime-data-v1"
    assert (folder / "workspace/sample").read_text() == "original"
    (folder / "workspace/sample").write_text("updated")
    assert (copy / "workspace/sample").read_text() == "original"
    assert (copy / "python-site/extra.py").read_text() == "user-module"
    assert (folder / "python-site/extra.py").read_text() == "user-module"
    assert (folder / "python-overlay/extra.py").read_text() == "custom"
    assert (backup / "desktop-profile/.sugaragent-profile").read_text() == "v1\n"
    meta = json.loads((backup / "backup-manifest.json").read_text())
    assert meta["generation"] == backup.name
    assert meta["format"] == 2
    assert meta["roots"]["desktop-profile/runtime-data-v1"]
    assert (home / ".sugaragent-profile").read_text() == "v2\n"


def test_missing_external_profile_stops_before_swap(upgrade):
    home = upgrade.root / "Library/Application Support/SugarAgent"
    write(home / ".sugaragent-profile", "v1\n", 0o600)
    upgrade.assert_original(upgrade.run())


@pytest.mark.parametrize("fault", ["arch", "abi", "native", "env", "embedded", "workspace", "collision", "plugin"])
def test_unverified_overlay_stops_before_swap(upgrade, fault):
    old, new = upgrade.old / RUNTIME, upgrade.new / RUNTIME
    if fault == "arch":
        write(old / "runtime-manifest.json", '{"arch":"x64"}')
        write(new / "runtime-manifest.json", '{"arch":"arm64","persistentLayout":2}')
    elif fault == "abi":
        write(old / SITE / "extra.cpython-311-darwin.so", "wrong ABI")
    elif fault == "native":
        write(old / ".config/python-site/extra.abi3.so", "not a Mach-O")
    elif fault == "env":
        (new / "app/.env").symlink_to(upgrade.root / "outside")
    elif fault == "embedded":
        write(new / ".env", "ACCIDENTAL_SECRET=test", 0o600)
    elif fault == "workspace":
        (old / "workspace").rename(upgrade.root / "outside")
        (old / "workspace").symlink_to(upgrade.root / "outside")
    elif fault == "collision":
        write(new / SITE / "extra.py", "different")
    elif fault == "plugin":
        write(old / "plugins/builtin/.myagent-plugin/plugin.json", '{"id":"third-party"}')
    upgrade.assert_original(upgrade.run())
    assert not (upgrade.root / "outside").is_file()
    assert (old / SITE / "extra.py").read_text() == "custom"


def test_native_user_package_is_importable_after_upgrade(upgrade):
    native = Path(pytest.importorskip("orjson.orjson").__file__)
    site = upgrade.old / RUNTIME / SITE
    plugin = upgrade.old / RUNTIME / "plugins/extra"
    write(plugin / "private.db", "state", 0o600)
    write(site / "user_native/__init__.py", "from .orjson import dumps\n")
    (site / "user_native" / native.name).write_bytes(native.read_bytes())
    write(site / "user_native-1.dist-info/METADATA", "Name: user-native\n")
    write(site / "user_native-1.dist-info/RECORD",
          f"user_native/__init__.py,,\nuser_native/{native.name},,\n")
    result = upgrade.run()
    assert result.returncode == 0, result.stderr
    subprocess.run([upgrade.old / RUNTIME / "python/bin/python3", "-I", "-B", "-S", "-c",
                    "import sys;sys.path.insert(0,sys.argv[1]);import user_native;assert user_native.dumps(49)==b'49'",
                    upgrade.live / "python-overlay"], check=True)
    assert (upgrade.live / "plugins/extra/private.db").read_bytes() == b"state"
    assert next(upgrade.backup.glob(f"*/legacy/{SITE}/user_native/{native.name}")).read_bytes() == native.read_bytes()


def test_failed_launch_preserves_writes_from_both_generations(upgrade):
    write(upgrade.new / ENTRY, """#!/bin/sh
echo new > "$HOME/Library/Application Support/SugarAgent/runtime-data-v1/workspace/new-after-launch"
exit 1
""", 0o755)
    upgrade.assert_original(upgrade.run(launch=True))
    assert (upgrade.old / RUNTIME / "workspace/new notes.txt").read_text() == "local"
    assert (upgrade.live / "workspace/new-after-launch").read_text() == "new\n"

def test_swap_refuses_unmigrated_and_stale_profiles(upgrade):
    upgrade.assert_original(upgrade.swap())
    assert not upgrade.backup.exists() and not upgrade.user.exists()
    assert upgrade.migrate().returncode == 0
    assert upgrade.migrate("--verify").returncode == 0
    assert upgrade.migrate().returncode == 0
    assert len(list(upgrade.backup.iterdir())) == 1
    write(upgrade.old / RUNTIME / "workspace/after", "late")
    upgrade.assert_original(upgrade.swap())
    assert upgrade.migrate("--verify").returncode != 0
    assert upgrade.migrate("--rollback").returncode == 0
    assert not upgrade.live.exists()
    result = upgrade.migrate()
    assert result.returncode == 0, result.stderr
    assert (upgrade.live / "workspace/after").read_text() == "late"


def test_migration_can_resume_after_profile_move(upgrade):
    # Simulate an interruption after publication of the new profile but
    # before the receipt rename. The eligibility gate must fail closed.
    assert upgrade.migrate().returncode == 0
    (upgrade.user / ".migration-completed").rename(upgrade.user / ".migration-pending")
    upgrade.assert_original(upgrade.swap())
    assert upgrade.migrate("--recover").returncode == 0
    assert not upgrade.live.exists()
    assert next(upgrade.user.glob(".profile-generation-*/retained-profile/workspace/new notes.txt")).read_text() == "local"
    assert upgrade.migrate().returncode == 0


def test_only_replaces_app_and_does_not_snapshot_data(upgrade):
    assert upgrade.migrate().returncode == 0
    stable = upgrade.live / "workspace/new notes.txt"
    identity = (upgrade.live.stat().st_ino, stable.stat().st_ino)
    for _ in range(2):
        result = upgrade.swap()
        assert not result.returncode, result.stderr
        assert identity == (upgrade.live.stat().st_ino, stable.stat().st_ino)
        stable.write_text("added on new version")
    assert upgrade.swap("--rollback").returncode == 0
    assert stable.read_text() == "added on new version"
    assert len(list(upgrade.backup.iterdir())) == 1
    assert not (upgrade.old / RUNTIME / "workspace").exists()


@pytest.mark.parametrize("fault", ["backup", "profile", "marker", "fallback"])
def test_verify_and_swap_both_block_drift(upgrade, fault):
    if fault == "fallback":
        upgrade.user.mkdir(parents=True)
        (upgrade.old / RUNTIME / "workspace").rename(upgrade.user / "workspace")
    result = upgrade.migrate()
    assert not result.returncode, result.stderr
    assert not upgrade.migrate("--verify").returncode
    if fault == "backup":
        next(upgrade.backup.glob("*/legacy/app/.env")).write_text("changed")
    elif fault == "profile":
        (upgrade.live / "app/.env").write_text("changed")
    elif fault == "marker":
        (upgrade.user / ".sugaragent-profile").rename(upgrade.user / "missing")
    else:
        write(upgrade.user / "workspace/late", "new")
    assert upgrade.migrate("--verify").returncode
    upgrade.assert_original(upgrade.swap())
    assert len(list(upgrade.backup.iterdir())) == 1


@pytest.mark.parametrize("fault", ["record", "ordinary", "credentials", "orphan", "permission"])
def test_conflicting_user_extensions_are_preserved_for_review(upgrade, fault):
    old = upgrade.old / RUNTIME
    if fault == "record":
        write(old / "runtime-manifest.json",
              '{"pythonLayer":{"records":{"builtin-1.dist-info/RECORD":"changed"}}}')
    elif fault == "ordinary":
        write(old / SITE / "builtin-1.dist-info/RECORD", "builtin/__init__.py,,\n")
        write(old / SITE / "builtin/__init__.py", "old")
        write(old / SITE / "builtin/manual.py", "user")
        write(upgrade.new / RUNTIME / SITE / "builtin/__init__.py", "new")
    elif fault == "credentials":
        (old / "config.bin").symlink_to(old / "app/.env")
    elif fault == "orphan":
        write(old / "workspace/missing.sqlite-wal", "data")
    else:
        upgrade.user.mkdir(parents=True)
        upgrade.user.chmod(0o777)
    upgrade.assert_original(upgrade.migrate())
    assert not upgrade.live.exists()


def test_rollback_to_v1_retains_both_generations_and_retry(upgrade):
    (upgrade.old / RUNTIME / "workspace").rename(upgrade.root / "unused")
    write(upgrade.user / ".sugaragent-profile", "v1\n", 0o600)
    for item in (upgrade.live, upgrade.live / "workspace", upgrade.live / "python-site"):
        item.mkdir(mode=0o700)
    original = upgrade.live.stat().st_ino
    write(upgrade.live / "workspace/pre", "v1")
    assert not upgrade.migrate().returncode
    write(upgrade.live / "workspace/post", "v2")
    assert not upgrade.migrate("--rollback").returncode
    assert upgrade.live.stat().st_ino == original
    assert (upgrade.live / "workspace/pre").read_text() == "v1"
    retained = next(upgrade.user.glob(".profile-generation-*/retained-profile"))
    assert (retained / "workspace/post").read_text() == "v2"
    assert not upgrade.migrate().returncode
    assert (retained / "workspace/post").read_text() == "v2"
    assert len(list(upgrade.backup.iterdir())) == 2


@pytest.mark.parametrize("primary", [True, False])
def test_dotenv_discovery_preserves_original_bytes_and_precedence(upgrade, primary):
    runtime = upgrade.old / RUNTIME
    fallback = runtime / ".env"
    write(fallback, "# 旧配置\r\nUNIQUE_NAME='a = b # c'\r\n")
    initial = fallback.read_bytes()
    if not primary:
        (runtime / "app/.env").rename(upgrade.root / "unused-primary")
    result = upgrade.migrate()
    assert not result.returncode, result.stderr
    selected = upgrade.live / "app/.env"
    assert selected.read_bytes() == (b"ASK_USER_ENABLED=0\n" if primary else initial)
    assert selected.stat().st_mode & 0o777 == 0o600
    if primary:
        assert (upgrade.live / ".env").read_bytes() == initial
        assert (upgrade.live / ".env").stat().st_mode & 0o777 == 0o600
    assert next(upgrade.backup.glob("*/legacy/.env")).read_bytes() == initial
    assert fallback.read_bytes() == initial
    assert not upgrade.migrate("--verify").returncode
    assert not upgrade.swap().returncode
    assert not fallback.exists()
