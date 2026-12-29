"""Loopback HTTP/1.1 capacity test. No credentials, external routes or real tools."""
from __future__ import annotations

import asyncio
import json
import re

if __package__:
    from .benchmark_session_capacity import Activity, PROTOCOLS, fixture_frames
else:
    from benchmark_session_capacity import Activity, PROTOCOLS, fixture_frames


class Endpoint:
    """Count requests after the full POST, streams after the first SSE frame."""
    def __init__(self, protocol, delay):
        self.protocol, self.delay = protocol, delay
        self.errors = []
        self.active = Activity()
        self.connections = set()
        self.hold = None

    async def handle(self, reader, writer):
        self.connections.add(writer)
        try:
            while (method := await reader.read(1)):
                header = method + await reader.readuntil(b"\r\n\r\n")
                if header.split()[1].decode() != PROTOCOLS[self.protocol][1]:
                    raise ValueError("unexpected route")
                size = int(re.search(rb"(?i)content-length: *(\d+)", header)[1])
                body = await reader.readexactly(size)
                if json.loads(body)["stream"] is not True:
                    raise ValueError("expected a streamed response")
                sid = re.search(rb"req-[0-9]+", body)[0].decode()
                parts = fixture_frames(self.protocol, sid)
                first, last = parts[0], b"".join(parts[1:])
                active, streaming = self.active, False
                active.enter()
                try:
                    await asyncio.sleep(self.delay / 2)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
                                 + str(len(first) + len(last)).encode() + b"\r\n\r\n" + first)
                    await writer.drain()
                    active.first()
                    streaming = True
                    if self.hold is not None:
                        await self.hold.wait()
                        await asyncio.sleep(int(sid[4:]) * .1)
                    await asyncio.sleep(self.delay / 2)
                    writer.write(last)
                    await writer.drain()
                finally:
                    active.leave(streaming)
        except Exception as exc:
            self.errors.append(repr(exc))
        finally:
            self.connections.discard(writer)
            writer.close()


def candidate_for(protocol, port):
    import agent_harness as harness
    return harness._profile_candidate({
        "id": f"offline-{port}-{protocol}", "llm_type": PROTOCOLS[protocol][0],
        "model": "fixture", "base_url": f"http://127.0.0.1:{port}/v1", "api_key": "offline",
        "max_output_tokens": 32, "thinking_mode": "disabled",
    })


async def request(candidate, sid, buffered, history_turns=0):
    import agent_harness as h
    from agent_loop import _ThreadToAsyncQueue
    from agent_openai import chat_completion, run_chat_completion_stream_worker
    import agent_request_executor as executor

    client = h.ExecutorLLMClient([candidate])
    messages = []
    for i in range(history_turns):
        messages.extend((h.UserMessage(f"Original request {i}"), h.AssistantMessage(f"result {i}")))
    messages.append(h.UserMessage(content=sid))
    args = (client, "fixture", messages)

    def submit(function, *params, **kwargs):
        if hasattr(executor, "run_model_request"):
            return executor.run_model_request(client, function, *params, **kwargs)
        return executor.run_request_worker(function, *params, **kwargs)  # pre-change tree

    if buffered:
        result = await submit(chat_completion, *args, temperature=0, max_tokens=32)
        return result.choices[0].message.content
    target = asyncio.Queue()
    bridge = _ThreadToAsyncQueue(asyncio.get_running_loop(), target)
    await submit(run_chat_completion_stream_worker, bridge, *args, temperature=0, max_tokens=32,
                 transport_observer=h.executor_http_client)
    text, turn = [], None
    while (row := await target.get()) is not None:
        if row[0] == "err":
            raise row[1]
        if row[0] == "content":
            text.append(row[1])
        if row[0] == "turn":
            turn = row[1].content
    if "".join(text) != turn:
        raise AssertionError("stream and final turn disagree")
    return turn
