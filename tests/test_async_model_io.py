"""Run production SDKs against loopback HTTP only, never a configured provider."""
import asyncio
import contextvars
import json
from pathlib import Path
import sys
import threading

import httpx
import pytest

APP = str(Path(__file__).resolve().parents[1] / "app")
if APP not in sys.path:
    sys.path.insert(0, APP)

import agent_async_http as network
import agent_harness as harness
import agent_openai as models
import agent_request_executor as executor
from scripts.performance.benchmark_model_concurrency import candidate_for, request
from scripts.performance.benchmark_session_capacity import fixture_frames

pytestmark = pytest.mark.skipif(network.greenlet is None, reason="optional native HTTP adapter missing")


@pytest.fixture(autouse=True)
def isolate_http(monkeypatch):
    monkeypatch.setenv("MYAGENT_ASYNC_MODEL_IO", "1")
    monkeypatch.setenv("LLM_CANDIDATE_RETRY_ATTEMPTS", "0")
    monkeypatch.setattr(models, "OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES", 0)
    monkeypatch.setattr(harness, "_executor_override_cache", {})
    monkeypatch.setattr(harness, "_executor_transport_cache", {})
    monkeypatch.setattr(harness, "_last_llm_connection_use", None)
    with harness.RequestResponseLogger(trust_env=False, timeout=5) as http:
        monkeypatch.setattr(harness, "executor_http_client", http)
        try:
            yield
        finally:
            executor.shutdown_request_executor(wait=True)


async def serve(handler, exercise, protocol="chat"):
    errors, active = [], set()

    async def connection(reader, writer):
        active.add(asyncio.current_task())
        try:
            headers = (await reader.readuntil(b"\r\n\r\n")).lower()
            length = int(headers.split(b"content-length: ")[1].split(b"\r")[0])
            payload = json.loads(await reader.readexactly(length))
            assert payload["stream"]
            await handler(reader, writer, payload)
        except Exception as exc:
            errors.append(exc)
        finally:
            writer.close()
            active.discard(asyncio.current_task())

    async with await asyncio.start_server(connection, "127.0.0.1", 0) as server:
        candidate = candidate_for(protocol, server.sockets[0].getsockname()[1])
        await asyncio.wait_for(exercise(candidate), 10)
        if active:
            await asyncio.wait_for(asyncio.gather(*active), 3)
        assert not errors


def start_stream(writer, protocol, text):
    frames = fixture_frames(protocol, text)
    length = sum(map(len, frames))
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                 + f"Content-Length: {length}\r\n\r\n".encode() + frames[0])
    return b"".join(frames[1:])


@pytest.mark.parametrize("protocol,direct,n", [
    ("chat", True, 50), ("chat", False, 4), ("responses", False, 4), ("messages", False, 4),
])
def test_real_streams_coexist_until_all_posts_arrive(monkeypatch, protocol, direct, n):
    import re
    monkeypatch.setenv("LLM_STREAM_PREFER_DIRECT", str(int(direct)))
    monkeypatch.setattr(executor, "_request_executor", lambda: pytest.fail("used blocking model pool"))
    entered = set()
    gate = asyncio.Event()

    async def handler(reader, writer, payload):
        sid = re.search(r"req-\d+", json.dumps(payload))[0]
        tail = start_stream(writer, protocol, sid)
        await writer.drain()
        assert sid not in entered
        entered.add(sid)
        if len(entered) == n:
            gate.set()
        await gate.wait()
        writer.write(tail)

    async def exercise(candidate):
        ids = [f"req-{i}" for i in range(n)]
        results = await asyncio.gather(*(request(candidate, sid, i % 2) for i, sid in enumerate(ids)))
        assert entered == set(ids)
        assert results == [sid + " ok" for sid in ids]

    asyncio.run(serve(handler, exercise, protocol))


