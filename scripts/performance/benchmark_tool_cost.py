"""Isolated, finite CPU benchmark. Run each case in a fresh desktop Python.

The ladder uses real local tools with synthetic per-session work directories.
The desktop cases include chat, loopback SSE, policies, hooks and durable facts.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import tempfile
import time
from unittest.mock import patch

if __package__:
    from .benchmark_session_capacity import Guard, isolate
    from .benchmark_model_concurrency import candidate_for
else:
    from benchmark_session_capacity import Guard, isolate
    from benchmark_model_concurrency import candidate_for


def child_cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


async def measure(guard, label, sessions, count, action):
    guard.reset()
    child, cpu, wall = child_cpu(), time.process_time(), time.perf_counter()
    task = asyncio.create_task(action())
    try:
        while not task.done():
            await asyncio.wait([task], timeout=.02)
            guard.check()
        results = await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    wall_ms = (time.perf_counter() - wall) * 1000
    cpu_ms = (time.process_time() - cpu) * 1000
    child_ms = (child_cpu() - child) * 1000
    if len(results) != count:
        raise AssertionError((label, len(results)))
    packed = json.dumps(results, ensure_ascii=False).encode()
    print(json.dumps(dict(case=label, sessions=sessions, calls=count,
                          cpu_ms=round(cpu_ms, 3), cpu_per_call_ms=round(cpu_ms / count, 4),
                          child_cpu_ms=round(child_ms, 3), wall_ms=round(wall_ms, 3),
                          peak_rss_mib=round(guard.peak / 2**20, 2), **guard.memory(),
                          sha256=hashlib.sha256(packed).hexdigest())), flush=True)
    await asyncio.sleep(.15)


def fixtures(root, lines, hits, files, copies=1):
    root.mkdir(parents=True, exist_ok=True)
    for i in range(copies):
        (root / f"input{i}.txt").write_text("unit test 资料\n" * lines, encoding="utf-8")
    (root / "matches.txt").write_text("needle data\n" * hits, encoding="utf-8")
    for i in range(files):
        (root / f"src{i}.py").touch()


async def local_calls(root, lines, hits, files, names, index=0):
    from agent_loop import _invoke_plain_tool, tools
    from agent_tools import tool_work_dir_override

    args = {
        "read_file": dict(path=f"input{index}.txt", start_line=2, line_count=4),
        "grep": dict(path="matches.txt", pattern="needle", mode="fixed"),
        "glob": dict(path=str(root), pattern="**/*.py"),
        "run_shell": dict(command="printf tool-check", login=False, workdir=str(root)),
    }
    out = []
    with tool_work_dir_override(root):
        for name in names:
            result = await _invoke_plain_tool(tools[name], args[name])
            if name == "glob":
                expected = sorted(str(root / f"src{i}.py") for i in range(files))
                if sorted(result.splitlines()) != expected:
                    raise AssertionError(result[:300])
                result = "\n".join(expected)
            elif name == "read_file":
                if result != f"[lines 2-5 of {lines}]\n" + "unit test 资料\n" * 4:
                    raise AssertionError(result[:300])
            elif name == "grep":
                if result != "\n".join(f"{root}/matches.txt:{i + 1}: needle data" for i in range(hits)):
                    raise AssertionError(result[:300])
            elif "tool-check" not in result or "Error:" in result:
                raise AssertionError(result[:300])
            out.append(result.replace(str(root), "<work>"))
    return out


async def local_bench(work, ladder):
    import agent_loop  # noqa: F401
    names = ("read_file", "grep", "glob")
    warm = work / "warm"
    fixtures(warm, 50, 3, 3)
    await local_calls(warm, 50, 3, 3, names)
    guard = Guard()
    if ladder:
        sizes = (2048, 16, 12)
        for n in (1, 4, 16, 50):
            roots = [work / f"level{n}" / f"s{i:02d}" for i in range(n)]
            for root in roots:
                fixtures(root, *sizes)
            async def batch():
                values = await asyncio.gather(*(local_calls(root, *sizes, names) for root in roots))
                return [value for group in values for value in group]
            await measure(guard, "ladder", n, n * len(names), batch)
    else:
        sizes = (80000, 384, 240)
        root = work / "local"
        fixtures(root, *sizes, copies=4)
        for name, repeats in (("read_file", 4), ("read_warm", 32), ("grep", 6),
                              ("glob", 8), ("run_shell", 1)):
            async def batch():
                values = []
                for i in range(repeats):
                    tool = "read_file" if name == "read_warm" else name
                    values.extend(await local_calls(root, *sizes, (tool,), i % 4))
                return values
            await measure(guard, name, 1, repeats, batch)


async def shell_bench(work):
    """Isolate first use from prior file work and subsequent process starts."""
    import agent_loop  # noqa: F401
    work.mkdir(parents=True, exist_ok=True)
    guard = Guard()
    for label, calls in (("shell-first", 1), ("shell-warm", 3)):
        async def batch():
            out = []
            for _ in range(calls):
                out.extend(await local_calls(work, 0, 0, 0, ("run_shell",)))
            return out
        await measure(guard, label, 1, calls, batch)


async def lookup_bench(work):
    """Synthetic catalog, real plugin state and live session path resolution."""
    import tracemalloc
    from types import SimpleNamespace
    import uuid
    import agent_extensions as extensions
    import agent_tools
    from agent_harness import session_manager as manager

    guard = Guard()
    work.mkdir(exist_ok=True, parents=True)
    state = work / "plugins.json"
    os.environ["PLUGINS_STATE_PATH"] = str(state)
    plugins = tuple(SimpleNamespace(plugin_id=f"unit-{i}", content_signature=f"r{i}") for i in range(24))
    state.write_text(json.dumps({"version": 1, "plugins": {
        p.plugin_id: {"enabled": bool(i % 2)} for i, p in enumerate(plugins)}}), encoding="utf-8")
    loaded = SimpleNamespace(plugins=plugins, globally_enabled=True, errors=())
    with patch.object(extensions, "load_plugins", lambda: loaded):
        sample = json.loads(extensions.plugin_registry_signature())
        if [row[2] for row in sample["plugins"]] != [bool(i % 2) for i in range(len(plugins))]:
            raise AssertionError(sample)

        async def catalog():
            return [extensions.plugin_registry_signature() for _ in range(16)]
        await measure(guard, "registry", 1, 16, catalog)

    text = "return sample.value + 1  # 常用输出\n" * 2048
    async def redact():
        return [agent_tools.redact_sensitive_tool_text(text) for _ in range(32)]
    await measure(guard, "redact", 1, 32, redact)

    sid, *_ = manager.get_or_create_session(work_dir=str(work))
    for count in (0, 2048, 8192):
        manager._save_subagent_index({str(uuid.UUID(int=i+1)): sid for i in range(count)})
        expected = manager._resolve_session_path(sid)
        async def lookups():
            return [manager._resolve_session_path(sid) == expected for _ in range(400)]
        await measure(guard, f"resolve-{count}", 1, 400, lookups)
        tracemalloc.start()
        try:
            if manager._resolve_session_path(sid) != expected:
                raise AssertionError("changed session root")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        print(json.dumps(dict(case=f"alloc-{count}", lookup_peak_bytes=peak)), flush=True)


async def journal_bench(work):
    import uuid
    from agent_harness import session_manager as manager
    from runtime_v2.execution_journal import ExecutionJournal
    from runtime_v2.recovery_checkpoint import RecoveryCheckpoint

    journal = ExecutionJournal(manager.sessions_dir, manager._resolve_session_path)
    guard = Guard()
    for history, children in ((0, 0), (4096, 0), (4096, 2048)):
        sid, *_ = manager.get_or_create_session(work_dir=str(work))
        manager._save_subagent_index({str(uuid.UUID(int=i+1)): sid for i in range(children)})
        if history:
            journal.log.append_batch(sid, [
                dict(type="execution_recorded", payload=dict(
                    execution_id=f"old-{i}", run_id="past", kind="tool", tool_call_id=f"old-{i}",
                    attempt_id="1", status="completed", result="prior")) for i in range(history)])
        journal.read(sid)
        start_seq = journal.log.next_seq(sid)
        if not RecoveryCheckpoint.wait(journal, sid):
            raise RuntimeError("journal warmup timed out")
        await asyncio.sleep(.1)

        def batch():
            expected = []
            for i in range(24):
                key = f"call-{i}"
                base = dict(tool="read_file", run_id="active", stream_seq=1, react_iter=1,
                            tool_call_id=key, tool_call_index=i)
                for seq in range(1, 4):
                    journal.record(sid, dict(base, type="tool_call_delta", arguments_delta="x", delta_seq=seq))
                journal.record(sid, dict(base, type="tool_pending", args={}))
                journal.record(sid, dict(base, type="tool_call", result=key, args={}))
                expected.append((key, "xxx", key, "completed"))
            records = journal.read(sid, min_runtime_seq=start_seq)["execution_records"]
            results = [(r["tool_call_id"], r["arguments_raw"], r["result"], r["status"]) for r in records]
            if results != expected or not RecoveryCheckpoint.wait(journal, sid):
                raise AssertionError("incorrect journal records")
            return results

        await measure(guard, f"journal-{history}-{children}", 1, 24, lambda: asyncio.to_thread(batch))


class Reply:
    """One offline model, one sequential session, three requests per turn."""

    def __init__(self):
        self.rounds = []
        self.errors = []
        self.connections = set()

    async def handle(self, reader, writer):
        self.connections.add(writer)
        try:
            while (first := await reader.read(1)):
                header = first + await reader.readuntil(b"\r\n\r\n")
                length = next(int(line.split(b":")[1]) for line in header.splitlines()
                              if line.lower().startswith(b"content-length:"))
                request = json.loads(await reader.readexactly(length))
                if not request["stream"] or not self.rounds or not header.startswith(b"POST /v1/chat/completions "):
                    raise ValueError("unexpected model request")
                tools = self.rounds.pop(0)
                delta = {"role": "assistant"}
                if tools:
                    delta["tool_calls"] = [
                        {"index": i, "type": "function", "id": key,
                         "function": {"name": name, "arguments": json.dumps(args)}}
                        for i, (key, name, args) in enumerate(tools)
                    ]
                else:
                    delta["content"] = "finished"
                reason = "tool_calls" if tools else "stop"
                chunks = [{"object": "chat.completion.chunk", "id": f"fixture-{len(self.rounds)}",
                           "created": 1, "model": "fixture",
                           "choices": [{"index": 0, "delta": data, "finish_reason": finish}]}
                          for data, finish in ((delta, None), ({}, reason))]
                body = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) + b"data: [DONE]\n\n"
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n\r\n" + body)
                await writer.drain()
        except Exception as exc:
            self.errors.append(str(exc))
        finally:
            self.connections.discard(writer)
            writer.close()


async def desktop_bench(work, label):
    import agent_harness as harness
    import agent_loop as agent
    import execution_metrics
    import webui
    from agent_async_runtime import shutdown_runs
    from agent_request_executor import shutdown_request_executor
    from runtime_v2 import RuntimeHistoryOps
    from runtime_v2.execution_journal import ExecutionJournal
    from runtime_v2.recovery_checkpoint import RecoveryCheckpoint

    class Connected:
        async def is_disconnected(self):
            return False

    manager = harness.session_manager
    if not manager.sessions_dir.resolve().is_relative_to(work.parent):
        raise RuntimeError("unexpected session root")
    ops = RuntimeHistoryOps(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    journal = ExecutionJournal(manager.sessions_dir, manager._resolve_session_path)
    endpoint = Reply()
    server = await asyncio.start_server(endpoint.handle, "127.0.0.1", 0)
    candidate = candidate_for("chat", server.sockets[0].getsockname()[1])

    def model(_sid):
        return harness.ExecutorLLMClient([candidate]), "fixture", 2048, 1_000_000

    async def turn(warm):
        root = work / ("warm" if warm else "measured")
        short = warm or label == "short"
        lines, hits, files = (10, 2, 2) if short else (80000, 80, 64)
        fixtures(root, lines, hits, files, copies=4 if not short else 8)
        reads = [(f"read-{i}", "read_file", dict(path=str(root / f"input{i}.txt"), start_line=2, line_count=4))
                 for i in range(8 if short else 4)]
        endpoint.rounds = [reads[:4], reads[4:] or [
            ("search", "grep", dict(path=str(root / "matches.txt"), pattern="needle", mode="fixed")),
            ("list", "glob", dict(path=str(root), pattern="**/*.py"))], []]
        expected = {key: name for group in endpoint.rounds for key, name, _ in group}
        sid, *_ = manager.get_or_create_session(work_dir=str(root))

        async def run():
            response = await webui.chat(
                request=Connected(), message="inspect", session_id=sid, client_run_id="bench-" + sid,
                stream_protocol="runtime_v2", followup_steer=False, queued_followup=False,
                queued_followup_manual=False, steer_id="", selected_skills="[]", ui_message="inspect",
                ui_language="zh-CN", attachments="[]", preserve_unread_result=False)
            if response.status_code != 200:
                raise AssertionError(response.status_code)
            final = []
            async for packet in response.body_iterator:
                if packet.strip() == "data: [DONE]":
                    continue
                event = json.loads(packet.removeprefix("data: "))
                if event.get("type") == "final":
                    final.append(event["content"])
                if event.get("type") in {"error", "run_failed"}:
                    raise AssertionError(str(event)[:300])
            if final != ["finished"] or endpoint.rounds or endpoint.errors:
                raise AssertionError((final, len(endpoint.rounds), endpoint.errors))
            execution_metrics.flush(sid)
            if not ops.snapshots.wait_for_checkpoint(sid) or not RecoveryCheckpoint.wait(journal, sid):
                raise AssertionError("checkpoint timeout")
            rows = ops.event_log.read_all(sid)
            if [r.payload.get("content") for r in rows if r.type == "assistant_final_committed"] != final:
                raise AssertionError("missing or duplicate persisted answer")
            results = {}
            for row in rows:
                if row.type != "tool_finished":
                    continue
                key = row.payload["tool_call_id"]
                value = row.payload["result"]
                if key in results or expected[key] != row.payload["tool"]:
                    raise AssertionError(key)
                if key == "list":
                    value = "\n".join(sorted(value.splitlines()))
                    target = "\n".join(sorted(str(root / f"src{i}.py") for i in range(files)))
                elif key == "search":
                    target = "\n".join(f"{root}/matches.txt:{i+1}: needle data" for i in range(hits))
                else:
                    target = f"[lines 2-5 of {lines}]\n" + "unit test 资料\n" * 4
                if value != target:
                    raise AssertionError((key, value[:300]))
                results[key] = value.replace(str(root), "<work>")
            if results.keys() != expected.keys():
                raise AssertionError(results.keys())
            return [results[key] for key in sorted(results)]

        if warm:
            await asyncio.wait_for(run(), 6)
        else:
            await measure(guard, label, 1, len(expected), run)

    try:
        with ExitStack() as stack:
            for owner in (harness, agent):
                stack.enter_context(patch.object(owner, "resolve_executor_config_for_session", model))
            stack.enter_context(patch.object(harness, "warm_llm_connections_if_stale", lambda: False))
            stack.enter_context(patch.object(agent, "setup_logging", lambda *a, **kw: None))
            stack.enter_context(patch.object(agent, "schedule_session_title_generation", lambda *a: False))
            stack.enter_context(patch.object(agent, "machine_network_available", lambda: True))
            await turn(True)
            await asyncio.sleep(.15)
            guard = Guard()
            await turn(False)
    finally:
        server.close()
        await server.wait_closed()
        for writer in tuple(endpoint.connections):
            writer.close()
        await asyncio.to_thread(shutdown_runs, wait=True)
        await asyncio.to_thread(shutdown_request_executor, wait=True)
        harness.executor_http_client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("local", "ladder", "lookup", "journal", "desktop", "short", "shell"),
                        required=True)
    args = parser.parse_args()
    Guard().check()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        isolate(root)
        os.environ.update(NO_PROXY="*", OPENAI_HEDGE_MAX_ATTEMPTS="0", OPENAI_TOTAL_REQUEST_BUDGET="1",
                          OPENAI_ERROR_MAX_RETRIES="1", LLM_CANDIDATE_RETRY_ATTEMPTS="0",
                          MYAGENT_TOOL_SEARCH="off", MYAGENT_ASYNC_MODEL_IO="1", MYAGENT_SHARED_RUN_LOOPS="1")
        work = Path(os.environ["WORK_DIR"])
        if args.case == "shell":
            asyncio.run(shell_bench(work))
        elif args.case == "lookup":
            asyncio.run(lookup_bench(work))
        elif args.case == "journal":
            asyncio.run(journal_bench(work))
        elif args.case in {"desktop", "short"}:
            for template in (Path(__file__).resolve().parents[2] / "app").glob("*.md"):
                shutil.copyfile(template, root / "app" / template.name)
            asyncio.run(desktop_bench(work, args.case))
        else:
            asyncio.run(local_bench(work, args.case == "ladder"))


if __name__ == "__main__":
    main()
