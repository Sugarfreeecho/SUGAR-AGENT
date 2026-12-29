"""Regression tests for glob junction cycles and scan budgets."""
from __future__ import annotations

import os
import subprocess
import time
import asyncio
import threading

import pytest

import agent_tools
import tool_cancel


def _mklink_junction(link, target) -> bool:
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        encoding="mbcs",
        errors="replace",
    )
    return result.returncode == 0 and os.path.isdir(str(link))


@pytest.fixture(autouse=True)
def _no_windows_index(monkeypatch):
    monkeypatch.setenv("GLOB_USE_WINDOWS_INDEX", "0")
    monkeypatch.delenv("GLOB_INCLUDE_IGNORED", raising=False)


def test_glob_prunes_dependency_trees_by_default(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "real-image.ts").write_text("", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "dep-image.ts").write_text("", encoding="utf-8")

    result = agent_tools.glob("**/*[Ii]mage*.ts", path=str(tmp_path))

    assert "real-image.ts" in result
    assert "dep-image.ts" not in result

    monkeypatch.setenv("GLOB_INCLUDE_IGNORED", "1")
    with_ignored = agent_tools.glob("**/*[Ii]mage*.ts", path=str(tmp_path))
    assert "dep-image.ts" in with_ignored


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_glob_does_not_follow_junction_cycles(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    link_ab = a / "loop"
    link_ba = b / "loop"
    if not (_mklink_junction(link_ab, b) and _mklink_junction(link_ba, a)):
        pytest.skip("cannot create directory junctions in this environment")

    try:
        (a / "wanted-image.ts").write_text("", encoding="utf-8")
        started = time.monotonic()
        result = agent_tools.glob("**/*[Ii]mage*.ts", path=str(tmp_path))
        elapsed = time.monotonic() - started

        assert "wanted-image.ts" in result
        assert elapsed < 10, f"glob followed the junction cycle for {elapsed:.1f}s"
    finally:
        for link in (link_ab, link_ba):
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)


def test_glob_stops_at_match_cap(tmp_path, monkeypatch):
    for name in ("a", "b", "c"):
        (tmp_path / f"{name}-image.ts").write_text("", encoding="utf-8")
    monkeypatch.setenv("GLOB_MAX_MATCHES", "2")

    result = agent_tools.glob("**/*[Ii]mage*.ts", path=str(tmp_path))

    assert "more paths omitted" in result
    assert "GLOB_MAX_MATCHES=2" in result


def test_glob_reports_scan_budget(tmp_path, monkeypatch):
    (tmp_path / "a-image.ts").write_text("", encoding="utf-8")
    (tmp_path / "b-image.ts").write_text("", encoding="utf-8")
    monkeypatch.setenv("GLOB_MAX_SCAN_ENTRIES", "1")

    result = agent_tools.glob("**/*[Ii]mage*.ts", path=str(tmp_path))

    assert "scan stopped early: entries" in result


def test_cancel_event_reaches_worker_threads():
    event = threading.Event()

    async def scenario():
        token = tool_cancel.set_cancel_event(event)
        try:
            return await asyncio.to_thread(tool_cancel.current_cancel_event)
        finally:
            tool_cancel.reset_cancel_event(token)

    assert asyncio.run(scenario()) is event


def test_glob_stops_when_cancel_event_is_set(tmp_path):
    (tmp_path / "a-image.ts").write_text("", encoding="utf-8")
    event = threading.Event()
    event.set()
    token = tool_cancel.set_cancel_event(event)
    try:
        result = agent_tools.glob("**/*[Ii]mage*.ts", path=str(tmp_path))
    finally:
        tool_cancel.reset_cancel_event(token)

    assert "scan stopped early: cancelled" in result


def test_read_tool_timeout_returns_failure_result(monkeypatch):
    import agent_loop

    async def slow_tool():
        await asyncio.sleep(5)

    monkeypatch.setattr(agent_loop, "READ_TOOL_TIMEOUT_SEC", 0.05)
    result = asyncio.run(
        agent_loop._await_read_tool({"name": "glob", "id": "call_1"}, slow_tool())
    )

    assert result["tool_failed"] is True
    assert "timed out after 0.05s" in result["result"]
    assert tool_cancel.current_cancel_event() is None


