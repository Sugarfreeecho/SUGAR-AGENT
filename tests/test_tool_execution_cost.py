"""Tool costs should scale with output and new events, preserving live checks."""
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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


def test_redaction_prefilter_preserves_images_order_and_unicode():
    import agent_tools as tools
    from attachments.content import redact_image_payloads
    for text in ("normal without dots", "line.\n" * 512, "data:image/png;base64,AAAA",
                 "CONFİG.BıN config.bin CoNfIg.BIN", "x/ſecret_loader.Py",
                 "__pycache__//Secret_loader.cpython-310.PYC", r"__pycache__\secret_loader.cpython-310.pyc",
                 "secret_loader.cpython-310.pyc data:image/jpeg;base64,AA== secret_loader.py"):
        expected = redact_image_payloads(text)
        for pattern in tools.SENSITIVE_TOOL_RESOURCE_PATTERNS:
            expected = pattern.sub("***", expected)
        assert tools.redact_sensitive_tool_text(text) == expected


def test_glob_uses_checked_target_and_rechecks_changed_links(tmp_path, monkeypatch):
    import agent_tools as tools
    root = tmp_path.resolve()
    safe = root / "safe.txt"
    protected = root / "config.bin"
    link = root / "public.alias"
    safe.touch()
    protected.touch()
    try:
        link.symlink_to(safe)
    except OSError:
        pytest.skip("symlinks unavailable")
    real = Path.resolve
    seen = []
    def track(path, *a, **kw):
        value = real(path, *a, **kw)
        if path == link:
            seen.append(value)
        return value
    monkeypatch.setattr(Path, "resolve", track)
    monkeypatch.setenv("GLOB_USE_WINDOWS_INDEX", "0")
    assert tools.glob("*.alias", path=str(root)) == str(safe)
    link.unlink()
    link.symlink_to(protected)
    assert tools.glob("*.alias", path=str(root)) == "No matching files found"
    assert seen == [safe, protected]


def test_single_file_grep_checks_each_hit_once_without_rg_discovery(tmp_path, monkeypatch):
    import agent_tools as tools
    path = tmp_path / "matches.txt"
    path.write_text("hit1\nhit2\nhit3\n", encoding="utf-8")
    monkeypatch.setattr(tools, "_resolve_ripgrep_path", Mock(side_effect=AssertionError))
    check = Mock(wraps=tools._visible_search_match)
    monkeypatch.setattr(tools, "_visible_search_match", check)
    result = tools.grep("hit", path=str(path), mode="fixed")
    assert result == "\n".join(f"{path.resolve()}:{i}: hit{i}" for i in (1, 2, 3))
    assert check.call_count == 3


def test_plugin_signature_reads_one_revision_and_observes_next(tmp_path, monkeypatch):
    import agent_extensions as extensions
    from plugins.manager import PluginManager
    from plugins import tiers
    manager = PluginManager([tmp_path], tmp_path / "state.json")
    catalog = SimpleNamespace(
        plugins=tuple(SimpleNamespace(plugin_id=f"test-{i}", content_signature=str(i)) for i in range(12)),
        globally_enabled=True, errors=())
    monkeypatch.setattr(extensions, "load_plugins", lambda: catalog)
    monkeypatch.setattr(extensions, "plugin_manager", lambda: manager)
    manager.state.set_enabled("test-4", False)
    read = Mock(wraps=manager.state.read)
    monkeypatch.setattr(manager.state, "read", read)
    assert not json.loads(extensions.plugin_registry_signature())["plugins"][4][2]
    assert read.call_count == 1
    manager.state.set_enabled("test-4", True)
    assert json.loads(extensions.plugin_registry_signature())["plugins"][4][2]
    assert read.call_count == 2
    monkeypatch.setenv(tiers.env_var_name("test-4"), "off")
    assert not json.loads(extensions.plugin_registry_signature())["plugins"][4][2]
    manager.state.path.write_text("invalid")
    with pytest.raises(ValueError):
        extensions.plugin_registry_signature()


def test_parent_lookup_uses_immutable_generation_and_detects_atomic_replacement(tmp_path):
    from agent_harness import SessionManager
    manager = SessionManager(tmp_path / "sessions", tmp_path / "index.json")
    a, b, child = (manager.get_or_create_session()[0] for _ in range(3))
    source = {child: a}
    manager._save_subagent_index(source)
    source.clear()
    manager._load_subagent_index().clear()
    view = manager._subagent_index_snapshot()
    with pytest.raises(TypeError):
        view[child] = b
    path = manager._subagent_index_file()
    stamp = path.stat()
    with manager._session_path_resolution_scope():
        assert manager._resolve_session_path(child).parent.parent.name == a
        assert manager._subagent_index_snapshot() is view
        tmp = path.with_suffix(".new")
        tmp.write_text(path.read_text().replace(a, b))
        os.utime(tmp, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        os.replace(tmp, path)
        assert manager._resolve_session_path(child).parent.parent.name == b
        assert view[child] == a


def test_journal_uses_newest_matching_draft_without_copying_history(tmp_path, monkeypatch):
    from runtime_v2.execution_journal import ExecutionJournal
    journal = ExecutionJournal(tmp_path)
    base = dict(tool_call_id="same", run_id="r", attempt_id="2", kind="tool")
    class Values:
        def __reversed__(self):
            return reversed(dict.values(records))

        def __iter__(self):
            raise AssertionError("unnecessary full history traversal")

    class Records(dict):
        def values(self):
            return Values()

    records = Records({key: dict(base, execution_id=key) for key in ("first", "last")})
    records["other"] = dict(base, execution_id="other", run_id="other")
    state = dict(records=records, group="g", turn="t", _reasoning_by_phase={})
    monkeypatch.setattr(journal, "_state", lambda sid: state)
    monkeypatch.setattr(journal, "_append", lambda *args: SimpleNamespace(seq=1))
    assert journal.anchor("s", "same", "r")["execution_id"] == "last"
    event = dict(type="tool_pending", tool="read_file", run_id="r", stream_seq=2, tool_call_id="same")
    assert journal.record("s", event)["execution_id"] == "last"


def test_index_cache_does_not_publish_under_a_competing_writer_revision(tmp_path, monkeypatch):
    from agent_harness import SessionManager
    import uuid

    manager = SessionManager(tmp_path / "sessions", tmp_path / "index.json")
    child, a, b = (str(uuid.uuid4()) for _ in range(3))
    path = manager._subagent_index_file()
    path.parent.mkdir(exist_ok=True)
    replacement = path.with_suffix(".next")
    replacement.write_text(json.dumps({child: b}))
    replace = os.replace

    def swap(src, dest):
        replace(src, dest)
        if dest == path:
            replace(replacement, dest)

    monkeypatch.setattr(os, "replace", swap)
    manager._save_subagent_index({child: a})
    assert manager._load_subagent_index() == {child: b}


def test_session_path_alias_and_escaping_leaf(tmp_path):
    from agent_harness import SessionManager
    import uuid

    real = tmp_path / "actual"
    real.mkdir()
    alias = tmp_path / "alias"
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    manager = SessionManager(alias, alias / "index.json")
    sid = str(uuid.uuid4())
    (real / sid).mkdir()
    assert manager._resolve_session_path(sid) == (real / sid).resolve()
    escape = str(uuid.uuid4())
    (real / escape).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Invalid session_id"):
        manager._resolve_session_path(escape)
