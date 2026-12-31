"""Loopback HTTP/1.1 capacity test. Optional temporary local reads, no external routes."""
from __future__ import annotations

import argparse
from collections import Counter
import asyncio
import gc
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time

if __package__:
    from .benchmark_session_capacity import Activity, Guard, LEVELS, PROTOCOLS, fixture_frames, isolate
else:
    from benchmark_session_capacity import Activity, Guard, LEVELS, PROTOCOLS, fixture_frames, isolate


class Endpoint:
    """Count requests after the full POST, streams after the first SSE frame."""
    def __init__(self, protocol, delay):
        self.protocol, self.delay = protocol, delay
        self.errors = []
        self.active = Activity()
        self.connections = set()
        self.hold = None
        self.reads = {}
        self.responses = Counter()

    def read_frames(self, session):
        calls = self.reads[session]
        deltas = [({"content": session}, None)]
        for index, (key, (path, _expected)) in enumerate(calls.items()):
            args = json.dumps(dict(path=str(path), start_line=2, line_count=2))
            # Fragment the argument stream to exercise durable draft updates.
            for part in range(0, len(args), 32):
                call = {"index": index, "function": {"arguments": args[part:part + 32]}}
                if not part:
                    call.update(type="function", id=key)
                    call["function"]["name"] = "read_file"
                deltas.append(({"tool_calls": [call]}, None))
        deltas.append(({}, "tool_calls"))
        chunks = [{"object": "chat.completion.chunk", "id": session + "-tools",
                   "created": 1, "model": "fixture", "choices": [
                       {"index": 0, "delta": delta, "finish_reason": finish}]}
                  for delta, finish in deltas]
        return [b"data: " + json.dumps(row).encode() + b"\n\n" for row in chunks] + [b"data: [DONE]\n\n"]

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
                self.responses[sid] += 1
                if self.reads:
                    if self.responses[sid] == 2:
                        replies = [row for row in json.loads(body)["messages"] if row["role"] == "tool"]
                        if len(replies) != len(self.reads[sid]) or {
                            row["tool_call_id"] for row in replies} != set(self.reads[sid]):
                            raise AssertionError("missing or duplicate model tool result")
                        for row in replies:
                            expected = self.reads[sid][row["tool_call_id"]][1]
                            if expected.strip() not in str(row["content"]):
                                raise AssertionError(str(row)[:200])
                        final = b"".join(fixture_frames(self.protocol, sid))
                        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
                                     + str(len(final)).encode() + b"\r\n\r\n" + final)
                        await writer.drain()
                        continue
                    if self.responses[sid] != 1:
                        raise AssertionError("unexpected model retry")
                    parts = self.read_frames(sid)
                else:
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
                        await asyncio.sleep(int(sid[4:]) * (.17 if self.reads else .1))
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


async def scheduled(candidate, sid, args, resources):
    """Exercise both scheduling layers independently of prompt and disk cost."""
    from background_tools import run_react_worker

    async def consume():
        return await run_react_worker(lambda: request(candidate, sid, args.buffer, args.history_turns))

    if args.entry == "im":
        def legacy():
            return asyncio.run(consume())
        shared = not args.legacy
        return await resources.runtime.try_submit("offline", consume if shared else legacy)
    if args.entry == "desktop":
        from agent_async_runtime import submit_desktop
        return await asyncio.wrap_future(submit_desktop(consume, sid))
    return await request(candidate, sid, args.buffer, args.history_turns)


