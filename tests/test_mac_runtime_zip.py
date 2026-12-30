"""macOS release tests. Deliberately no real processes, signals or sockets outside the fixture."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest
from tests.test_upgrade_mac import SCRIPT, SITE, RUNTIME, write

ARTIFACT = os.environ.get("SUGARAGENT_TEST_MAC_ZIP")
LEGACY = os.environ.get("SUGARAGENT_TEST_LEGACY_MAC_ZIP")
pytestmark = pytest.mark.skipif(sys.platform != "darwin" or not ARTIFACT, reason="requires a local test ZIP")


class Installation:
    def __init__(self, root):
        self.root = root.resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.target = self.root / "SugarAgent.app"
        self.runtime = self.target / RUNTIME
        self.user = self.home / "Library/Application Support/SugarAgent"
        self.data = self.user / "runtime-data-v1"
        self.backups = self.home / "backups"
        self.python = self.runtime / "python/bin/python3"
        write(self.root / "bin/ps", "#!/bin/sh\nexit 0\n", 0o755)
        self.env = {"HOME":str(self.home), "TMPDIR":str(self.root), "LANG":"en_US.UTF-8",
                    "PATH":f"{self.root}/bin:/usr/bin:/bin:/usr/sbin:/sbin", "PIP_NO_INDEX":"1",
                    "PIP_DISABLE_PIP_VERSION_CHECK":"1"}

    def verify(self):
        subprocess.run(["codesign", "--verify", "--deep", "--strict", self.target], check=True)

    def run(self, *args, error=False, **env):
        result = subprocess.run(["/bin/bash", SCRIPT, ARTIFACT, "--app", self.target,
                                 "--backup-root", self.backups, "--no-launch", *args],
                                capture_output=True, text=True, timeout=210, env={**self.env, **env})
        if bool(result.returncode) != error:
            pytest.fail(result.stdout + result.stderr)
        return result

    def check(self):
        self.verify()
        for name in ("app/.env", "workspace", "logs", ".config", ".sugaragent", "plugins/third-party"):
            assert not (self.runtime / name).exists()
        assert not any(p.stat().st_mode & 0o222 for p in [self.runtime, *self.runtime.rglob("*")]
                       if not p.is_symlink())
        probe = subprocess.check_output([self.python, "-I", "-B", self.runtime / "app/mac_profile.py",
                                         self.user], env=self.env, text=True)
        assert json.loads(probe)["cwd"] == str(self.data)
        check = subprocess.check_output([self.python, "-B", self.runtime / "app/main.py", "--check-profile"],
                                        cwd=self.data, env=self.env, text=True, timeout=60)
        paths = json.loads(check.splitlines()[-1])
        for key, rel in [("workspace","workspace"), ("logs","logs"), ("hostSite","python-site"),
                         ("pluginState",".config/plugins-state.json"), ("dotenv","app/.env")]:
            assert paths[key] == str(self.data / rel)
        assert paths["plugins"][:2] == [str(self.runtime / "plugins"), str(self.data / "plugins")]
        site = self.runtime / SITE
        subprocess.run([self.python, "-I", "-B", "-m", "pip", "check"], check=True, env=self.env)
        assert (site / "bin/rg").samefile(self.runtime / "python/bin/rg")
        for binary in [site / "bin/rg", self.runtime / "python/bin/rg", self.runtime / "node/node"]:
            subprocess.run([binary, "--version"], check=True, env=self.env)
        self.verify()


def test_signed_first_install(tmp_path):
    instance = Installation(tmp_path)
    instance.run()
    instance.check()
    assert (instance.user / ".sugaragent-profile").read_bytes() == b"v2\n"
    assert instance.data.stat().st_mode & 0o777 == 0o700


@pytest.mark.skipif(not LEGACY, reason="requires a previous release ZIP")
@pytest.mark.parametrize("mode", ["in-bundle", "external", "rollback", "interrupted"])
def test_signed_payload_upgrade(tmp_path, mode):
    app = Installation(tmp_path)
    root, home, target = app.root, app.home, app.target
    backups, runtime, live = app.backups, app.runtime, app.data
    subprocess.run(["ditto", "-x", "-k", LEGACY, root], check=True)
    app.verify()
    old_inode = target.stat().st_ino
    write(runtime / "app/.env", "ASK_USER_ENABLED=0\n", 0o600)
    write(runtime / ".sugaragent/trust.json", '{"preserved":true}', 0o600)
    write(runtime / "config.bin", "opaque", 0o600)
    write(runtime / ".config/db.sqlite", "config", 0o600)
    write(runtime / "plugins/third-party/.myagent-plugin/plugin.json", '{"id":"third-party"}')
    write(runtime / "plugins/third-party/state.db", "user-state", 0o600)
    write(runtime / "plugins/browser-use/state.json", '{"items":[1]}', 0o600)
    write(runtime / "logs/history.log", "previous")
    write(backups / "old/workspace/a", "older")
    site = runtime / SITE
    native = next((site / "orjson").glob("orjson.*so"))
    write(site / "extra_native/__init__.py", "from .orjson import dumps\n")
    shutil.copy2(native, site / "extra_native" / native.name)
    write(site / "extra_native-1.dist-info/METADATA", "Name: extra-native\nVersion: 1\n")
    write(site / "extra_native-1.dist-info/RECORD", f"extra_native/__init__.py,,\nextra_native/{native.name},,\n")
    data, host = runtime, runtime / ".config/python-site"
    if mode == "external":
        write(app.user / ".sugaragent-profile", "v1\n", 0o600)
        data, host = live, live / "python-site"
        for directory in (data, data / "workspace", host):
            directory.mkdir(mode=0o700)
    else:
        write(runtime / "app/.env", f"WORK_DIR={runtime}/workspace\nSKILLS_DIR=workspace/skills\n", 0o600)
    write(host / "custom.py", "answer=42\n", 0o600)
    event = data / "workspace/sessions/s/events.jsonl"
    write(event, '{"seq":1,"type":"user_turn_committed","payload":{"content":"保留"}}\n', 0o600)
    db = runtime / "plugins/browser-use/state.db"
    # Close the process without SQLite checkpointing away the WAL.
    subprocess.run([sys.executable, "-I", "-B", "-c",
                    "import os,sqlite3,sys;db=sqlite3.connect(sys.argv[1]);db.execute('pragma journal_mode=wal');"
                    "db.execute('create table data(id int)');db.execute('insert into data values (43)');"
                    "db.commit();os._exit(0)", db], check=True)
    tracked = {runtime / p: live / p for p in ("app/.env", ".config/db.sqlite", ".sugaragent/trust.json",
               "config.bin", "plugins/third-party/state.db", "plugins/third-party/.myagent-plugin/plugin.json",
               "logs/history.log")}
    state = live / "workspace/.config/plugins/browser-use/data"
    for name in ("state.json", "state.db", "state.db-wal", "state.db-shm"):
        tracked[db.parent / name] = state / name
    tracked.update({site / "extra_native" / native.name:live / "python-overlay/extra_native" / native.name,
                    host / "custom.py":live / "python-site/custom.py", event:live / event.relative_to(data)})
    expected = {p:(p.read_bytes(), p.stat().st_mode) for p in tracked}
    if mode == "interrupted":
        hook = root / "interrupt"
        write(hook, 'mv() { case "$1" in */unpacked/SugarAgent.app) trap - EXIT; exit 81;; esac; /bin/mv "$@"; }\n')
        result = app.run(error=True, BASH_ENV=str(hook))
        assert result.returncode == 81 and not target.exists()
        assert (app.user / ".upgrade-pending").exists()
        app.run("--recover")
        assert target.stat().st_ino == old_inode and not live.exists()
        for path, original in expected.items():
            assert (path.read_bytes(), path.stat().st_mode) == original
    if mode == "rollback":
        write(root / "bin/mv", '#!/bin/sh\ncase "$1" in */unpacked/SugarAgent.app) exit 1;; esac\nexec /bin/mv "$@"\n', 0o755)
        assert "回滚到旧版本" in app.run(error=True).stderr
        assert target.stat().st_ino == old_inode and not live.exists()
        for path, original in expected.items():
            assert (path.read_bytes(), path.stat().st_mode) == original
        return
    app.run("--require-sealed")
    assert target.stat().st_ino != old_inode
    assert (backups / "old/workspace/a").read_text() == "older"
    completed = json.loads((app.user / ".upgrade-last").read_bytes())
    manifest = Path(completed["backup"]) / "backup-manifest.json"
    meta = json.loads(manifest.read_bytes())
    assert meta["target"]["manifestSha256"] and meta["source"]["manifestSha256"]
    assert Path(meta["previousBundle"]).stat().st_ino == old_inode
    for path, original in expected.items():
        deployed = tracked[path]
        assert (deployed.read_bytes(), deployed.stat().st_mode) == original
        backup = manifest.parent / (Path("legacy") / path.relative_to(runtime) if path.is_relative_to(runtime)
                                   else Path("desktop-profile/runtime-data-v1") / path.relative_to(data))
        assert backup.read_bytes() == original[0] and not deployed.samefile(backup)
    with sqlite3.connect(state / "state.db") as db_handle:
        assert db_handle.execute("select id from data").fetchone() == (43,)
        assert db_handle.execute("pragma integrity_check").fetchone() == ("ok",)
    db_handle.close()
    app.check()
    subprocess.run([app.python, "-I", "-B", "-c",
                    "import sys;sys.path.insert(0,sys.argv[1]);import mac_profile;mac_profile.activate();"
                    "from host_site import ensure_host_site_on_path;ensure_host_site_on_path();"
                    "import custom,extra_native;assert extra_native.dumps(custom.answer)==b'42'",
                    runtime / "app"], check=True, env=app.env)
    app.verify()
    if mode == "in-bundle":
        write(live / "workspace/added-before-repeat", "newer", 0o600)
        before = target.stat().st_ino
        app.run()
        app.check()
        assert (live / "workspace/added-before-repeat").read_text() == "newer"
        assert tracked[event].read_bytes() == expected[event][0]
        assert (live / "plugins/third-party/state.db").read_text() == "user-state"
        write(live / "workspace/added-after-repeat", "do not lose", 0o600)
        app.run("--rollback")
        assert target.stat().st_ino == before
        assert (live / "workspace/added-before-repeat").read_text() == "newer"
        saved, = app.user.glob(".profile-generation-*/failed-profile/workspace/added-after-repeat")
        assert saved.read_text() == "do not lose"
        app.check()
