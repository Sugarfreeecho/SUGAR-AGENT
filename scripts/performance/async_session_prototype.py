"""Offline capacity prototype. Never import this from a live request path."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import httpx


class SessionTasks:
    """One owning loop, one active task per session, run-scoped cancellation."""

    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.active = {}
        self._stopping = set()

    def start(self, session: str, run: str, work: Callable[[], Awaitable]):
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("wrong session loop")
        if session in self.active:
            raise RuntimeError("session already running")
        # create_task captures the submitter context. Keep a strong reference
        # until the work (including its cleanup) finishes, even on cancellation.
        task = self.loop.create_task(work())
        self.active[session] = (run, task)

        def release(done):
            self._stopping.discard(done)
            if self.active.get(session) == (run, done):
                self.active.pop(session)

        task.add_done_callback(release)
        return task

    def cancel(self, session: str, run: str) -> bool:
        if asyncio.get_running_loop() is not self.loop:
            raise RuntimeError("wrong session loop")
        active = self.active.get(session)
        if not active or active[0] != run:
            return False
        task = active[1]
        # A second cancellation can interrupt the first one's async cleanup
        # even if the selected fact itself was shielded through its receipt.
        if task in self._stopping or not task.cancel():
            return False
        self._stopping.add(task)
        return True


class OfflineStreams:
    """Share one async HTTP client. Only injected, in-memory transports work."""

    def __init__(self, transport: httpx.MockTransport):
        if not isinstance(transport, httpx.MockTransport):
            raise TypeError("benchmark requires HTTPX MockTransport")
        self.http = httpx.AsyncClient(transport=transport, trust_env=False,
                                      base_url="https://offline.invalid/v1/")
        self.sdk = None

    async def __aenter__(self):
        await self.http.__aenter__()
        return self

    async def __aexit__(self, *args):
        await self.http.__aexit__(*args)

    @staticmethod
    def _body(session):
        return {"model": "fixture", "stream": True,
                "messages": [{"role": "user", "content": session}]}

    async def sdk_text(self, session: str, emit: Callable[[str], Awaitable[None]]):
        if self.sdk is None:
            from openai import AsyncOpenAI
            self.sdk = AsyncOpenAI(http_client=self.http, api_key="offline",
                                   base_url=str(self.http.base_url), max_retries=0)
        stream = await self.sdk.chat.completions.create(**self._body(session))
        stopped = False
        try:
            async for chunk in stream:
                for choice in chunk.choices:
                    if choice.delta.tool_calls:
                        raise ValueError("text fixtures only")
                    if choice.delta.content:
                        await emit(choice.delta.content)
                    stopped |= choice.finish_reason == "stop"
        finally:
            await stream.close()
        if not stopped:
            raise EOFError("missing finish")

    async def sse_text(self, session: str, emit: Callable[[str], Awaitable[None]]):
        from httpx_sse import aconnect_sse

        stopped = done = False
        async with aconnect_sse(self.http, "POST", "chat/completions", json=self._body(session)) as source:
            source.response.raise_for_status()
            async for event in source.aiter_sse():
                if event.data == "[DONE]":
                    done = True
                    continue  # Drain to EOF for connection reuse.
                payload = event.json()
                if done or "error" in payload:
                    raise ValueError("unexpected SSE event")
                for choice in payload["choices"]:
                    delta = choice["delta"]
                    if delta.get("tool_calls"):
                        raise ValueError("text fixtures only")
                    if delta.get("content"):
                        # Await the consumer so a slow session exerts backpressure.
                        await emit(delta["content"])
                    stopped |= choice.get("finish_reason") == "stop"
        if not done or not stopped:
            raise EOFError("incomplete SSE response")