@pytest.mark.parametrize("sent_first", [False, True])
def test_cancel_releases_connection_without_late_reply_or_retry(monkeypatch, sent_first):
    connected, closed = asyncio.Event(), asyncio.Event()
    calls = []

    async def handler(reader, writer, payload):
        calls.append(payload)
        if len(calls) == 1:
            if sent_first:
                start_stream(writer, "chat", "obsolete")
                await writer.drain()
            connected.set()
            assert await reader.read(1) == b""
            closed.set()
        else:
            writer.write(start_stream(writer, "chat", "req-2"))

    async def exercise(candidate):
        task = asyncio.create_task(request(candidate, "req-1", False))
        await connected.wait()
        await asyncio.sleep(.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(closed.wait(), 2)
        assert await request(candidate, "req-2", False) == "req-2 ok"
        assert len(calls) == 2

    monkeypatch.setitem(harness.executor_http_client._model_http_options, "limits", httpx.Limits(max_connections=1))
    asyncio.run(serve(handler, exercise))


def test_hedge_cancels_losing_socket_and_keeps_logical_budget(monkeypatch):
    monkeypatch.setattr(models, "OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC", .04)
    monkeypatch.setattr(models, "OPENAI_FIRST_TOKEN_HEDGE_MAX_RETRIES", 2)
    monkeypatch.setattr(models, "OPENAI_TOTAL_REQUEST_BUDGET", 2)
    calls = []
    closed = asyncio.Event()

    async def handler(reader, writer, payload):
        calls.append(payload)
        if len(calls) == 1:
            assert await reader.read(1) == b""
            closed.set()
        else:
            writer.write(start_stream(writer, "chat", "winner"))

    async def exercise(candidate):
        assert await request(candidate, "req-1", False) == "winner ok"
        await asyncio.wait_for(closed.wait(), 2)
        assert len(calls) == 2 and calls[0] == calls[1]

    asyncio.run(serve(handler, exercise))


def test_auto_websocket_has_one_lane_and_explicit_opt_in_is_preserved(monkeypatch):
    candidate = candidate_for("responses", 1)
    transport = candidate["transport"]
    monkeypatch.setattr(transport, "_official_openai_endpoint", lambda: True)
    monkeypatch.setattr(transport, "websocket_mode", "auto")
    client = harness.ExecutorLLMClient([candidate])
    entered, release = threading.Event(), threading.Event()

    def hold():
        assert network.current() is None
        entered.set()
        assert release.wait(3)

    async def exercise():
        task = asyncio.create_task(executor.run_model_request(client, hold))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert await executor.run_model_request(
                client, lambda: network.current() is not None and not transport._websocket_enabled())
        finally:
            release.set()
            await task
        assert not transport._websocket_dispatch.locked()
        transport.websocket_mode = "enabled"
        assert network.route_for(client) is None

    asyncio.run(exercise())


def test_disabled_custom_and_missing_dependency_keep_compatibility_pool(monkeypatch):
    client = harness.ExecutorLLMClient([candidate_for("chat", 1)])
    assert network.route_for(client)
    monkeypatch.setenv("MYAGENT_ASYNC_MODEL_IO", "0")
    assert network.route_for(client) is None
    monkeypatch.delenv("MYAGENT_ASYNC_MODEL_IO")
    assert network.route_for(object()) is None
    with harness.RequestResponseLogger(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as custom:
        monkeypatch.setattr(harness, "executor_http_client", custom)
        assert network.route_for(harness.ExecutorLLMClient([candidate_for("chat", 2)])) is None
    monkeypatch.setattr(network, "greenlet", None)
    assert network.route_for(client) is None


def test_shared_client_trace_context_deadlines_and_retry_waits():
    actor = contextvars.ContextVar("actor")

    def inspect(index):
        http = harness.executor_http_client
        http.start_transport_trace()
        http._armed_context()["metrics"]["session"] = index
        budget = models._LogicalRequestBudget()
        models._bind_recovery_budget(budget)
        network.sleep(.01)
        assert actor.get() == index
        assert models._RECOVERY_BUDGET.get() is budget
        return http.finish_transport_trace()["metrics"]["session"]

    async def one(i):
        actor.set(i)
        return await network.run(lambda: inspect(i))

    async def exercise():
        assert await asyncio.gather(*(one(i) for i in range(12))) == list(range(12))

    asyncio.run(exercise())


def test_cold_turns_coalesce_connection_probe(monkeypatch):
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def probe():
        calls.append(True)
        started.set()
        release.wait(2)
        harness._note_llm_connection_use()
        done.set()

    monkeypatch.setattr(harness, "warm_llm_connections_if_stale", probe)
    try:
        harness.schedule_llm_rewarm()
        assert started.wait(1)
        for _ in range(50):
            harness.schedule_llm_rewarm()
    finally:
        release.set()
    assert done.wait(1)
    harness.schedule_llm_rewarm()
    assert calls == [True]


def test_fallback_before_first_delta_uses_original_candidate_policy(monkeypatch):
    from types import SimpleNamespace

    calls = []
    monkeypatch.setattr(harness, "check_local_egress", lambda *_: SimpleNamespace(
        offline_error=None, host_dns_failure=False))

    async def handler(reader, writer, payload):
        calls.append(payload["model"])
        if len(calls) == 1:
            writer.write(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        else:
            writer.write(start_stream(writer, "chat", "fallback"))

    async def exercise(candidate):
        second = dict(candidate, profile_id="secondary", model="backup")
        client = harness.ExecutorLLMClient([candidate, second])
        result = await executor.run_model_request(
            client, models.chat_completion, client, "fixture",
            [harness.UserMessage(content="req-1")], temperature=0, max_tokens=32)
        assert result.choices[0].message.content == "fallback ok"
        assert calls == ["fixture", "backup"]

    asyncio.run(serve(handler, exercise))