def test_is_link_like_allows_cloud_reparse_points_and_blocks_junctions():
    from types import SimpleNamespace
    import tool_glob

    def fake_entry(*, symlink: bool = False, attrs: int = 0, tag: int = 0):
        st = SimpleNamespace(st_file_attributes=attrs, st_reparse_tag=tag)
        return SimpleNamespace(
            is_symlink=lambda: symlink,
            stat=lambda follow_symlinks=False: st,
        )

    reparse = tool_glob._REPARSE_POINT
    # OneDrive Cloud Files / ProjFS / WOF directories carry FILE_ATTRIBUTE_REPARSE_POINT
    # with non-link reparse tags and must still be traversed.
    assert tool_glob._is_link_like(fake_entry(attrs=reparse | 0x10, tag=0x9000101A)) is False
    assert tool_glob._is_link_like(fake_entry(attrs=reparse | 0x10, tag=0x9000001C)) is False
    assert tool_glob._is_link_like(fake_entry(attrs=reparse | 0x10, tag=0x80000017)) is False
    # NTFS junctions, symlinks and unknown zero-tag reparse points must be skipped.
    assert tool_glob._is_link_like(fake_entry(attrs=reparse | 0x10, tag=0xA0000003)) is True
    assert tool_glob._is_link_like(fake_entry(attrs=reparse | 0x10, tag=0xA000000C)) is True
    assert tool_glob._is_link_like(fake_entry(symlink=True)) is True
    assert tool_glob._is_link_like(fake_entry(attrs=reparse | 0x10, tag=0)) is True


def test_glob_prefixed_and_multi_star_patterns_prune_and_honor_budget(tmp_path, monkeypatch):
    (tmp_path / "packages" / "web" / "src").mkdir(parents=True)
    (tmp_path / "packages" / "web" / "src" / "real-image.ts").write_text("", encoding="utf-8")
    (tmp_path / "packages" / "web" / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "packages" / "web" / "node_modules" / "pkg" / "dep-image.ts").write_text("", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")

    # Literal prefix before ** must prune node_modules.
    prefixed = agent_tools.glob("packages/**/*.ts", path=str(tmp_path))
    assert "real-image.ts" in prefixed
    assert "dep-image.ts" not in prefixed

    # Wildcard prefix and multi-** must also prune node_modules and not duplicate matches.
    wild = agent_tools.glob("packages/*/**/*.ts", path=str(tmp_path))
    assert "real-image.ts" in wild
    assert "dep-image.ts" not in wild

    multi = agent_tools.glob("**/web/**/*.ts", path=str(tmp_path))
    assert multi.count("real-image.ts") == 1
    assert "dep-image.ts" not in multi

    # Explicitly naming a pruned dir in the pattern still allows searching it.
    git_cfg = agent_tools.glob("**/.git/config", path=str(tmp_path))
    assert "config" in git_cfg

    # Prefixed recursive patterns must honor cancel_event and scan budget.
    ev = threading.Event()
    ev.set()
    token = tool_cancel.set_cancel_event(ev)
    try:
        cancelled = agent_tools.glob("packages/**/*.ts", path=str(tmp_path))
    finally:
        tool_cancel.reset_cancel_event(token)
    assert "scan stopped early: cancelled" in cancelled

    monkeypatch.setenv("GLOB_MAX_SCAN_ENTRIES", "1")
    stopped = agent_tools.glob("packages/**/*.ts", path=str(tmp_path))
    assert "scan stopped early: entries" in stopped


@pytest.mark.skipif(os.name != "nt", reason="junctions are Windows-only")
def test_glob_prefixed_pattern_does_not_follow_junction_cycles(tmp_path):
    sub = tmp_path / "sub"
    a = sub / "a"
    b = sub / "b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    link_ab = a / "loop"
    link_ba = b / "loop"
    if not (_mklink_junction(link_ab, b) and _mklink_junction(link_ba, a)):
        pytest.skip("cannot create directory junctions in this environment")

    try:
        (a / "wanted-image.ts").write_text("", encoding="utf-8")
        started = time.monotonic()
        result = agent_tools.glob("sub/**/*[Ii]mage*.ts", path=str(tmp_path))
        elapsed = time.monotonic() - started

        assert "wanted-image.ts" in result
        assert elapsed < 10, f"prefixed glob followed the junction cycle for {elapsed:.1f}s"
    finally:
        for link in (link_ab, link_ba):
            subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True)


def test_glob_filters_tempoutput_before_match_cap(tmp_path, monkeypatch):
    # Non-recursive fallback pattern (*/*.ts) exercises the Path.glob loop directly.
    (tmp_path / "TempOutput").mkdir()
    (tmp_path / "zzz_src").mkdir()
    for i in range(5):
        (tmp_path / "TempOutput" / f"tmp_{i}.ts").write_text("", encoding="utf-8")
    (tmp_path / "zzz_src" / "real.ts").write_text("", encoding="utf-8")
    monkeypatch.setenv("GLOB_MAX_MATCHES", "2")

    result = agent_tools.glob("*/*.ts", path=str(tmp_path))

    assert "real.ts" in result
    assert "TempOutput" not in result
    assert "more paths omitted" not in result


