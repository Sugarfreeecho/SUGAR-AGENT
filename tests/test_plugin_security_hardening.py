"""Regression tests for plugin security hardening (junctions, links, mtime, cache)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins import security as plugin_security
from plugins.loader import _safe_resource_files
from plugins.security import (
    PluginSecurityError,
    _plugin_tree_fingerprint,
    iter_safe_plugin_files,
    plugin_content_signature,
)


def _create_windows_junction(link_path: Path, target_dir: Path) -> None:
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def _remove_windows_junction(link_path: Path) -> None:
    if link_path.exists() or os.path.lexists(link_path):
        subprocess.run(["cmd", "/c", "rmdir", str(link_path)], capture_output=True)


@pytest.mark.skipif(os.name != "nt", reason="NTFS directory junctions are Windows-specific")
def test_windows_junction_escape_is_blocked_everywhere(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("TOP SECRET", encoding="utf-8")

    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "a.txt").write_text("AAA", encoding="utf-8")
    junc = plugin / "escape_junc"
    _create_windows_junction(junc, outside)
    try:
        with pytest.raises(PluginSecurityError):
            list(iter_safe_plugin_files(plugin))
        with pytest.raises(PluginSecurityError):
            _plugin_tree_fingerprint(plugin.resolve())
        with pytest.raises(PluginSecurityError):
            plugin_content_signature(plugin)
    finally:
        _remove_windows_junction(junc)


@pytest.mark.skipif(os.name != "nt", reason="NTFS directory junctions are Windows-specific")
def test_windows_internal_junction_is_allowed_and_retarget_moves_fingerprint(tmp_path):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    dir_a = plugin / "dir_a"
    dir_b = plugin / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "one.txt").write_text("111", encoding="utf-8")
    (dir_b / "two.txt").write_text("222", encoding="utf-8")

    junc = plugin / "active"
    _create_windows_junction(junc, dir_a)
    try:
        # Internal junction must be accepted without descending into it twice.
        yielded = {p.relative_to(plugin.resolve()).as_posix() for p in iter_safe_plugin_files(plugin)}
        assert yielded == {"dir_a/one.txt", "dir_b/two.txt"}
        fp1, _ = _plugin_tree_fingerprint(plugin.resolve())
        sig1 = plugin_content_signature(plugin)

        # Retarget to an equal-length sibling directory: fingerprint & signature must change.
        _remove_windows_junction(junc)
        _create_windows_junction(junc, dir_b)
        fp2, _ = _plugin_tree_fingerprint(plugin.resolve())
        sig2 = plugin_content_signature(plugin)
        assert fp1 != fp2, "equal-length link retarget must change tree fingerprint"
        assert sig1 != sig2, "equal-length link retarget must invalidate cached signature"
    finally:
        _remove_windows_junction(junc)


def test_equal_length_symlink_retarget_changes_fingerprint_cross_platform(monkeypatch, tmp_path):
    """Covers symlink target hashing even on hosts without symlink creation privilege."""
    root = (tmp_path / "plugin").resolve()
    root.mkdir()
    target_a = root / "v1" / "main.py"
    target_b = root / "v2" / "main.py"
    target_a.parent.mkdir()
    target_b.parent.mkdir()
    target_a.write_text("print(1)\n", encoding="utf-8")
    target_b.write_text("print(2)\n", encoding="utf-8")

    link_path = root / "entry.py"
    current_target = {"rel": "v1/main.py", "resolved": target_a}
    real_scandir = os.scandir
    real_readlink = os.readlink
    real_resolve = Path.resolve

    class _FakeLinkEntry:
        name = "entry.py"
        path = str(link_path)

        def is_symlink(self):
            return True

        def is_dir(self, follow_symlinks=True):
            return False

        def stat(self, follow_symlinks=True):
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_reparse_tag=0)

    class _ScandirWrapper:
        def __init__(self, inner, add_fake: bool):
            self._inner = inner
            self._add_fake = add_fake

        def __enter__(self):
            entries = list(self._inner.__enter__())
            if self._add_fake:
                entries.append(_FakeLinkEntry())
            return iter(entries)

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    monkeypatch.setattr(
        os,
        "scandir",
        lambda path: _ScandirWrapper(real_scandir(path), Path(path).resolve() == root),
    )
    monkeypatch.setattr(
        os,
        "readlink",
        lambda path: current_target["rel"] if Path(path) == link_path else real_readlink(path),
    )
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: current_target["resolved"]
        if self == link_path
        else real_resolve(self, strict=strict),
    )

    fp1, _ = _plugin_tree_fingerprint(root)
    current_target["rel"] = "v2/main.py"
    current_target["resolved"] = target_b
    fp2, _ = _plugin_tree_fingerprint(root)
    assert fp1 != fp2


def test_negative_mtime_does_not_crash_fingerprint_or_signature(tmp_path):
    plugin = tmp_path / "old-plugin"
    plugin.mkdir()
    old_file = plugin / "legacy.txt"
    old_file.write_text("hello", encoding="utf-8")
    os.utime(old_file, (-86400, -86400))
    assert old_file.stat().st_mtime_ns < 0

    sig1 = plugin_content_signature(plugin)
    old_file.write_text("hello world", encoding="utf-8")
    os.utime(old_file, (-43200, -43200))
    sig2 = plugin_content_signature(plugin)
    assert sig1 != sig2


def test_iter_safe_plugin_files_respects_plugin_root_boundary(monkeypatch, tmp_path):
    plugin = (tmp_path / "demo").resolve()
    skills = plugin / "skills"
    shared = plugin / "shared"
    outside = (tmp_path / "outside").resolve()
    skills.mkdir(parents=True)
    shared.mkdir(parents=True)
    outside.mkdir(parents=True)

    shared_skill = shared / "SKILL.md"
    shared_skill.write_text("---\nname: shared\n---\n", encoding="utf-8")
    outside_skill = outside / "SKILL.md"
    outside_skill.write_text("---\nname: evil\n---\n", encoding="utf-8")

    # Simulate a file symlink inside skills/ pointing to sibling shared/SKILL.md.
    link_file = skills / "SKILL.md"
    real_scandir = os.scandir
    real_resolve = Path.resolve
    target_holder = {"path": shared_skill}

    class _FakeSkillLink:
        name = "SKILL.md"
        path = str(link_file)

        def is_symlink(self):
            return True

        def is_dir(self, follow_symlinks=True):
            return False

        def stat(self, follow_symlinks=True):
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_reparse_tag=0)

    class _ScandirWrapper:
        def __init__(self, inner, add_fake: bool):
            self._inner = inner
            self._add_fake = add_fake

        def __enter__(self):
            entries = list(self._inner.__enter__())
            if self._add_fake:
                entries.append(_FakeSkillLink())
            return iter(entries)

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    monkeypatch.setattr(
        os,
        "scandir",
        lambda path: _ScandirWrapper(real_scandir(path), Path(path).resolve() == skills),
    )
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: target_holder["path"]
        if self == link_file
        else real_resolve(self, strict=strict),
    )

    # With boundary_root=plugin (used by _safe_resource_files), sibling link inside plugin is allowed.
    found = _safe_resource_files(plugin, skills, {"SKILL.md"})
    assert found == [link_file]

    # Without boundary_root, targeting outside skills/ is rejected.
    with pytest.raises(PluginSecurityError):
        list(iter_safe_plugin_files(skills))

    # Even with boundary_root=plugin, escaping outside plugin root is rejected.
    target_holder["path"] = outside_skill
    with pytest.raises(PluginSecurityError):
        _safe_resource_files(plugin, skills, {"SKILL.md"})


def test_signature_cache_eviction_prefers_vanished_dirs_and_cleans_temp_files(tmp_path, monkeypatch):
    cache_file = plugin_security._signature_cache_path()
    assert cache_file is not None
    assert str(tmp_path).lower() in str(cache_file).lower()

    monkeypatch.setattr(plugin_security, "_SIGNATURE_CACHE_LIMIT", 2)
    live_a = tmp_path / "live_a"
    live_b = tmp_path / "live_b"
    gone = tmp_path / "vanished"
    for d in (live_a, live_b, gone):
        d.mkdir()
        (d / "f.txt").write_text(d.name, encoding="utf-8")

    plugin_content_signature(live_a)
    plugin_content_signature(gone)
    # Remove vanished directory before inserting live_b so eviction drops gone first.
    (gone / "f.txt").unlink()
    gone.rmdir()
    plugin_content_signature(live_b)

    keys = set(plugin_security._SIGNATURE_CACHE.keys())
    assert os.path.normcase(str(live_a.resolve())) in keys
    assert os.path.normcase(str(live_b.resolve())) in keys
    assert os.path.normcase(str(gone.resolve())) not in keys

    # Ensure atomic write left no stale .tmp files behind.
    tmp_leftovers = list(cache_file.parent.glob("*.tmp"))
    assert tmp_leftovers == []
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert len(saved["plugins"]) == 2
