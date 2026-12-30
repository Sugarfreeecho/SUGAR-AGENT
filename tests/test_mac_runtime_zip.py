"""Optional integration test with a locally built arm64 zip, never the installed app."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from tests.test_upgrade_mac import SCRIPT, SITE, RUNTIME, write

ARTIFACT = os.environ.get("SUGARAGENT_TEST_MAC_ZIP")
pytestmark = pytest.mark.skipif(sys.platform != "darwin" or not ARTIFACT, reason="requires a local test ZIP")


@pytest.mark.parametrize("mode", ["in-bundle", "external", "rollback", "require-sealed"])
def test_signed_payload_upgrade(tmp_path, mode):
    root = tmp_path.resolve()
    home = root / "home"
    backups = home / "backups"
    target = root / "SugarAgent.app"
    runtime = target / RUNTIME
    home.mkdir(mode=0o700)
    subprocess.run(["ditto", "-x", "-k", ARTIFACT, root], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", target], check=True)
    write(root / "bin/ps", "#!/bin/sh\nexit 0\n", 0o755)  # no process scanning or signals
    write(runtime / "app/.env", "ASK_USER_ENABLED=0\n", 0o600)
    write(runtime / ".sugaragent/trust.json", '{"preserved":true}', 0o600)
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
    write(site / "extra_native-1.dist-info/METADATA", "Name: extra-native\n")
    write(site / "extra_native-1.dist-info/RECORD", f"extra_native/__init__.py,,\nextra_native/{native.name},,\n")
    data = runtime
    host = runtime / ".config/python-site"
    if mode == "external":
        user = home / "Library/Application Support/SugarAgent"
        write(user / ".sugaragent-profile", "v1\n", 0o600)
        data = user / "runtime-data-v1"
        host = data / "python-site"
        for directory in (data, data / "workspace", host):
            directory.mkdir(mode=0o700)
    write(host / "custom.py", "answer=42\n", 0o600)
    event = data / "workspace/sessions/s/events.jsonl"
    write(event, '{"seq":1,"type":"user_turn_committed","payload":{"content":"保留"}}\n', 0o600)
    if mode == "rollback":
        write(root / "bin/mv", '#!/bin/sh\ncase "$1" in */unpacked/SugarAgent.app) exit 1;; esac\nexec /bin/mv "$@"\n', 0o755)
    tracked = [runtime / p for p in ("app/.env", ".config/db.sqlite", ".sugaragent/trust.json",
               "plugins/third-party/state.db", "plugins/third-party/.myagent-plugin/plugin.json",
               "plugins/browser-use/state.json", "logs/history.log")]
    tracked.extend((site / "extra_native" / native.name, host / "custom.py", event))
    expected = {p: (p.read_bytes(), p.stat().st_mode) for p in tracked}
    old_inode = target.stat().st_ino
    result = subprocess.run(["/bin/bash", SCRIPT, ARTIFACT, "--app", target, "--backup-root", backups,
                             "--no-launch", *(["--require-sealed"] if mode == "require-sealed" else [])],
                            capture_output=True, text=True, timeout=180,
                            env={"HOME": str(home), "TMPDIR": str(root), "LANG": "en_US.UTF-8",
                                 "PATH": f"{root}/bin:/usr/bin:/bin:/usr/sbin:/sbin"})
    if mode == "require-sealed":
        assert result.returncode != 0 and "回填后签名校验失败" in result.stderr, result.stderr
        assert target.stat().st_ino == old_inode
    elif mode == "rollback":
        assert result.returncode != 0 and "回滚到旧版本" in result.stderr, result.stderr
        assert target.stat().st_ino == old_inode
    else:
        assert not result.returncode, result.stderr
        assert target.stat().st_ino != old_inode
    assert (backups / "old/workspace/a").read_text() == "older"
    manifest, = backups.glob("*/backup-manifest.json")
    assert json.loads(manifest.read_bytes())["target"]["manifestSha256"]
    for path, original in expected.items():
        assert (path.read_bytes(), path.stat().st_mode) == original
        backup = manifest.parent / (path.relative_to(runtime) if path.is_relative_to(runtime)
                                   else Path("desktop-profile/runtime-data-v1") / path.relative_to(data))
        assert backup.read_bytes() == original[0] and not path.samefile(backup)
    if mode == "external":
        assert not (runtime / "workspace").exists() and not (runtime / ".config/python-site").exists()
    python = runtime / "python/bin/python3"
    subprocess.run([python, "-I", "-B", "-c",
                    "import sys;sys.path.insert(0,sys.argv[1]);import custom,extra_native;"
                    "assert extra_native.dumps(custom.answer)==b'42'", host], check=True)
    subprocess.run([python, "-I", "-B", "-m", "pip", "check"], check=True,
                   env={"HOME": str(home), "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INDEX": "1"})
    assert (site / "bin/rg").samefile(runtime / "python/bin/rg")
    for binary in [site / "bin/rg", runtime / "python/bin/rg", runtime / "node/node"]:
        subprocess.run([binary, "--version"], check=True)
