"""macOS release tests. Deliberately no real processes, signals or sockets outside the fixture."""
import json
from hashlib import sha256
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import zipfile

import pytest
from tests.test_upgrade_mac import SCRIPT, SITE, RUNTIME, write

ARTIFACT = os.environ.get("SUGARAGENT_TEST_MAC_ZIP")
LEGACY = os.environ.get("SUGARAGENT_TEST_LEGACY_MAC_ZIP")
EXTERNAL = os.environ.get("SUGARAGENT_TEST_PREVIOUS_EXTERNAL_MAC_ZIP")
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

    def read_legacy_data(self):
        subprocess.run([self.python, "-I", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
import mac_profile
mac_profile.activate()
from host_site import ensure_host_site_on_path
ensure_host_site_on_path()
from runtime_v2.event_log import SessionEventLog
from plugins.manager import PluginManager
from plugins.storage import plugin_storage_layout
import custom, extra_native
assert extra_native.dumps(custom.answer) == b'42'
root = mac_profile.DATA
history = SessionEventLog(root / 'workspace/sessions').read_all('s')
assert len(history) == 1 and history[0].payload['content'] == '保留'
installed = {p.id:p for p in PluginManager().discover()}
third = installed['third-party']
assert not third.system_builtin and third.root == root / 'plugins/third-party'
assert (third.root / 'state.db').read_text() == 'user-state'
assert installed['browser-use'].root == mac_profile.CODE / 'plugins/browser-use'
assert (plugin_storage_layout('browser-use').data_dir / 'state.json').read_text() == '{"items":[1]}'
""", self.runtime / "app"], check=True, env=self.env)
        self.verify()

    def run(self, *args, error=False, migrate=False, **env):
        command = ([SCRIPT.with_name("migrate-mac.sh"), ARTIFACT, "--app", self.target,
                    "--backup-root", self.backups] if migrate else
                   [SCRIPT, ARTIFACT, "--app", self.target, "--no-launch"])
        result = subprocess.run(["/bin/bash", *command, *args],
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
    assert not instance.user.exists() and not instance.backups.exists()
    instance.check()
    assert (instance.user / ".sugaragent-profile").read_bytes() == b"v2\n"
    assert instance.data.stat().st_mode & 0o777 == 0o700
    # Exercise a real pip without network or a simulated installer.
    wheel = instance.root / "probe_local-1.0-py3-none-any.whl"
    metadata = "probe_local-1.0.dist-info/"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("probe_local.py", "number = 91\n")
        archive.writestr(metadata + "METADATA", "Metadata-Version: 2.1\nName: probe-local\nVersion: 1.0\n")
        archive.writestr(metadata + "WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr(metadata + "RECORD", "".join(name + ",,\n" for name in
                         [*archive.namelist(), metadata + "RECORD"]))
    subprocess.run([instance.python, "-m", "pip", "install", "--no-index", "--no-deps", wheel],
                   cwd=instance.home, check=True, env=instance.env)
    installed = instance.data / "python-site/probe_local.py"
    subprocess.run([instance.python, "-c",
                    "import sys,probe_local; assert probe_local.__file__==sys.argv[1] and probe_local.number==91",
                    installed], cwd=instance.home, check=True, env=instance.env)
    subprocess.run([instance.python, "-IBS", "-c", """
from pathlib import Path
import json, runpy, sys
runtime = Path(sys.argv[1])
expected = json.loads((runtime / 'runtime-manifest.json').read_bytes())['pythonLayer']
found = runpy.run_path(sys.argv[2])['inventory'](runtime / sys.argv[3])
for key in ('sealedSha256', 'records', 'machine', 'abi', 'files'):
    assert found[key] == expected[key], key
""", instance.runtime, SCRIPT.with_name("stage-python-macos.py"), SITE], check=True, env=instance.env)
    instance.verify()


@pytest.mark.skipif(not LEGACY, reason="requires a previous release ZIP")
@pytest.mark.parametrize("mode", ["in-bundle", "external", "rollback", "interrupted"])
def test_signed_payload_upgrade(tmp_path, mode):
    app = Installation(tmp_path)
    root, home, target = app.root, app.home, app.target
    backups, runtime, live = app.backups, app.runtime, app.data
    subprocess.run(["ditto", "-x", "-k", LEGACY, root], check=True)
    app.verify()
    old_inode = target.stat().st_ino
    dotenv = "# 用户原文\r\nCUSTOM_TEST='a # b = 值'\r\nASK_USER_ENABLED=0\r\n"
    write(runtime / "app/.env", dotenv, 0o600)
    write(runtime / ".sugaragent/trust.json", '{"preserved":true}', 0o600)
    write(runtime / "config.bin", "opaque", 0o600)
    write(runtime / ".config/db.sqlite", "config", 0o600)
    write(runtime / "plugins/third-party/.myagent-plugin/plugin.json",
          '{"schema_version":1,"id":"third-party","name":"Legacy","version":"1.0.1"}')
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
        write(runtime / "app/.env", dotenv + f"WORK_DIR={runtime}/workspace\nSKILLS_DIR=workspace/skills\n", 0o600)
    write(host / "custom.py", "answer=42\n", 0o600)
    event = data / "workspace/sessions/s/events.jsonl"
    write(event, '{"seq":1,"session_id":"s","type":"user_turn_committed","payload":{"content":"保留"}}\n', 0o600)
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
    if mode == "in-bundle":
        assert "迁移" in app.run(error=True).stderr
        assert not live.exists() and target.stat().st_ino == old_inode
    app.run(migrate=True)
    assert target.stat().st_ino == old_inode
    for path, original in expected.items():
        assert (path.read_bytes(), path.stat().st_mode) == original
    receipt = json.loads((app.user / ".migration-completed").read_bytes())
    if mode == "in-bundle":
        app.run("--verify", migrate=True)
        app.run(migrate=True)
    def same_files():
        return {p: (p.stat().st_ino, p.stat().st_mode, p.read_bytes()) for p in tracked.values()}
    identities = same_files()
    original_profile = live.stat().st_ino
    generation_root = root / ".SugarAgent.app.releases"
    if mode == "interrupted":
        hook = root / "interrupt"
        write(hook, 'mv() { case "$1" in */unpacked/SugarAgent.app) trap - EXIT; exit 81;; esac; /bin/mv "$@"; }\n')
        result = app.run(error=True, BASH_ENV=str(hook))
        assert result.returncode == 81 and not target.exists()
        assert (generation_root / "pending").exists()
        app.run("--recover")
        assert target.stat().st_ino == old_inode and same_files() == identities
        for path, original in expected.items():
            assert (path.read_bytes(), path.stat().st_mode) == original
    if mode == "rollback":
        write(root / "bin/mv", '#!/bin/sh\ncase "$1" in */unpacked/SugarAgent.app) exit 1;; esac\nexec /bin/mv "$@"\n', 0o755)
        assert "回滚到旧版本" in app.run(error=True).stderr
        assert target.stat().st_ino == old_inode and same_files() == identities
        for path, original in expected.items():
            assert (path.read_bytes(), path.stat().st_mode) == original
        return
    app.run("--require-sealed")
    assert target.stat().st_ino != old_inode
    assert (backups / "old/workspace/a").read_text() == "older"
    assert same_files() == identities and live.stat().st_ino == original_profile
    completed = json.loads((generation_root / "latest").read_bytes())
    manifest = Path(receipt["backup"]) / "backup-manifest.json"
    meta = json.loads(manifest.read_bytes())
    assert meta["target"]["manifestSha256"] and meta["source"]["manifestSha256"]
    assert (generation_root / completed["nonce"] / "previous.app").stat().st_ino == old_inode
    assert len(list(backups.glob("*/backup-manifest.json"))) == 1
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
    app.read_legacy_data()
    if mode == "in-bundle":
        write(live / "workspace/added-before-repeat", "newer", 0o600)
        before = target.stat().st_ino
        def files():
            return {str(p.relative_to(live)): (p.stat().st_ino, p.stat().st_mode, p.read_bytes())
                    for p in live.rglob("*") if p.is_file()}
        saved = files()
        app.run()
        assert files() == saved and live.stat().st_ino == original_profile
        assert len(list(backups.glob("*/backup-manifest.json"))) == 1
        app.check()
        assert (live / "workspace/added-before-repeat").read_text() == "newer"
        assert tracked[event].read_bytes() == expected[event][0]
        assert (live / "plugins/third-party/state.db").read_text() == "user-state"
        write(live / "workspace/added-after-repeat", "do not lose", 0o600)
        app.run("--rollback")
        assert target.stat().st_ino == before
        assert (live / "workspace/added-before-repeat").read_text() == "newer"
        assert (live / "workspace/added-after-repeat").read_text() == "do not lose"
        assert live.stat().st_ino == original_profile
        app.check()
        # Direct replacement with ditto and rename, without either script.
        direct = root / "direct"
        direct.mkdir()
        subprocess.run(["ditto", "-x", "-k", ARTIFACT, direct], check=True)
        saved = files()
        target.rename(root / "prior-direct.app")
        (direct / "SugarAgent.app").rename(target)
        assert files() == saved and live.stat().st_ino == original_profile
        app.check()
        assert tracked[event].read_bytes() == expected[event][0]
        assert (live / "plugins/third-party/state.db").read_text() == "user-state"
        output = subprocess.check_output([app.python, "-c", "import custom,extra_native;print(extra_native.dumps(custom.answer))"],
                                         text=True, env=app.env, cwd=app.home)
        assert "42" in output
        app.read_legacy_data()
        assert (live / "app/.env").read_bytes() == expected[runtime / "app/.env"][0]
        app.verify()


@pytest.mark.skipif(not EXTERNAL, reason="requires an earlier external-layout ZIP")
def test_external_builds_preserve_index_permissions_and_idempotency(tmp_path):
    """Exercise two different signed builds. No server or real task is started."""
    app = Installation(tmp_path)
    subprocess.run(["ditto", "-x", "-k", EXTERNAL, app.root], check=True)
    app.check()
    manifest = app.runtime / "runtime-manifest.json"
    first = manifest.read_bytes()

    def state(step):
        app.verify()
        result = subprocess.check_output([app.python, "-IB", "-c", """
import sys, os, json
sys.path.insert(0, sys.argv[1])
import mac_profile as profile
profile.activate()
from runtime_v2.event_log import SessionEventLog
from security.store import SecurityStore, security_state_dir
from session_control.store import ControlStore
from history_global_index import _build, search, indexed_paths
from pathlib import Path
work = Path(os.environ['WORK_DIR'])
root = work / 'sessions'
events = SessionEventLog(root)
path = events.event_path('probe')
security = SecurityStore()
control = ControlStore(security_state_dir().parent / 'session-control/control.sqlite3')
create = sys.argv[2] == 'seed'
if create:
    security.add_permission_rule(source='user', behavior='deny', action='write', pattern='offline-fixture')
    events.append('probe','user_turn_committed',{'content':'offline query sentinel'})
    _build(root, path, lambda e:(str(e['seq']), e['payload']['content']))
    control.put('cursor', 'fixture', {'last': 7})
permissions = [r for r in security.list_permission_rules() if r['pattern']=='offline-fixture']
assert len(permissions)==1 and permissions[0]['behavior']=='deny'
assert control.get('cursor','fixture')['last']==7
entry, replay = control.admit('local-fixture','test-key','session.send', {'session_id':'probe'})
assert replay == (not create)
assert str(path) in indexed_paths(root)
assert search(root, ['sentinel'], limit=10, allowed_paths=[path])[0][3]=='1'
assert len(events.read_all('probe')) == 1
print(json.dumps([entry['id'], permissions[0]['id'], path.stat().st_ino]))
""", app.runtime / "app", step], text=True, cwd=app.data, env=app.env)
        app.verify()
        return json.loads(result.strip().splitlines()[-1])

    def inventory():
        return {p:(p.stat().st_ino, p.stat().st_mode, p.stat().st_mtime_ns, sha256(p.read_bytes()).digest())
                for p in app.home.rglob("*") if p.is_file()}

    original = state("seed")
    before = inventory()
    app.run()
    assert before == inventory() and not app.backups.exists()
    assert first != manifest.read_bytes()
    assert state("replay") == original
    before = inventory()
    app.run("--rollback")
    assert before == inventory() and first == manifest.read_bytes()
    assert state("replay") == original