def test_windows_index_glob_prunes_node_modules_and_falls_back_when_polluted(
    tmp_path, monkeypatch, windows_search_index,
):
    from unittest.mock import Mock
    import tool_glob

    (tmp_path / "src").mkdir()
    real = tmp_path / "src" / "real.py"
    real.write_text("", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    dep1 = tmp_path / "node_modules" / "pkg" / "dep1.py"
    dep2 = tmp_path / "node_modules" / "pkg" / "dep2.py"
    dep1.write_text("", encoding="utf-8")
    dep2.write_text("", encoding="utf-8")

    monkeypatch.setenv("GLOB_USE_WINDOWS_INDEX", "1")
    monkeypatch.setenv("GLOB_MAX_MATCHES", "10")
    windows_search_index.return_value = [dep1, real]
    scan = Mock(wraps=tool_glob.recursive_glob)
    monkeypatch.setattr(tool_glob, "recursive_glob", scan)

    res = agent_tools.glob("**/*.py", path=str(tmp_path))
    windows_search_index.assert_called_once()
    scan.assert_not_called()
    assert res == str(real.resolve())

    # If Windows Search TOP(max+1) was polluted by node_modules, fall back to filesystem.
    monkeypatch.setenv("GLOB_MAX_MATCHES", "1")
    windows_search_index.return_value = [dep1, dep2]
    res_polluted = agent_tools.glob("**/*.py", path=str(tmp_path))
    assert windows_search_index.call_count == 2
    scan.assert_called_once()
    assert res_polluted == str(real.resolve())


def test_read_tool_timeout_hot_reloads_and_handles_invalid_env(monkeypatch):
    import agent_loop

    monkeypatch.setenv("READ_TOOL_TIMEOUT_SEC", "42")
    assert agent_loop._read_tool_timeout_sec() == 42.0
    assert agent_loop.refresh_read_tool_timeout_from_env() == 42.0
    assert agent_loop.READ_TOOL_TIMEOUT_SEC == 42.0

    for bad in ("", "   ", "300s", "nan", "inf", "-5", "0"):
        monkeypatch.setenv("READ_TOOL_TIMEOUT_SEC", bad)
        assert agent_loop._read_tool_timeout_sec() == 300.0

    monkeypatch.delenv("READ_TOOL_TIMEOUT_SEC", raising=False)
    agent_loop.refresh_read_tool_timeout_from_env()
    assert agent_loop.READ_TOOL_TIMEOUT_SEC == 300.0


def test_read_tool_timeout_cancels_nested_early_steerable_and_sets_shared_cancel_event(monkeypatch):
    import agent_loop

    shared_cancel = threading.Event()
    inner_cancelled = False
    inner_finished = False
    worker_saw_cancel = []

    async def inner_tool():
        nonlocal inner_cancelled, inner_finished
        worker_saw_cancel.append(tool_cancel.current_cancel_event())
        try:
            await asyncio.sleep(5)
            inner_finished = True
            return "LATE"
        except asyncio.CancelledError:
            inner_cancelled = True
            raise

    async def early_runner():
        token = tool_cancel.set_cancel_event(shared_cancel)
        try:
            return await agent_loop._await_steerable(
                {"session_id": ""}, inner_tool(), None, "tool", cancel_on_parent=True
            )
        finally:
            tool_cancel.reset_cancel_event(token)

    async def scenario():
        early_task = asyncio.create_task(early_runner())
        await asyncio.sleep(0.01)
        return await agent_loop._await_read_tool(
            {"name": "glob", "id": "call_early", "index": 0},
            agent_loop._await_steerable(
                {"session_id": ""}, early_task, None, "tool", cancel_on_parent=True
            ),
            cancel_event=shared_cancel,
            timeout_sec=0.05,
            stream_seq=7,
            react_iter=3,
        )

    res = asyncio.run(scenario())

    assert res["tool_failed"] is True
    assert res["_read_tool_timed_out"] is True
    assert res["execution_stream_seq"] == 7
    assert res["execution_react_iter"] == 3
    assert res["tool_status"]["duration_ms"] >= 0
    assert shared_cancel.is_set() is True
    assert worker_saw_cancel == [shared_cancel]
    assert inner_cancelled is True
    assert inner_finished is False


def test_read_tool_stop_cancellation_sets_cancel_event():
    import agent_loop

    captured = []
    started = asyncio.Event()
    inner_cancelled = False

    async def hanging():
        nonlocal inner_cancelled
        captured.append(tool_cancel.current_cancel_event())
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            inner_cancelled = True
            raise

    async def scenario():
        task = asyncio.create_task(
            agent_loop._await_read_tool({"name": "glob", "id": "call_stop"}, hanging())
        )
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    assert captured and captured[0] is not None
    assert captured[0].is_set() is True
    assert inner_cancelled is True


def test_glob_timeout_sanitizes_non_finite_env(monkeypatch):
    import tool_glob

    for bad in ("inf", "-inf", "nan", "0", "-1", "bad"):
        monkeypatch.setenv("GLOB_TIMEOUT_SEC", bad)
        assert tool_glob._scan_timeout() == 60.0
