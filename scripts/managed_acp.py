"""Opt-in offline ACP install. Each target names a specific generation.

Run with python -m scripts.managed_acp. Supply a trusted npm v3 lock digest
and local tarballs. No startup hook, mutable "current" alias or user npm tree.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from .stage_acp_dependencies import _PACKAGE, _share_installed_leaves


_NAME = r"(?:@[a-z0-9_-]+/)?[a-z0-9_-][a-z0-9._-]*"
_MODULE = re.compile(rf"node_modules/{_NAME}(?:/node_modules/{_NAME})*")


def _plain(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("expected a private regular file")
    return path.read_bytes()


def _prepare(project, stage, expected):
    raw = _plain(project / "package-lock.json")
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("lock digest mismatch")
    lock = json.loads(raw)
    packages = lock["packages"]
    if lock.get("lockfileVersion") != 3 or "" not in packages or packages[""].get("workspaces"):
        raise ValueError("requires a standalone npm v3 lock")
    # Derive the install request from the pinned root. Ignore the caller's
    # package.json scripts, .npmrc, workspace configuration and node_modules.
    root = packages[""]
    request = {k: root[k] for k in ("name", "version", "dependencies", "optionalDependencies") if k in root}
    for group in ("dependencies", "optionalDependencies"):
        if any(not re.fullmatch(r"\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?", version)
               for version in request.get(group, {}).values()):
            raise ValueError("pin exact root versions")
    for rel, record in packages.items():
        if not rel:
            continue
        if (not _MODULE.fullmatch(rel) or rel.endswith("/") or record.get("link")
                or record.get("hasInstallScript") or record.get("inBundle")):
            raise ValueError(f"unsupported package or install hook: {rel}")
        sri = record.get("integrity", "")
        if not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", sri):
            raise ValueError("missing SHA-512 integrity")
        digest = base64.b64decode(sri[7:], validate=True)
        name = digest.hex() + ".tgz"
        if not (stage / name).exists():
            data = _plain(project / name)
            if hashlib.sha512(data).digest() != digest:
                raise ValueError("tarball digest mismatch")
            (stage / name).write_bytes(data)
        record["resolved"] = "file:" + name
    (stage / "package.json").write_text(json.dumps(request), encoding="utf-8")
    (stage / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    return packages


def _tree_digest(modules):
    digest = hashlib.sha256()
    for item in sorted(modules.rglob("*")):
        info = item.lstat()
        if info.st_uid != os.getuid():
            raise ValueError("unexpected package owner")
        if item.is_symlink():
            value = os.readlink(item)
            if (item.parent.name != ".bin" or os.path.isabs(value)
                    or not item.resolve(strict=True).is_relative_to(modules) or not item.is_file()):
                raise ValueError("redirected npm entry")
        elif info.st_mode & 0o7022:
            raise ValueError("unsafe package permissions")
        elif item.is_dir():
            value = None
        else:
            value = hashlib.sha256(_plain(item)).hexdigest()
        digest.update(json.dumps([str(item.relative_to(modules)), info.st_mode, value]).encode() + b"\n")
    return digest.hexdigest()


def install(project: Path, destination: Path, lock_sha256: str, entry: str) -> dict:
    """Publish a complete new generation. Never run package code or switch active targets."""
    if os.getenv("SUGARAGENT_ACP_MANAGED_INSTALL") != "1" or os.name != "posix":
        raise PermissionError("managed ACP installation is disabled")
    project = project.resolve(strict=True)
    destination = destination.absolute()
    if (destination.resolve() != destination or destination.is_relative_to(project)
            or "node_modules" in destination.parts or destination.parent.stat().st_uid != os.getuid()
            or destination.parent.stat().st_mode & 0o022):
        raise ValueError("use a new generation under a private, separate parent")
    if os.path.lexists(destination):
        raise FileExistsError(destination)
    if not re.fullmatch(r"[a-zA-Z0-9._-]+", entry) or entry in {".", ".."}:
        raise ValueError("expected a top-level npm bin name")
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not node or not npm:
        raise ValueError("requires a local Node and npm toolchain")
    node = str(Path(node).resolve(strict=True))
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".acp-") as scratch:
        base = Path(scratch)
        stage, ready = base / "install", base / "ready"
        stage.mkdir(mode=0o700)
        ready.mkdir(mode=0o700)
        packages = _prepare(project, stage, lock_sha256)
        env = {"HOME": scratch, "TMPDIR": scratch, "PATH": os.path.dirname(node) + os.pathsep + os.defpath,
               "npm_config_userconfig": os.devnull, "npm_config_cache": str(base / "cache")}
        identity = json.loads(subprocess.check_output([node, "-p",
            "JSON.stringify([process.platform,process.arch,process.versions.modules,process.version])"], env=env))
        subprocess.run([node, str(Path(npm).resolve()), "ci", "--offline", "--ignore-scripts",
                        "--no-audit", "--no-fund", "--omit=dev", "--no-update-notifier"],
                       cwd=stage, env=env, check=True, stdout=subprocess.DEVNULL)
        modules = stage / "node_modules"
        before = _tree_digest(modules)
        leaves = {p: row for p, row in packages.items() if _PACKAGE.fullmatch(p) and (stage / p).exists()}
        report = _share_installed_leaves(stage, base, leaves)
        if _tree_digest(modules) != before:
            raise ValueError("install changed during sharing")
        launcher = (modules / ".bin" / entry).resolve(strict=True)
        if not launcher.is_file() or not launcher.is_relative_to(modules) or launcher.suffix not in {".js", ".cjs", ".mjs"}:
            raise ValueError("requires a JS entry within the installed tree")
        # Absolute generation paths participate in the existing AgentTarget
        # fingerprint. Repointing an alias could silently reuse old authority.
        target = dict(command=node, args=[str(destination / launcher.relative_to(stage))], permission="reject")
        report.update(lockSha256=lock_sha256, treeSha256=before, node=identity, target=target)
        modules.rename(ready / "node_modules")
        (ready / "generation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        # Reserve the generation exclusively, then publish with one rename.
        destination.mkdir(mode=0o700)
        ready.rename(destination)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--lock-sha256", required=True)
    parser.add_argument("--entry", required=True)
    print(json.dumps(install(**vars(parser.parse_args())), indent=2))
