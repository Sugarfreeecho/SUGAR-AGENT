"""Offline installer primitive for *new* managed ACP staging trees only.

Caller supplies one trusted lock's selected package entries and the matching,
already integrity-checked extractions for the current user, platform and ABI.
The lock's tarball digest is an identity constraint, not proof of extraction.
Do not use the result as a complete node_modules tree. Discard a failed stage.
scripts.managed_acp invokes this only in an unpublished, offline npm install.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat

from app.clone_file import clone_file


_PACKAGE = re.compile(r"(?:node_modules/(?:@[a-z0-9_-]+/)?[a-z0-9_-][a-z0-9._-]*/)*node_modules/zod")


def _inventory(root: Path):
    if root.is_symlink() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("source is not a private package directory")
    out = []
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        if (path.is_symlink() or path.resolve() != path or path.name == "node_modules"
                or (hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o7022))):
            raise ValueError("unsafe extraction")
        if stat.S_ISDIR(info.st_mode):
            digest = None
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            digest = hashlib.sha256(path.read_bytes()).digest()
        else:
            raise ValueError("unexpected package entry")
        out.append((path.relative_to(root), stat.S_IMODE(info.st_mode), digest))
    return tuple(out)


def _plan(source, packages):
    plan = []
    for rel, locked in packages.items():
        if (not _PACKAGE.fullmatch(rel) or locked.get("hasInstallScript") or locked.get("link")
                or not re.fullmatch(r"sha512-[a-zA-Z0-9+/]{86}==", str(locked.get("integrity", "")))):
            raise ValueError("expected an exact, integrity-pinned Zod leaf")
        src = source / rel
        entries = _inventory(src)
        meta = json.loads((src / "package.json").read_bytes())
        if (meta.get("name") != "zod" or not meta.get("version") or meta["version"] != locked["version"]
                or any(key in meta.get("scripts", {}) for key in ("install", "preinstall", "postinstall"))):
            raise ValueError("package identity mismatch or install hooks")
        key = (meta["version"], locked["integrity"], entries)
        plan.append((rel, key))
    return plan


def stage_zod(source: Path, destination: Path, packages: dict) -> dict:
    """Preserve every resolver path. Copy on write when available, never hard-link."""
    source = source.resolve(strict=True)
    if destination.resolve().is_relative_to(source):
        raise ValueError("stage must be outside the input tree")
    plan = _plan(source, packages)
    destination.mkdir(mode=0o700, exist_ok=False)
    report = dict(matchingPackages=0, clonedFiles=0, clonedBytes=0, copiedFiles=0)
    staged = {}
    for rel, key in plan:
        original = source / rel
        target = destination / rel
        peer = staged.get(key)
        if peer:
            report["matchingPackages"] += 1
        for path, mode, digest in key[2]:
            output = target / path
            if digest is None:
                output.mkdir(mode=0o700, parents=True, exist_ok=False)
            elif peer and clone_file(peer / path, output):
                report["clonedFiles"] += 1
                report["clonedBytes"] += output.stat().st_size
            else:
                shutil.copyfile(original / path, output, follow_symlinks=False)
                if output.is_symlink():
                    raise ValueError("package changed during staging")
                output.chmod(mode)
                report["copiedFiles"] += 1
        for path, mode, digest in reversed(key[2]):
            if digest is None:
                (target / path).chmod(mode)
        if _inventory(target) != key[2]:
            raise ValueError("staged tree does not match verified extraction")
        staged.setdefault(key, target)
    return report


def _share_installed_leaves(source: Path, scratch: Path, packages: dict) -> dict:
    """Only replace verified peers inside a newly installed private generation."""
    report = dict(matchingPackages=0, clonedFiles=0, clonedBytes=0)
    peers = {}
    for rel, key in _plan(source, packages):
        target = source / rel
        peer = peers.setdefault(key, target)
        if peer == target:
            continue
        report["matchingPackages"] += 1
        for path, _, digest in key[2]:
            if digest is None:
                continue
            candidate = scratch / "candidate"
            if not clone_file(peer / path, candidate):
                continue  # npm already supplied a separate regular file.
            if hashlib.sha256(candidate.read_bytes()).digest() != digest:
                raise ValueError("peer changed during installation")
            report["clonedFiles"] += 1
            report["clonedBytes"] += candidate.stat().st_size
            os.replace(candidate, target / path)
        if _inventory(target) != key[2]:
            raise ValueError("cloned package differs from npm extraction")
    return report
