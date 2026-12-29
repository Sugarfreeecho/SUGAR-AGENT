"""Offline ladder for remote waits, concurrent streams and context residency.

Run one --case per fresh Python process. No port, external model or real tool.
The first-round benchmark provides the isolated source tree and synthetic rows.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import json
import math
import os
import re
import statistics
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

import httpx
import psutil

if __package__:
    from .async_session_prototype import OfflineStreams, SessionTasks
    from .benchmark_session_cost import isolate, rows
else:
    from async_session_prototype import OfflineStreams, SessionTasks
    from benchmark_session_cost import isolate, rows

LEVELS = (1, 4, 8, 16, 32, 50)
MODES = ("pool", "desktop", "im", "sync-stream", "sync-buffer", "async-sdk",
         "async-sse", "async-paced", "mixed", "context-short", "context-long", "context-trimmed")
PROTOCOLS = {
    "chat": ("openai-compatible", "/v1/chat/completions"),
    "responses": ("openai-responses", "/v1/responses"),
    "messages": ("anthropic", "/v1/messages"),
}
MIB = 2 ** 20


class CapacityStop(RuntimeError):
    pass


class Guard:
    """Cooperative stops between steps and during each concurrent phase."""

    def __init__(self):
        self.process = psutil.Process()
        self.base = self.process.memory_info().rss
        self.start = time.monotonic()
        self.cpu = time.process_time()
        self.next_host_check = 0
        self.reset()

    def reset(self):
        self.peak = self.threads = 0
        self.since = time.monotonic()
        self.cpu_since = time.process_time()
        self.check()

    def check(self):
        now, cpu = time.monotonic(), time.process_time()
        rss = self.process.memory_info().rss
        self.peak = max(self.peak, rss)
        self.threads = max(self.threads, self.process.num_threads())
        if rss - self.base > 160 * MIB or rss > 384 * MIB:
            raise CapacityStop(f"RSS threshold, growth={(rss - self.base) / MIB:.2f} MiB")
        if self.threads > 132:
            raise CapacityStop("process thread threshold")
        if cpu - self.cpu_since > 1.2 or cpu - self.cpu > 4:
            raise CapacityStop("process CPU threshold")
        if now - self.since > 6 or now - self.start > 30:
            raise CapacityStop("wall time threshold")
        if now >= self.next_host_check:
            memory = psutil.virtual_memory()
            if memory.percent >= 90 or memory.available < 1536 * MIB:
                raise CapacityStop("insufficient host memory headroom")
            self.next_host_check = now + 0.1

    def memory(self):
        return {"peak_threads": self.threads, "rss_over_base_mib": round((self.peak - self.base) / MIB, 3)}


class Activity:
    """Count actual entrants, including workers on other OS threads."""

    def __init__(self):
        self.start = time.monotonic()
        self.lock = threading.Lock()
        self.starts = []
        self.open = self.streaming = self.peak = self.peak_streaming = 0

    def enter(self):
        with self.lock:
            self.starts.append(1000 * (time.monotonic() - self.start))
            self.open += 1
            self.peak = max(self.peak, self.open)

    def first(self):
        with self.lock:
            self.streaming += 1
            self.peak_streaming = max(self.peak_streaming, self.streaming)

    def leave(self, streaming=False):
        with self.lock:
            self.streaming -= int(streaming)
            self.open -= 1

    def wait(self, delay):
        self.enter()
        try:
            time.sleep(delay)
        finally:
            self.leave()

    def report(self, count):
        if len(self.starts) != count or self.open or self.streaming:
            raise AssertionError("lost, duplicated or leaked request")
        return {"opened": len(self.starts), "peak_open": self.peak, "peak_streaming": self.peak_streaming,
                "entry_p95_ms": round(sorted(self.starts)[math.ceil(count * 0.95) - 1], 2),
                "entry_last_ms": round(max(self.starts), 2)}


def fixture_frames(protocol, session):
    parts = (session, " ok")
    if protocol == "responses":
        events = [{"type": "response.output_text.delta", "delta": text} for text in parts]
        events.append({"type": "response.completed", "response": {
            "id": "resp_" + session, "model": "fixture", "status": "completed", "output": []}})
    elif protocol == "messages":
        events = [{"type": "content_block_delta", "index": 0,
                   "delta": {"type": "text_delta", "text": text}} for text in parts]
        events.extend([{"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
                       {"type": "message_stop"}])
    else:
        events = [{"object": "chat.completion.chunk", "id": session, "created": 1, "model": "fixture",
                   "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
                  for text in parts]
        events.append({"object": "chat.completion.chunk", "id": session, "created": 1, "model": "fixture",
                       "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    frames = [b"data: " + json.dumps(row).encode() + b"\n\n" for row in events]
    if protocol == "chat":
        frames.append(b"data: [DONE]\n\n")
    return frames


class FixtureStream(httpx.SyncByteStream, httpx.AsyncByteStream):
    """Split the wait evenly before and after the first data frame."""

    def __init__(self, activity, frames, delay):
        self.activity, self.frames, self.delay = activity, frames, delay
        self.started = self.closed = False
        self.activity.enter()

    def frame(self, index):
        if index == 0:
            self.started = True
            self.activity.first()
        return self.frames[index]

    def __iter__(self):
        for index in range(len(self.frames)):
            if index < 2:
                time.sleep(self.delay / 2)
            yield self.frame(index)

    async def __aiter__(self):
        for index in range(len(self.frames)):
            if index < 2:
                await asyncio.sleep(self.delay / 2)
            yield self.frame(index)

    def close(self):
        if not self.closed:
            self.closed = True
            self.activity.leave(self.started)

    async def aclose(self):
        self.close()


def mock_wire(activity, protocol, delay):
    def reply(request):
        if request.url.host != "offline.invalid" or request.url.path != PROTOCOLS[protocol][1]:
            raise AssertionError("unexpected route")
        if json.loads(request.content).get("stream") is not True:
            raise AssertionError("expected wire stream")
        session = re.search(rb"req-[0-9]+", request.content).group().decode()
        body = FixtureStream(activity, fixture_frames(protocol, session), delay)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    return httpx.MockTransport(reply)


def synchronous_request(stack, transport, protocol, mode):
    import agent_harness as harness
    from agent_loop import _ThreadToAsyncQueue
    from agent_openai import chat_completion, run_chat_completion_stream_worker
    from agent_request_executor import run_request_worker

    http = stack.enter_context(httpx.Client(transport=transport, trust_env=False))
    for name, value in (("executor_http_client", http), ("_executor_override_cache", {}),
                        ("_executor_transport_cache", {})):
        stack.enter_context(patch.object(harness, name, value))
    candidate = harness._profile_candidate({
        "id": "offline", "llm_type": PROTOCOLS[protocol][0], "model": "fixture",
        "base_url": "https://offline.invalid/v1", "api_key": "offline",
        "max_output_tokens": 32, "thinking_mode": "disabled",
    })

    async def run(session):
        client = harness.ExecutorLLMClient([candidate])
        args = (client, "fixture", [harness.UserMessage(content=session)])
        if mode == "sync-buffer":
            result = await run_request_worker(chat_completion, *args, temperature=0, max_tokens=32)
            return result.choices[0].message.content
        target = asyncio.Queue()
        bridge = _ThreadToAsyncQueue(asyncio.get_running_loop(), target)
        await run_request_worker(run_chat_completion_stream_worker, bridge, *args, temperature=0, max_tokens=32)
        # The fixture contains only two small text chunks. Drain the real
        # bridge through its end marker, including any scheduled text flush.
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

    return run


async def async_request(reader, session):
    result = []

    async def emit(text):
        result.append(text)

    await reader(session, emit)
    return "".join(result)


async def run_level(mode, protocol, count, delay, guard):
    from agent_request_executor import run_request_worker
    from session_control.resources import ControlResources

    loop = asyncio.get_running_loop()
    activities, tools, runs = Activity(), Activity(), Activity()
    task_group = SessionTasks()
    async with AsyncExitStack() as stack:
        desktop = control = None
        if mode == "desktop":
            desktop = stack.enter_context(ThreadPoolExecutor(count, thread_name_prefix="desktop-fixture"))
        if mode == "im":
            control = ControlResources()
            stack.callback(control.close)

        async def mimic_run():
            # Representative executor creation on the run's private loop.
            await asyncio.to_thread(lambda: None)
            await run_request_worker(activities.wait, delay)

        def private_loop():
            runs.enter()
            try:
                return asyncio.run(mimic_run())
            finally:
                runs.leave()

        async def request(session):
            if desktop:
                await loop.run_in_executor(desktop, private_loop)
            elif control:
                admitted = control.runtime.try_submit("source", private_loop)
                if admitted is None:
                    raise AssertionError("unexpected admission refusal")
                await admitted
            else:
                await run_request_worker(activities.wait, delay)

        fixture = mock_wire(activities, protocol, delay)
        if mode.startswith("sync-"):
            request = synchronous_request(stack, fixture, protocol, mode)
        elif mode.startswith("async-") or mode == "mixed":
            streams = await stack.enter_async_context(OfflineStreams(fixture))
            reader = streams.sdk_text if mode == "async-sdk" else streams.sse_text

            async def request(session):
                return await async_request(reader, session)

        if mode == "mixed":
            local = stack.enter_context(ThreadPoolExecutor(8, thread_name_prefix="tool-fixture"))

        guard.reset()
        activities.start = tools.start = runs.start = started = time.monotonic()
        cpu = time.process_time()
        sessions = [f"req-{i}" for i in range(count)]
        jobs = []

        async def launch():
            for i, sid in enumerate(sessions, 1):
                jobs.append(task_group.start(sid, "run", lambda sid=sid: request(sid)))
                if mode in ("async-paced", "mixed") and i % 5 == 0:
                    # Yield launch work to timers. No request slot or completion wait.
                    await asyncio.sleep(0)
            return await asyncio.gather(*jobs)

        if mode == "mixed":
            # Start tools independently of the HTTP tasks.
            local_jobs = [loop.run_in_executor(local, tools.wait, delay) for _ in sessions]
        else:
            local_jobs = []
        batch = asyncio.gather(launch(), *local_jobs)
        lag = 0.0
        try:
            while not batch.done():
                tick = time.monotonic()
                await asyncio.sleep(0.004)
                lag = max(lag, time.monotonic() - tick - 0.004)
                guard.check()
            results = (await batch)[0]
        finally:
            batch.cancel()
            for task in jobs + local_jobs:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*jobs, *local_jobs, batch, return_exceptions=True)
        elapsed = time.monotonic() - started
        if mode not in ("pool", "im", "desktop") and results[:count] != [sid + " ok" for sid in sessions]:
            raise AssertionError("cross-session or incomplete output")
        if task_group.active:
            raise AssertionError("session was not released")
        return {"case": mode, "protocol": protocol if activities.peak_streaming else None,
                "n": count, "wait_ms": round(delay * 1000), **activities.report(count),
                "batch_ms": round(elapsed * 1000, 2), "cpu_ms": round((time.process_time() - cpu) * 1000, 2),
                "lag_ms": round(lag * 1000, 2), **guard.memory(),
                **({"run_loops": runs.report(count)} if mode in ("desktop", "im") else {}),
                **({"tools": tools.report(count)} if mode == "mixed" else {})}


def context_ladder(root, levels, turns, trimmed):
    from agent_harness import _dict_to_message, ExecutorLLMClient
    from agent_openai import _messages_to_params_for_client
    from runtime_v2 import RuntimeEvent, RuntimeProjector, RuntimeModelProjection

    projection = RuntimeModelProjection(root)
    events = (RuntimeEvent(i, row["type"], "synthetic", payload=row["payload"])
              for i, row in enumerate(rows(turns), 1))
    raw = json.dumps(RuntimeProjector().project(events), separators=(",", ":"), ensure_ascii=False).encode()
    client = ExecutorLLMClient([{"transport": object(), "model": "fixture", "input_modalities": ["text"]}])
    retained, samples = [], []

    def materialize():
        start = time.thread_time_ns()
        snapshot = json.loads(raw)
        parsed = time.thread_time_ns()
        history = projection._messages_with_snapshot_branch(snapshot, seen={("synthetic", None)})
        messages = [_dict_to_message(row) for row in history]
        params = _messages_to_params_for_client(client, messages)
        payload = json.dumps({"messages": params}, ensure_ascii=False, separators=(",", ":")).encode()
        if len(params) != turns * 2:
            raise AssertionError("unexpected model history length")
        # Compare retaining all intermediate structures against releasing only
        # the two derived dict lists. The full snapshot and wire bytes stay live.
        state = (snapshot, messages, payload) if trimmed else (snapshot, history, messages, params, payload)
        return state, (
            (parsed - start) / 1e6, (time.thread_time_ns() - parsed) / 1e6)

    materialize()
    gc.collect()
    guard = Guard()
    for n in levels:
        guard.reset()
        while len(retained) < n:
            guard.check()
            state, timing = materialize()
            retained.append(state)
            samples.append(timing)
            guard.check()
            time.sleep(0.016)
        rss = (guard.process.memory_info().rss - guard.base) / MIB
        print(json.dumps({"turns": turns, "trimmed": trimmed, "n": n, "snapshot_bytes": len(raw), "payload_bytes": len(state[-1]),
                          "resident_growth_mib": round(rss, 3), "mib_per_session": round(rss / n, 3),
                          "parse_cpu_ms": round(statistics.median(pair[0] for pair in samples), 3),
                          "prepare_cpu_ms": round(statistics.median(pair[1] for pair in samples), 3)}), flush=True)
        time.sleep(0.12)


async def ladder(args, levels):
    from agent_request_executor import shutdown_request_executor

    guard = Guard()
    try:
        if args.case.startswith(("sync-", "async-")) or args.case == "mixed":
            # Pay lazy SDK imports and validate the route before the first measured level.
            await run_level(args.case, args.protocol, 1, 0.01, guard)
        gc.collect()
        guard.base = guard.process.memory_info().rss
        for n in levels:
            report = await run_level(args.case, args.protocol, n, args.wait_ms / 1000, guard)
            print(json.dumps(report), flush=True)
            await asyncio.sleep(0.18)
    finally:
        shutdown_request_executor(wait=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=MODES, required=True)
    parser.add_argument("--protocol", choices=PROTOCOLS, default="chat")
    parser.add_argument("--max-sessions", type=int, choices=LEVELS, default=50)
    parser.add_argument("--wait-ms", type=int, choices=(80, 160, 240), default=80)
    args = parser.parse_args()
    if args.protocol != "chat" and not args.case.startswith("sync-"):
        parser.error("only production worker cases can select a different protocol")
    levels = [n for n in LEVELS if n <= args.max_sessions]
    try:
        Guard().check()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            isolate(root)
            os.environ.update(OPENAI_HEDGE_MAX_ATTEMPTS="0", OPENAI_TOTAL_REQUEST_BUDGET="1",
                              OPENAI_ERROR_MAX_RETRIES="1", LLM_CANDIDATE_RETRY_ATTEMPTS="0",
                              RESPONSES_WEBSOCKET_MODE="disabled")
            if args.case.startswith("context-"):
                context_ladder(root, levels, 2 if args.case == "context-short" else 400,
                               args.case == "context-trimmed")
            else:
                asyncio.run(ladder(args, levels))
    except CapacityStop as exc:
        print(json.dumps({"stopped": str(exc)}), flush=True)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
