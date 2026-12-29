import os

import pytest

import agent_tools as tools


def test_sorted_prefix_counts_every_entry_then_filters_names(tmp_path):
    for name in ("z", "a", "config.bin", "b", "f", "é", "g", "A1"):
        (tmp_path / name).write_text("text")
    result = tools.ls(str(tmp_path), max_entries=4)
    assert [line.split()[0] for line in result.splitlines()[:-1]] == ["A1", "a", "b"]
    assert result.endswith("(4 more entries omitted)")
    (tmp_path / "0").mkdir()
    assert tools.ls(str(tmp_path), max_entries=4).startswith("0/")
    assert "config.bin" not in tools.ls(str(tmp_path))


def test_listing_count_rejects_same_size_replacement_and_rechecks_links(tmp_path):
    file = tmp_path / "data.txt"
    file.write_bytes(b"a\nb\n")
    alias = tmp_path / "alias.txt"
    try:
        alias.symlink_to(file)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert "of 2]" in tools.read_file(str(file))
    assert tools.ls(str(tmp_path), include_line_counts=True).count("lines:        2") == 2
    old = file.stat()
    swap = tmp_path / "new"
    swap.write_bytes(b"abc\n")
    os.utime(swap, ns=(old.st_atime_ns, old.st_mtime_ns))
    swap.replace(file)
    assert tools.ls(str(tmp_path), include_line_counts=True).count("lines:        1") == 2
    alias.unlink()
    protected = tmp_path / "config.bin"
    protected.write_bytes(b"secret")
    alias.symlink_to(protected)
    assert "alias.txt" not in tools.ls(str(tmp_path), include_line_counts=True)
