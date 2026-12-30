import csv
import importlib.util
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.fixture
def layer(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "staged_layer", Path(__file__).resolve().parents[1] / "packaging/scripts/stage-python-macos.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    root = tmp_path.resolve() / "python"
    site = root / "lib/python3.10/site-packages"
    for directory in (root / "bin", site / "bin", site / "ripgrep-1.dist-info"):
        directory.mkdir(parents=True)
    binary = root / "bin/rg"
    alias = site / "bin/rg"
    binary.write_bytes(b"rg-test")
    alias.write_bytes(binary.read_bytes())
    record = site / "ripgrep-1.dist-info/RECORD"
    record.write_text(",".join(["../../bin/rg", *mod.record_fields(binary)]) + "\n")
    return mod, root, site, binary, alias, record


@pytest.mark.skipif(sys.platform == "win32", reason="macOS payload symlinks")
@pytest.mark.parametrize("change", ["same", "different", "unowned", "wrong-record"])
def test_alias_requires_matching_binary_and_wheel_record(layer, change):
    mod, root, site, binary, alias, record = layer
    if change == "different":
        alias.write_bytes(b"user-rg")
    if change == "unowned":
        record.write_text("")
    if change == "wrong-record":
        record.write_text("../../bin/rg,sha256=wrong,100\n")
    old = alias.read_bytes()
    result = mod.slim(root, site, "arm64")
    assert alias.read_bytes() == old
    assert binary.read_bytes() == b"rg-test"
    assert alias.is_symlink() == (change == "same")
    if change == "same":
        assert not os.path.isabs(os.readlink(alias))
        assert next(csv.reader(record.read_text().splitlines())) == ["bin/rg", *mod.record_fields(binary)]
        assert result["rgBytesSaved"] == len(old)


def test_unverified_extensions_stop_the_build(layer):
    mod, root, site, _, alias, _ = layer
    alias.write_bytes(b"different")
    (site / "lxml").mkdir()
    extension = site / "lxml/etree.so"
    extension.write_bytes(b"\xca\xfe\xba\xbe" + b"x" * 64)
    with pytest.raises(ValueError, match="unverified"):
        mod.slim(root, site, "arm64")
    assert extension.read_bytes().startswith(b"\xca\xfe\xba\xbe")


def test_complete_layer_digest_covers_unowned_extra_modules(layer):
    mod, root, site, *_ = layer
    before = mod.inventory(site)
    (site / "unowned.py").write_bytes(b"x = 1\n")
    after = mod.inventory(site)
    assert after["records"] == before["records"]
    assert after["sha256"] != before["sha256"]


def test_helper_declines_unstaged_prefix(layer):
    mod, root, site, binary, alias, record = layer
    result = subprocess.run([sys.executable, "-I", "-B", "-S", mod.__file__,
                             root.parent, "arm64", "slim"], capture_output=True)
    assert result.returncode
    assert not alias.is_symlink()
