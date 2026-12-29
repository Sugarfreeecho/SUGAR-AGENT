import os

import pytest

import agent_tools as tools
import tool_text_range as ranges


def test_prefix_does_not_publish_a_partial_total_or_read_the_tail(tmp_path, monkeypatch):
    path = tmp_path / "many.txt"
    path.write_text("sample\n" * 70000)
    key = (str(path), tools._READ_FILE_VIRTUAL_LINE_CHARS)
    reads = []
    select = ranges._select_block

    def observe(stream, block, *args, **kwargs):
        reads.append(len(block))
        return select(stream, block, *args, **kwargs)

    monkeypatch.setattr(ranges, "_select_block", observe)
    assert tools.read_file(str(path), line_count=2, include_total=False) == "[lines 1-2]\nsample\nsample\n"
    assert sum(reads) <= 16384
    assert key not in ranges._cache and str(path) not in tools._read_file_line_count_cache
    assert tools.read_file(str(path), line_count=1) == "[lines 1-1 of 70000]\nsample\n"
    assert key in ranges._cache
    stamp = path.stat()
    replacement = tmp_path / "new"
    replacement.write_text("new\nxx\n" * 70000)
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    replacement.replace(path)
    assert tools.read_file(str(path), start_line=69999, line_count=2, include_total=False) == (
        "[lines 69999-70000]\nnew\nxx\n")
    assert tools.read_file(str(path), line_count=1).startswith("[lines 1-1 of 140000]")


@pytest.mark.parametrize("data", [b"", b"x\r\ny\rlast", b"a" * 100000 + b"\nend",
                                  "a\u2028\r\n你🙂".encode() * 2000, b"a\xff\nx" * 1500])
def test_prefix_matches_default_body_with_and_without_an_index(tmp_path, data):
    path = tmp_path / "body.txt"
    for start in (1, 3, 55, 9000):
        path.write_bytes(data)
        args = {"path": str(path), "start_line": start, "line_count": 5}
        cold = tools.read_file(**args, include_total=False)
        full = tools.read_file(**args)
        assert cold == tools.read_file(**args, include_total=False)
        assert cold.partition("\n")[2] == full.partition("\n")[2]
        if full.startswith("[lines"):
            assert cold.split("]")[0] == full.split(" of ")[0]
        else:
            assert cold == full


def test_range_schema_keeps_default_total():
    schema = next(r["function"]["parameters"] for r in tools.OPENAI_TOOL_DEFINITIONS
                  if r["function"]["name"] == "read_file")
    assert schema["properties"]["include_total"]["default"] is True
    assert "include_total" not in schema["required"]
