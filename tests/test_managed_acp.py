"""Real offline npm, generated packages, no network, user projects or ACP server."""
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile

import pytest

from scripts.managed_acp import install

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX pilot")
FLAG = "SUGARAGENT_ACP_MANAGED_INSTALL"


def package(project, name, files, **extra):
    body = io.BytesIO()
    meta = {"name": name, "version": "1.0.0", **extra}
    with tarfile.open(mode="w:gz", fileobj=body) as tar:
        for filename, text in {**files, "package.json": json.dumps(meta)}.items():
            data = text.encode()
            info = tarfile.TarInfo("package/" + filename)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    checksum = hashlib.sha512(body.getvalue())
    (project / (checksum.hexdigest() + ".tgz")).write_bytes(body.getvalue())
    return dict(meta, integrity="sha512-" + base64.b64encode(checksum.digest()).decode(),
                resolved=f"https://registry.npmjs.org/{name}/-/{name}-1.0.0.tgz")


def fixture(project, count=2):
    project.mkdir()
    deps = {f"agent{i}": "1.0.0" for i in range(count)}
    packages = {"": {"name": "managed", "version": "1.0.0", "dependencies": deps}}
    zod = package(project, "zod", {"index.js": "module.exports = 'validated';\n" + " " * 8192})
    for i, name in enumerate(deps):
        rel = f"node_modules/{name}"
        code = ("#!/usr/bin/env node\n" +
                ("import z from 'zod';console.log(z)" if i else "console.log(require('zod'))"))
        script = "cli.mjs" if i else "cli.cjs"
        packages[rel] = package(project, name, {script: code}, dependencies={"zod": "1.0.0"}, bin={name: script})
        packages[rel + "/node_modules/zod"] = zod
    data = json.dumps({"name": "managed", "version": "1.0.0", "lockfileVersion": 3, "packages": packages}).encode()
    (project / "package-lock.json").write_bytes(data)
    (project / ".npmrc").write_text("ignore-scripts=false\n")
    return hashlib.sha256(data).hexdigest()


def test_disabled_and_untrusted_inputs_publish_nothing(tmp_path, monkeypatch):
    project, new = tmp_path / "input", tmp_path / "v1"
    digest = fixture(project)
    monkeypatch.delenv(FLAG, raising=False)
    with pytest.raises(PermissionError):
        install(project, new, digest, "agent0")
    monkeypatch.setenv(FLAG, "1")
    if not shutil.which("npm"):
        pytest.skip("requires npm")
    with pytest.raises(ValueError, match="lock digest"):
        install(project, new, "0" * 64, "agent0")
    next(project.glob("*.tgz")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="tarball"):
        install(project, new, digest, "agent0")
    assert not new.exists()


@pytest.mark.skipif(not shutil.which("npm"), reason="requires npm")
def test_offline_generation_reuse_rollback_and_permissions(tmp_path, monkeypatch):
    from acp_bridge.client import parse_targets
    from acp_bridge.outbound import fingerprint
    monkeypatch.setenv(FLAG, "1")
    project, first, second = tmp_path / "input", tmp_path / "v1", tmp_path / "v2"
    digest = fixture(project)
    result = subprocess.run([sys.executable, "-m", "scripts.managed_acp", project, first,
                             "--lock-sha256", digest, "--entry", "agent0"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    info = json.loads(result.stdout)
    assert info["matchingPackages"] == 1
    assert info["treeSha256"] and info["lockSha256"] == digest
    assert not (project / "node_modules").exists()
    with pytest.raises(FileExistsError):
        install(project, first, digest, "agent0")
    next_info = install(project, second, digest, "agent0")
    def parsed(report):
        return parse_targets(json.dumps({"peer": report["target"]}))["peer"]
    old, new = parsed(info), parsed(next_info)
    assert fingerprint(old) != fingerprint(new)
    assert old.permission == new.permission == "reject" and not new.session_control
    for target in (old, new):
        assert subprocess.check_output([target.command, *target.args], text=True).strip() == "validated"
    modules = second / "node_modules"
    assert subprocess.check_output([modules / ".bin/agent1"], text=True).strip() == "validated"
    a, b = [modules / f"agent{i}/node_modules/zod/index.js" for i in range(2)]
    assert not a.samefile(b)
    b.write_text("module.exports='updated'")
    assert a.read_text() != b.read_text()
    assert subprocess.check_output([modules / ".bin/agent1"], text=True).strip() == "updated"
    assert subprocess.check_output([old.command, *old.args], text=True).strip() == "validated"
    assert not list(tmp_path.glob(".acp-*"))
