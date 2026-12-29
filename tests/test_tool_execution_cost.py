"""Tool costs should scale with output and new events, preserving live checks."""
import io
import os

import pytest


def reference(data, width):
    with io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="replace") as source:
        for line in source:
            body = line.removesuffix("\n")
            for i in range(0, max(1, len(body)), width):
                yield body[i:i + width] + ("\n" if i + width < len(body) or line.endswith("\n") else "")


@pytest.mark.parametrize("width", [1, 7, 1000])
@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n"])
def test_block_ranges_match_line_reader_on_boundaries(tmp_path, monkeypatch, width, ending):
    import tool_text_range as ranges
    monkeypatch.setattr(ranges, "_BLOCK_CHARS", 64)
    raw = ("x" * 63 + "\r\n\r\n\n前🙂后\u2028literal\r" + "z" * 64 + "\n" +
           "界" * 1000 + "\n").encode() + b"\xf0\x9f\x99\xff\n" + b"w" * 3072 + ending
    path = tmp_path / "fixture.txt"
    path.write_bytes(raw)
    expected = list(reference(raw, width))
    size = len(expected)
    for start, end in ((2, 5), (1, size + 6), (size, size), (size + 1, size + 4),
                       (12, 75), (size // 2, size // 2 + 4)):
        assert ranges.read_range(path, start, end, width=width) == (size, expected[start-1:end], True)


def test_read_file_sniff_and_result_use_one_open_source(tmp_path, monkeypatch):
    import agent_tools
    import tool_text_range
    path = tmp_path / "changing.txt"
    path.write_bytes(b"first\r\n" * 8000)
    original = agent_tools._read_file_sniff_unreadable_text
    replacement = tmp_path / "next.txt"
    replacement.write_bytes(b"\0binary")
    def replace_after_sniff(head):
        assert len(head) == 8192
        os.replace(replacement, path)
        return original(head)
    if os.name == "nt":
        pytest.skip("POSIX rename over a live file descriptor")
    with monkeypatch.context() as context:
        context.setattr(agent_tools, "_read_file_sniff_unreadable_text", replace_after_sniff)
        assert agent_tools.read_file(str(path), line_count=1) == "[lines 1-1 of 8000]\nfirst\n"
    assert (str(path), 1000) not in tool_text_range._cache
    assert "binary" in agent_tools.read_file(str(path))


@pytest.mark.parametrize("head,marker", [(b"%PDF", "PDF"), (b"a\x00", "binary"),
                                         (b"GIF89a", "GIF"), (b"\xff\xd8\xff", "JPEG")])
def test_sniff_precedes_invalid_range(tmp_path, head, marker):
    import agent_tools
    path = tmp_path / "sample.txt"
    path.write_bytes(head)
    assert marker in agent_tools.read_file(str(path), start_line=5, end_line=1)
