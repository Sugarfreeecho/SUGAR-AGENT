"""Cooperative HTTP I/O for the existing synchronous model SDKs and parsers.

Only built-in, buffered JSON requests enter this loop. Each SDK call runs on
a greenlet on the owning asyncio thread. It can suspend at HTTP send, each
raw body read, retry delay and the first-token race. No patching of global
sockets, SDKs or thread primitives. AsyncClient and all its streams stay on
that thread, including when a winning stream changes consumers.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
from queue import Empty
import time
import threading
from typing import NamedTuple

import httpx

from agent_async_runtime import SharedLoop, enabled

try:
    from greenlet import getcurrent, greenlet
except ImportError:
    greenlet = None
    logging.getLogger(__name__).warning("greenlet unavailable, using blocking model workers")


def current():
    return getattr(getcurrent(), "_model_request", None) if greenlet else None


def available():
    return greenlet is not None and enabled("MYAGENT_ASYNC_MODEL_IO")


class Route(NamedTuple):
    # When auto WebSocket is available, the first request owns its sync
    # connection. Concurrent callers use HTTP without waiting for that lane.
    websocket_lane: object = None


def route_for(client):
    """Only known SDK clients with no SDK-level blocking retries may opt in."""
    if not available():
        return None
    from agent_harness import ExecutorLLMClient, RequestResponseLogger
    from llm.transport import AnthropicMessagesTransport, OpenAICompatibleTransport, OpenAIResponsesTransport
    from openai import OpenAI

    def supported(http):
        return type(http) is RequestResponseLogger and http._model_http_options is not None

    def sdk_supported(sdk):
        return type(sdk) is OpenAI and sdk.max_retries == 0 and supported(sdk._client)

    if sdk_supported(client):
        return Route()
    if type(client) is not ExecutorLLMClient or not client._myagent_transport_enabled:
        return None
    lane = None
    for item in client.candidates:
        transport = item.get("transport")
        if type(transport) is AnthropicMessagesTransport:
            if not supported(transport.http_client):
                return None
        elif type(transport) in (OpenAICompatibleTransport, OpenAIResponsesTransport):
            if transport.client is not item.get("client") or not sdk_supported(transport.client):
                return None
            if type(transport) is OpenAIResponsesTransport and transport._websocket_enabled():
                if transport.websocket_mode == "enabled":
                    return None
                lane = lane or transport._websocket_dispatch
        else:
            return None
    return Route(lane)


def _wait(awaitable):
    return getcurrent().parent.switch(awaitable)


def sleep(seconds):
    if current() is None:
        return time.sleep(seconds)
    return _wait(asyncio.sleep(seconds))


def blocking(function, *args):
    if current() is None:
        return function(*args)
    context = contextvars.copy_context()
    return _wait(asyncio.to_thread(context.run, function, *args))


async def _drive(group, function):
    fiber = greenlet(function)
    fiber.gr_context = contextvars.copy_context()
    fiber._model_request = group
    pending = fiber.switch()
    while not fiber.dead:
        try:
            value = await pending
        except BaseException as exc:
            # Unwind the SDK's own context managers, including on cancellation.
            pending = fiber.throw(exc)
        else:
            pending = fiber.switch(value)
    return pending


class RaceQueue:
    """First-token tasks share the network loop, never wait on queue.Queue."""
    def __init__(self):
        self.queue = asyncio.Queue()

    def put(self, row):
        self.queue.put_nowait(row)

    def get_nowait(self):
        try:
            return self.queue.get_nowait()
        except asyncio.QueueEmpty:
            raise Empty from None

    def get(self, timeout):
        try:
            return _wait(asyncio.wait_for(self.queue.get(), timeout))
        except asyncio.TimeoutError:
            raise Empty from None


class _Group:
    def __init__(self):
        self.attempts = set()
        self.streams = set()
        self.last_trace = None

    def spawn(self, function):
        self.attempts.add(asyncio.create_task(_drive(self, function)))

    async def settle(self):
        attempts, self.attempts = self.attempts, set()
        for task in attempts:
            if not task.done():
                task.cancel()
        if attempts:
            await asyncio.gather(*attempts, return_exceptions=True)

    def cancel_losers(self):
        _wait(self.settle())


class _Body(httpx.SyncByteStream):
    def __init__(self, group, raw):
        self.group, self.raw = group, raw
        group.streams.add(self)

    def __iter__(self):
        parts = self.raw.__aiter__()
        while (part := _wait(anext(parts, None))) is not None:
            yield part

    async def aclose(self):
        if self in self.group.streams:
            await self.raw.aclose()
            self.group.streams.discard(self)

    def close(self):
        if current() is self.group:
            _wait(self.aclose())


# Each loop generation has its own thread. The SDK never owns this pool.
_pools = threading.local()


async def _close_clients():
    for client, _ in getattr(_pools, "clients", {}).values():
        await client.aclose()


_network = SharedLoop("myagent-model-io", _close_clients)


async def _send(owner, request, **kwargs):
    clients = getattr(_pools, "clients", None)
    if clients is None:
        clients = _pools.clients = {}
    if owner not in clients:
        clients[owner] = (httpx.AsyncClient(**owner._model_http_options), asyncio.Lock())
    client, handoff = clients[owner]
    # In a burst, httpcore can assign the same idle HTTP/1.1 socket to
    # many requests before its request lock and state lock mark it active.
    # Allow both async acquisitions a turn. This is a performance hint only:
    # httpcore still owns all connection limits, assignment and expiration.
    # Never hold this lock during a connect, send, response wait or read.
    async with handoff:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    trace = request.extensions.get("trace")
    if trace:
        async def publish(event, info):
            trace(event, info)
        request.extensions["trace"] = publish
    return await client.send(request, stream=True, **kwargs)


def send(owner, request, *, stream=False, **kwargs):
    if owner.is_closed:
        raise RuntimeError("Cannot send a request, as the client has been closed.")
    if not isinstance(request.stream, httpx.AsyncByteStream):
        raise TypeError("Model I/O requires a buffered request body")
    response = _wait(_send(owner, request, **kwargs))
    # Retain status, history, request, decoder, timing and raw wire headers.
    # HTTPX/SDK do the decoding exactly once, on demand.
    response.stream = _Body(current(), response.stream)
    if not stream:
        response.read()
    return response


async def _run(function):
    group = _Group()
    try:
        return await _drive(group, function)
    finally:
        await group.settle()
        # Also close responses left behind by a parser error or a lost race.
        if group.streams:
            await asyncio.gather(*(s.aclose() for s in tuple(group.streams)), return_exceptions=True)


async def run(function):
    return await asyncio.wrap_future(_network.submit(lambda: _run(function), cancellable=True))


def warm(owner, url, **kwargs):
    """Called only by the existing background warm-up worker."""
    def post():
        return owner.post(url, **kwargs)

    if available() and getattr(owner, "_model_http_options", None) is not None and current() is None:
        return _network.submit(lambda: _run(post)).result()
    return post()


def shutdown(*, wait=False):
    _network.shutdown(wait=wait)