async def pipeline(endpoint, candidate, args):
    """Paced cold turns with actual astream_events, request and durable commit."""
    from types import SimpleNamespace
    from contextlib import ExitStack
    from unittest.mock import patch
    import agent_harness as h
    import agent_loop as agent
    import webui
    from session_control.service import SessionControlService
    from session_control.store import ControlStore
    from runtime_v2 import RuntimeHistoryOps

    work = Path(os.environ["WORK_DIR"])
    work.mkdir(parents=True, exist_ok=True)
    manager = h.session_manager
    ops = RuntimeHistoryOps(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    held = {}

    def reserve(sid, run):
        if sid not in held:
            held[sid] = run
            return run

    def release(sid, run):
        assert held.pop(sid) == run

    deps = SimpleNamespace(session_manager=manager, reserve_start=reserve, release_start=release,
                           is_stream_active=lambda sid: sid in held, astream_events=agent.astream_events)
    store = ControlStore(work / "fixture.db")
    store.put("host_sources", "feishu-transport", {"epoch": 1, "enabled": True})
    control = SessionControlService(deps, store, SimpleNamespace(ensure_live=lambda principal: None))
    control.resources.runtime.on_complete = None  # dispatch the admitted ops below exactly once

    def model_config(_sid):
        return h.ExecutorLLMClient([candidate]), "fixture", 2048, 1_000_000

    class Connected:
        async def is_disconnected(self):
            return False

    async def desktop(sid, text):
        response = await webui.chat(
            request=Connected(), message=text, session_id=sid, client_run_id="run-" + text,
            stream_protocol="runtime_v2", followup_steer=False, queued_followup=False,
            queued_followup_manual=False, steer_id="", selected_skills="[]", ui_message=text,
            ui_language="zh-CN", attachments="[]", preserve_unread_result=False,
        )
        if response.status_code != 200:
            raise AssertionError((sid, response.status_code, response.body))
        final = []
        async for packet in response.body_iterator:
            if packet.strip() == "data: [DONE]":
                continue
            row = json.loads(packet.removeprefix("data: "))
            if row.get("type") == "final":
                final.append(row["content"])
            if row.get("type") in {"error", "run_failed"}:
                raise RuntimeError(str(row)[:400])
        if final != [text + " ok"]:
            raise AssertionError((text, final))

    n = args.sessions
    calls = getattr(args, "reads", 0)
    if calls:
        import execution_metrics
        from runtime_v2.execution_journal import ExecutionJournal
        from runtime_v2.recovery_checkpoint import RecoveryCheckpoint
        journal = ExecutionJournal(manager.sessions_dir, manager._resolve_session_path)
        for index in range(n):
            text = f"req-{index}"
            folder = work / text
            folder.mkdir()
            endpoint.reads[text] = {}
            for j in range(calls):
                path = folder / f"in-{j}.txt"
                line = f"value {index}-{j} 资料"
                path.write_text(f"ignored\n{line}\nlast\n", encoding="utf-8")
                endpoint.reads[text][f"read-{index}-{j}"] = (path, f"[lines 2-3 of 3]\n{line}\nlast\n")
    cpu = time.process_time()
    endpoint.active = Activity()
    endpoint.delay = .02
    endpoint.hold = asyncio.Event()
    guard = Guard()
    runs, operations = {}, {}
    thread_groups = Counter()
    first_deltas = set()
    delta_lock = threading.Lock()
    put = agent._ThreadToAsyncQueue.put

    def observe(queue, row):
        put(queue, row)
        if row and row[0] == "content" and re.fullmatch(r"req-[0-9]+", row[1]):
            with delta_lock:
                first_deltas.add(row[1])

    def received():
        with delta_lock:
            return len(first_deltas)

    stop_probes = threading.Event()
    probes, loop_lag = [], {}

    async def pulse(name):
        maximum = 0
        while not stop_probes.is_set():
            before = time.monotonic()
            await asyncio.sleep(.01)
            maximum = max(maximum, time.monotonic() - before - .01)
        loop_lag[name] = round(maximum * 1000, 2)

    peak_timers = 0
    start = time.monotonic()
    lag = 0
    with ExitStack() as stack:
        stack.enter_context(patch.object(agent._ThreadToAsyncQueue, "put", observe))
        if not args.legacy:
            import agent_async_runtime as runtime
            import agent_async_http as http
            for owner in (runtime.sessions, runtime.react, http._network):
                probes.append(asyncio.wrap_future(owner.submit(lambda name=owner.name: pulse(name))))
        for module in (h, agent):
            stack.enter_context(patch.object(module, "resolve_executor_config_for_session", model_config))
        stack.enter_context(patch.object(h, "warm_llm_connections_if_stale", lambda: False))
        stack.enter_context(patch.object(agent, "setup_logging", lambda *a, **kw: None))
        stack.enter_context(patch.object(agent, "schedule_session_title_generation", lambda *a: False))
        stack.enter_context(patch.object(agent, "machine_network_available", lambda: True))

        async def admit(index):
            text = f"req-{index}"
            sid, *_ = await asyncio.to_thread(manager.get_or_create_session, work_dir=str(work / text if calls else work))
            if args.entry == "desktop" or (args.entry == "mixed" and index % 2 == 0):
                fut = asyncio.create_task(desktop(sid, text))
            else:
                op, _ = store.admit("offline", text, "session.send", {
                    "message": text, "session_id": sid, "_principal": {"id": "offline", "admin": True},
                    "_source": {"id": "feishu-transport", "epoch": 1}})
                operations[sid] = op["id"]
                result = await control._dispatch_operation(op)
                if result != "started":
                    raise AssertionError((result, store.get_operation(op["id"])))
                fut = control.workers[sid][0]
            runs[sid] = (fut, text)

        async def run():
            for i in range(n):
                await admit(i)
                await asyncio.sleep(.25)
            until = time.monotonic() + 3
            while received() < n and time.monotonic() < until:
                await asyncio.sleep(.02)
            await asyncio.sleep(.2)
            if received() != n or endpoint.active.streaming != n:
                # Releasing held sockets drains queued requests and changes both counters.
                observed = (received(), endpoint.active.streaming, n)
                endpoint.hold.set()
                await asyncio.gather(*(f for f, _ in runs.values()))
                raise AssertionError(observed)
            thread_groups.update(re.sub(r"[-_]\d+.*", "", th.name) for th in threading.enumerate())
            endpoint.hold.set()
            await asyncio.gather(*(f for f, _ in runs.values()))
            for sid, (_, text) in runs.items():
                if sid in operations:
                    op = store.get_operation(operations[sid])
                    if op["status"] != "succeeded" or op["delivery"] != "committed" or op["result"]["content"] != text + " ok":
                        raise AssertionError((sid, op["status"], op["result"], op["error"]))
                if calls:
                    await asyncio.to_thread(execution_metrics.flush, sid)
                    if (not await asyncio.to_thread(ops.snapshots.wait_for_checkpoint, sid)
                            or not await asyncio.to_thread(RecoveryCheckpoint.wait, journal, sid)):
                        raise AssertionError("checkpoint timeout")
                rows = await asyncio.to_thread(ops.event_log.read_all, sid)
                if calls:
                    results = [r.payload for r in rows if r.type == "tool_finished"]
                    if len(results) != calls or endpoint.responses[text] != 2:
                        raise AssertionError((text, results, endpoint.errors))
                    observed = {r["tool_call_id"]: (r["tool"], r["result"]) for r in results}
                    expected = {key: ("read_file", value) for key, (_, value) in endpoint.reads[text].items()}
                    if observed != expected:
                        raise AssertionError((text, observed, expected))
                finals = [r.payload.get("content") for r in rows if r.type == "assistant_final_committed"]
                if finals != [text + " ok"]:
                    raise AssertionError((sid, finals))
            if held or endpoint.errors or len(runs) != n:
                raise AssertionError((held, endpoint.errors, len(runs)))

        task = asyncio.create_task(run())
        try:
            while not task.done():
                t = time.monotonic()
                await asyncio.sleep(.01)
                lag = max(lag, time.monotonic() - t - .01)
                # This deliberately paced, multi-stage test uses the same
                # memory and thread ceilings, with a rolling CPU guard.
                if t - guard.since > 2:
                    peak, threads = guard.peak, guard.threads
                    if time.process_time() - cpu > 12 or t - start > 35:
                        raise RuntimeError("full-turn budget reached")
                    guard.cpu, guard.start = time.process_time(), t
                    guard.reset()
                    guard.peak, guard.threads = peak, threads
                guard.check()
                peak_timers = max(peak_timers, sum(isinstance(th, threading.Timer) for th in threading.enumerate()))
            await task
            stop_probes.set()
            await asyncio.gather(*probes)
            elapsed_cpu = time.process_time() - cpu
            if not calls and endpoint.responses != Counter({f"req-{i}": 1 for i in range(n)}):
                raise AssertionError(("unexpected request counts", endpoint.responses))
            print(json.dumps(dict(entry=args.entry, n=n, persisted=len(runs), im=len(operations),
                                  completed_tools=calls*n, requests=sum(endpoint.responses.values()),
                                  peak_rss_mib=round(guard.peak / 2**20, 2),
                                  cpu_ms_per_tool=round(elapsed_cpu * 1000 / (calls*n), 3) if calls else None,
                                  simultaneous_first_deltas=received(), worker_max_lag_ms=loop_lag,
                                  **endpoint.active.report(n), **guard.memory(), peak_timers=peak_timers, held_threads=thread_groups, max_lag_ms=round(lag * 1000, 1),
                                  wall_s=round(time.monotonic() - start, 3),
                                  cpu_s=round(elapsed_cpu, 5))), flush=True)
        finally:
            stop_probes.set()
            endpoint.hold.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await control.close()


async def level(endpoint, candidate, n, args, guard, resources):
    guard.reset()
    cpu = time.process_time()
    ids = [f"req-{i}" for i in range(n)]
    tools = None
    if args.tool_waits and n > 1:
        from agent_async_runtime import react
        tools = Activity()
        waits = [asyncio.wrap_future(react.submit(lambda: asyncio.to_thread(tools.wait, .16)))
                 for _ in range(n)]
        await asyncio.sleep(.01)
    active = endpoint.active = Activity()
    batch = asyncio.gather(*(scheduled(candidate, sid, args, resources) for sid in ids))
    lag = 0
    try:
        while not batch.done():
            start = time.monotonic()
            await asyncio.sleep(.004)
            lag = max(lag, time.monotonic() - start - .004)
            guard.check()
        output = await batch
        if endpoint.errors or output != [sid + " ok" for sid in ids]:
            raise AssertionError((endpoint.errors, output))
        return dict(entry=args.entry, protocol=args.protocol, buffered=args.buffer,
                    history_turns=args.history_turns, wait_ms=round(endpoint.delay * 1000), tool_peak=tools.peak if tools else 0,
                    n=n, **active.report(n),
                    wall_ms=round((time.monotonic() - active.start) * 1000, 2),
                    cpu_ms=round((time.process_time() - cpu) * 1000, 2),
                    max_lag_ms=round(lag * 1000, 2), **guard.memory())
    finally:
        if not batch.done():
            batch.cancel()
            await asyncio.gather(batch, return_exceptions=True)
        if tools:
            await asyncio.gather(*waits)
            tools.report(n)


async def ladder(args):
    from agent_request_executor import shutdown_request_executor
    import agent_harness as h
    import agent_loop  # noqa: F401
    endpoint = Endpoint(args.protocol, .01)
    server = await asyncio.start_server(endpoint.handle, "127.0.0.1", 0, backlog=100)
    candidate = candidate_for(args.protocol, server.sockets[0].getsockname()[1])
    from session_control.resources import ControlResources
    resources = ControlResources()
    try:
        if args.full:
            return await pipeline(endpoint, candidate, args)
        guard = Guard()
        await level(endpoint, candidate, 1, args, guard, resources)
        endpoint.delay = args.wait_ms / 1000
        gc.collect()
        guard.base = guard.process.memory_info().rss
        for n in (LEVELS if args.ladder else [args.sessions] * args.repeats):
            report = await level(endpoint, candidate, n, args, guard, resources)
            await asyncio.sleep(.18)
            report["idle_connections"] = len(endpoint.connections)
            report["idle_threads"] = guard.process.num_threads()
            report["idle_rss_mib"] = round((guard.process.memory_info().rss - guard.base) / (2 ** 20), 3)
            print(json.dumps(report), flush=True)
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(endpoint.connections):
            writer.close()
        resources.close()
        if args.entry != "model" and not args.legacy:
            from agent_async_runtime import shutdown_runs
            await asyncio.to_thread(shutdown_runs, wait=True)
        await asyncio.to_thread(shutdown_request_executor, wait=True)
        h.executor_http_client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=int, choices=LEVELS, default=50)
    parser.add_argument("--ladder", action="store_true")
    parser.add_argument("--repeats", type=int, choices=[1, 3, 5], default=1)
    parser.add_argument("--history-turns", type=int, choices=[0, 400], default=0)
    parser.add_argument("--wait-ms", type=int, choices=[80, 320], default=320)
    parser.add_argument("--tool-waits", action="store_true")
    parser.add_argument("--protocol", choices=PROTOCOLS, default="chat")
    parser.add_argument("--buffer", action="store_true")
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--entry", choices=("model", "desktop", "im", "mixed"), default="model")
    parser.add_argument("--reads", type=int, choices=(0, 1, 4, 8), default=0,
                        help="Local read_file calls per full loopback chat turn")
    parser.add_argument("--full", action="store_true")
    args = parser.parse_args()
    if args.reads and (not args.full or args.protocol != "chat" or args.sessions * args.reads > 50):
        parser.error("use --full --protocol chat with up to 50 total fixture reads per process")
    if args.full and (args.entry == "model" or args.ladder or args.buffer or args.history_turns):
        parser.error("--full needs desktop, im or mixed entry, one size and streaming")
    if args.repeats > 1 and (args.full or args.ladder):
        parser.error("repeats requires a single network or scheduler level")
    if args.legacy and args.full and args.sessions > 8:
        parser.error("legacy full turns exceed the benchmark thread budget above 8")
    if args.legacy and args.entry == "desktop" and (args.ladder or args.sessions > 32):
        parser.error("legacy desktop workers exceed the benchmark thread budget above 32")
    if args.entry == "mixed" and not args.full:
        parser.error("use --full for mixed entry")
    if args.tool_waits and (args.full or args.legacy or args.entry not in {"desktop", "im"}):
        parser.error("tool waits require a shared desktop or im scheduler benchmark")
    Guard().check()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        isolate(root)
        if args.full:
            for template in (Path(__file__).resolve().parents[2] / "app").glob("*.md"):
                shutil.copyfile(template, root / "app" / template.name)
        os.environ.update(NO_PROXY="*", OPENAI_HEDGE_MAX_ATTEMPTS="0", OPENAI_TOTAL_REQUEST_BUDGET="1",
                          OPENAI_ERROR_MAX_RETRIES="1", LLM_CANDIDATE_RETRY_ATTEMPTS="0",
                          RESPONSES_WEBSOCKET_MODE="disabled", MYAGENT_ASYNC_MODEL_IO=str(int(not args.legacy)),
                          MYAGENT_SHARED_RUN_LOOPS=str(int(not args.legacy)))
        asyncio.run(ladder(args))


if __name__ == "__main__":
    main()
