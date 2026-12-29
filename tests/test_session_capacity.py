"""Offline invariants for the capacity prototypes. No wall-time performance gates."""
import asyncio
import contextvars
import threading
from types import SimpleNamespace

import httpx
import pytest

from scripts.performance.async_session_prototype import OfflineStreams, SessionTasks
from scripts.performance import benchmark_session_capacity as bench


def test_fifty_open_streams_one_slow_consumer_does_not_stall_others():
    async def exercise():
        group = SessionTasks()
        activity = bench.Activity()
        all_open = asyncio.Event()
        first_chunks = []
        async with OfflineStreams(bench.mock_wire(activity, "chat", 0)) as stream:
            async def run(sid):
                result = []

                async def emit(text):
                    result.append(text)
                    if len(result) == 1:
                        first_chunks.append(text)
                        if len(first_chunks) == 50:
                            all_open.set()
                        await all_open.wait()
                        if sid == "req-0":
                            await asyncio.Event().wait()

                await stream.sse_text(sid, emit)
                return "".join(result)

            jobs = [group.start(f"req-{i}", "r1", lambda i=i: run(f"req-{i}")) for i in range(50)]
            results = await asyncio.wait_for(asyncio.gather(*jobs[1:]), timeout=5)
            assert results == [f"req-{i} ok" for i in range(1, 50)]
            assert activity.peak_streaming == activity.peak == 50
            assert activity.open == 1
            assert not group.cancel("req-0", "outdated")
            assert group.cancel("req-0", "r1")
            with pytest.raises(asyncio.CancelledError):
                await jobs[0]
            assert not group.active
            assert activity.report(50)["opened"] == 50
            assert await bench.async_request(stream.sse_text, "req-0") == "req-0 ok"
        assert stream.http.is_closed

    asyncio.run(exercise())


def test_approval_wait_per_session_context_and_cleanup_ownership():
    async def exercise():
        actor = contextvars.ContextVar("actor")
        group = SessionTasks()
        waiting, cleanup, unlock = asyncio.Event(), asyncio.Event(), asyncio.Event()
        recorded = []

        async def suspended():
            try:
                waiting.set()
                await asyncio.Event().wait()
            finally:
                cleanup.set()
                await unlock.wait()
                recorded.append(actor.get())

        async def other():
            return actor.get()

        actor.set("desktop")
        task = group.start("s", "old", suspended)
        await waiting.wait()
        actor.set("im")
        assert await group.start("child", "new", other) == "im"
        assert group.cancel("s", "old")
        await cleanup.wait()
        with pytest.raises(RuntimeError, match="already running"):
            group.start("s", "new", other)
        unlock.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert recorded == ["desktop"]
        next_task = group.start("s", "new", other)
        assert not group.cancel("s", "old")
        assert await next_task == "im"
        assert not group.active

    asyncio.run(exercise())


def test_duplicate_stop_preserves_cleanup_and_durable_receipt(tmp_path):
    from agent_fact_commit import run_fact_commit
    from runtime_v2 import SessionEventLog

    log = SessionEventLog(tmp_path / "sessions")

    async def exercise():
        group = SessionTasks()
        loop = asyncio.get_running_loop()
        ready, writing = asyncio.Event(), asyncio.Event()
        release = threading.Event()
        receipts, finished = [], []

        def write():
            loop.call_soon_threadsafe(writing.set)
            assert release.wait(3)
            return log.append("s", "run_interrupted", {}, run_id="old").seq

        async def run():
            try:
                ready.set()
                await asyncio.Event().wait()
            finally:
                await run_fact_commit(write, on_committed=receipts.append)
                finished.append("old")

        task = group.start("s", "old", run)
        await ready.wait()
        assert group.cancel("s", "old")
        try:
            await asyncio.wait_for(writing.wait(), timeout=2)
            assert not group.cancel("s", "old")
            with pytest.raises(RuntimeError, match="already running"):
                group.start("s", "next", run)
            assert await group.start("other", "free", lambda: asyncio.sleep(0, result="ok")) == "ok"
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert [(row.type, row.run_id) for row in log.read_all("s")] == [("run_interrupted", "old")]
        assert receipts == [1]
        assert finished == ["old"]
        assert not group.active and not group._stopping

    asyncio.run(exercise())


@pytest.mark.parametrize("status,body,error", [
    (200, b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n', EOFError),
    (200, b'data: [DONE]\n\n', EOFError),
    (200, b'data: {"error":{"code":"invalid"}}\n\n', ValueError),
    (429, b"", httpx.HTTPStatusError),
])
def test_incomplete_or_rejected_stream_never_finishes_successfully(status, body, error):
    calls = []

    def reply(request):
        calls.append(request.url.path)
        return httpx.Response(status, content=body, headers={"content-type": "text/event-stream"})

    async def exercise():
        async with OfflineStreams(httpx.MockTransport(reply)) as stream:
            with pytest.raises(error):
                await bench.async_request(stream.sse_text, "req-9")

    asyncio.run(exercise())
    assert calls == ["/v1/chat/completions"]


def test_rejects_non_mock_transport():
    with pytest.raises(TypeError):
        OfflineStreams(None)


@pytest.mark.parametrize("mode", ["sync-stream", "sync-buffer"])
@pytest.mark.parametrize("protocol", ["chat", "responses", "messages"])
def test_worker_uses_streaming_wire_for_all_providers(monkeypatch, mode, protocol):
    import agent_openai

    monkeypatch.setattr(agent_openai, "OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES", 0)
    monkeypatch.setattr(agent_openai, "OPENAI_MAX_RETRIES", 1)
    guard = SimpleNamespace(reset=lambda: None, check=lambda: None, memory=lambda: {})
    result = asyncio.run(bench.run_level(mode, protocol, 2, 0.005, guard))
    assert result["opened"] == 2 and result["peak_streaming"] > 0


@pytest.mark.parametrize("limit", ["host", "rss", "threads", "cpu", "wall"])
def test_stops_on_resource_threshold(monkeypatch, limit):
    memory = SimpleNamespace(percent=91 if limit == "host" else 50, available=4096 * bench.MIB)
    process = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=40 * bench.MIB),
                              num_threads=lambda: 133 if limit == "threads" else 1)
    monkeypatch.setattr(bench.psutil, "virtual_memory", lambda: memory)
    monkeypatch.setattr(bench.psutil, "Process", lambda: process)
    with pytest.raises(bench.CapacityStop):
        guard = bench.Guard()
        if limit == "rss":
            process.memory_info = lambda: SimpleNamespace(rss=201 * bench.MIB)
        if limit == "cpu":
            guard.cpu_since -= 2
        if limit == "wall":
            guard.since -= 7
        guard.check()
