"""Disposable, offline installer fixture. No user package trees."""
import base64
import json
import os
import shutil
import subprocess
import sys

import pytest


def package(root, peer, *, version="4.6.6", body="local", label="x"):
    relative = f"node_modules/{peer}/node_modules/zod"
    target = root / relative
    target.mkdir(parents=True)
    (target / "index.js").write_text(f"module.exports = '{body}'")
    (target / "package.json").write_text(json.dumps({"name": "zod", "version": version}))
    return relative, {"version": version, "integrity": "sha512-" + base64.b64encode(label.encode() * 64).decode()}


@pytest.mark.parametrize("copy_only", [False, True])
def test_same_version_clones_keep_distinct_node_modules_and_writes(tmp_path, monkeypatch, copy_only):
    from scripts import stage_acp_dependencies as stage
    node = shutil.which("node")
    if not node:
        pytest.skip("requires Node")
    source = tmp_path / "source"
    output = tmp_path / "staging"
    packages = dict([package(source, "a"), package(source, "b"), package(source, "c", version="4.6.7"),
                     package(source, "d", body="different"), package(source, "e", label="y")])
    if copy_only:
        monkeypatch.setattr(stage, "clone_file", lambda *a: False)
    report = stage.stage_zod(source, output, packages)
    assert report["matchingPackages"] == 1
    assert report["copiedFiles"] + report["clonedFiles"] == 10
    if copy_only:
        assert report["clonedFiles"] == 0
    with pytest.raises(FileExistsError):
        stage.stage_zod(source, output, packages)
    a, b = [output / p / "index.js" for p in list(packages)[:2]]
    assert not a.samefile(b) and a.stat().st_nlink == b.stat().st_nlink == 1
    a.write_text("module.exports='updated'")
    js = """const {createRequire} = require('node:module'), path = require('node:path')
const loaders = ['a','b','c','d','e'].map(p=>createRequire(path.resolve('node_modules',p,'main.js')))
console.log(JSON.stringify([loaders.map(r=>r('zod')),new Set(loaders.map(r=>r.resolve('zod'))).size]))"""
    values, count = json.loads(subprocess.check_output([node, "-e", js], cwd=output))
    assert count == 5
    assert values == ["updated", "local", "local", "different", "local"]
    assert (source / next(iter(packages)) / "index.js").read_text() == b.read_text()


def test_redirects_and_unverified_packages_are_rejected(tmp_path):
    from scripts.stage_acp_dependencies import stage_zod
    source = tmp_path / "source"
    rel, info = package(source, "a")
    for path, record in [("../node_modules/zod", info), (rel, {"version": "4.6.6"}),
                         (rel, dict(info, version="4.6.7")), (rel, dict(info, hasInstallScript=True))]:
        with pytest.raises(ValueError):
            stage_zod(source, tmp_path / "out", {path: record})
    if sys.platform != "win32":
        os.symlink(source, source / rel / "redirect")
        with pytest.raises(ValueError):
            stage_zod(source, tmp_path / "out", {rel: info})
    assert not (tmp_path / "out").exists()
