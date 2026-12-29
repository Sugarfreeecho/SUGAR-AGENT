"""Offline microbenchmarks for title checks and retained snapshot memory.

Run with the project's Python, e.g. python -B scripts/performance/benchmark_session_cost.py
Use --cache for the 12-file tracemalloc experiment or --stages for isolated
snapshot reads and incremental projections. No HTTP listener,
model client, plugin process or installed session directory is needed.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import json
import logging
import os
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def isolate(root: Path):
    # Importing the harness creates a session index and may migrate app/.env.
    # Give it a disposable source tree with no credentials or user settings.
    app = Path(__file__).resolve().parents[2] / "app"
    for path in app.rglob("*.py"):
        target = root / "app" / path.relative_to(app)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    sys.path.insert(0, str(root / "app"))
    # This is a standalone process. Avoid inheriting live paths and model
    # settings even if launched from a configured developer shell.
    for key in list(os.environ):
        if key.upper() not in {"PATH", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "WINDIR"}:
            del os.environ[key]
    os.environ.update(
        HOME=str(root), USERPROFILE=str(root), WORK_DIR=str(root / "work"), MYAGENT_SECURITY_HOME=str(root / "security"),
        MYAGENT_DOTENV_OVERRIDE="0", MYAGENT_UI_CLOSED_NOTIFY="0", MCP_ENABLED="false", RUNTIME_VERSION="2",
    )
    logging.disable(logging.CRITICAL)


def rows(turns):
    for i in range(turns):
        yield {"type": "user_turn_committed", "payload": {"role": "user", "content": f"Original request {i}"}}
        yield {"type": "ui_event", "payload": {"type": "llm_response", "content": "reasoning " * 20}}
        yield {"type": "execution_recorded", "payload": {"execution_id": str(i), "result": "x" * 256}}
        yield {"type": "tool_finished", "payload": {"type": "tool_call", "tool": "read", "result": "工" * 128}}
        yield {"type": "assistant_final_committed", "payload": {"role": "assistant", "content": f"result {i}"}}


def median(values):
    return round(statistics.median(values), 3)


async def title_case(root, turns, count, repeats):
    import psutil
    import agent_loop as agent
    from agent_fact_commit import run_fact_commit
    from agent_harness import SessionManager
    from agent_request_executor import run_request_worker
    from runtime_v2 import SessionEventLog, RuntimeUiProjection

    manager = SessionManager(root / "sessions", root / "index.json")
    log = SessionEventLog(manager.sessions_dir)
    states = []
    process = psutil.Process()

    def check(state):
        started = time.thread_time_ns()
        if agent.schedule_session_title_generation(state):
            raise AssertionError("unexpected title request")
        return (time.thread_time_ns() - started) / 1e6

    async def turn(state):
        await run_request_worker(time.sleep, 0.02)
        return await run_fact_commit(check, state)

    # Match the desktop's per-session asyncio.run and shared request workers.
    # The coordinator samples its own loop jitter while all sessions run.
    def desktop_worker(state):
        return asyncio.run(turn(state))

    with (
        patch.object(agent, "session_manager", manager),
        patch.object(agent, "_session_workflow_is_active_for_title", lambda _: False),
        patch.object(agent, "_ensure_session_title_workers_started", side_effect=AssertionError),
        ThreadPoolExecutor(count) as pool,
    ):
        cold, checks, cpus, lags, walls = [], [], [], [], []
        for i in range(count):
            sid = str(uuid.UUID(int=i + 1))
            log.append_batch(sid, rows(turns))
            manager._save_metadata(sid, {"name": "Reviewed results"})
            states.append({"session_id": sid, "user_input": "next", "final_response": "result"})
            cold.append(check(states[-1]))
        gc.collect()
        initial_rss = peak_rss = process.memory_info().rss
        loop = asyncio.get_running_loop()
        for _ in range(repeats):
            for state in states:
                log.append_batch(state["session_id"], rows(1))
            started, cpu = loop.time(), time.process_time()
            batch = asyncio.gather(*(loop.run_in_executor(pool, desktop_worker, s) for s in states))
            while not batch.done():
                tick = loop.time()
                await asyncio.sleep(0.002)
                lags.append(max(0, loop.time() - tick - 0.002) * 1000)
                peak_rss = max(peak_rss, process.memory_info().rss)
            checks.extend(await batch)
            cpus.append(1000 * (time.process_time() - cpu))
            walls.append(1000 * (loop.time() - started))
            await asyncio.sleep(0.08)
        cached = sum(v for k, v in RuntimeUiProjection._events_cache_sizes.items() if k.startswith(str(root)))
        print(json.dumps({
            "turns": turns, "sessions": count, "batches": repeats,
            "cold_title_cpu_ms": median(cold), "title_cpu_ms": median(checks),
            "batch_cpu_ms": median(cpus), "batch_wall_ms": median(walls),
            "max_lag_ms": round(max(lags), 3), "sampled_rss_growth_mib": round((peak_rss - initial_rss) / 2**20, 3),
            "ui_events_cache_mib": round(cached / 2**20, 3),
        }), flush=True)
        for state in states:
            RuntimeUiProjection(manager.sessions_dir).invalidate_cache(state["session_id"])


def cache_case(root):
    from runtime_v2 import SnapshotStore

    store = SnapshotStore(root)
    row = {"role": "user", "content": "文" * 1024 + " emoji 🍐"}
    data = json.dumps({"last_seq": 1, "messages": [row] * 3400},
                      ensure_ascii=False, separators=(",", ":")).encode()
    for i in range(12):
        path = store.path(str(i))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    gc.collect()
    tracemalloc.start()
    for i in range(12):
        if store.read_for_update(str(i))["messages"][-1] != row:
            raise AssertionError("snapshot mismatch")
        time.sleep(0.025)
    gc.collect()
    retained, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    entries = len(store._memory_cache)
    started = time.thread_time_ns()
    store.read_for_update("0")
    print(json.dumps({"file_bytes": len(data), "entries": entries, "retained_mib": round(retained / 2**20, 3),
                      "peak_mib": round(peak / 2**20, 3), "oldest_revisit_cpu_ms": (time.thread_time_ns() - started) / 1e6}))


def stage_case(root, turns):
    import agent_extensions as extensions
    import agent_harness as harness
    import agent_subagent as subagent
    from runtime_v2 import RuntimeEvent, RuntimeProjector, SessionEventLog, SnapshotStore
    from runtime_v2.derived_cache import estimate_bytes

    def measure(name, fn, count=10):
        fn()
        samples = []
        for _ in range(count):
            start = time.process_time_ns()
            fn()
            samples.append((time.process_time_ns() - start) / 1e6)
        tracemalloc.start()
        fn()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(json.dumps({"turns": turns, "stage": name, "samples": count,
                          "cpu_ms": median(samples), "peak_kib": round(peak / 1024, 2)}), flush=True)

    manager = harness.SessionManager(root / "sessions", root / "index.json")
    sid = str(uuid.UUID(int=turns))
    log = SessionEventLog(manager.sessions_dir)
    projector = RuntimeProjector()
    store = SnapshotStore(manager.sessions_dir)
    snapshot = projector.project(log.append_batch(sid, rows(turns)))
    manager._save_metadata(sid, {"name": "Reviewed results"})
    store.stamp_event_log(sid, snapshot, log.event_path(sid))
    store.write(sid, snapshot)
    measure("view", lambda: store.read_consistent_view(sid))
    measure("copy", lambda: store.read_consistent(sid))
    measure("size_walk", lambda: estimate_bytes(snapshot), 3)
    measure("resume", lambda: manager.get_or_create_session(sid), 6)
    with patch.object(subagent, "session_manager", manager):
        measure("child", lambda: subagent._load_subagent_run_histories(sid), 6)
    registry = SimpleNamespace(tool_contract=lambda *_: {"plugin_id": "fixture"},
                               invoke=lambda *a, **kw: kw["context"]["session_state"])
    with (
        patch.object(harness, "session_manager", manager),
        patch.object(extensions, "load_plugins", return_value=SimpleNamespace(plugins=[])),
        patch.object(extensions, "get_plugin_runtime_registry", return_value=registry),
    ):
        loop = asyncio.new_event_loop()
        try:
            measure("plugin", lambda: loop.run_until_complete(
                extensions.invoke_plugin_tool("fixture", {}, session_id=sid)), 6)
        finally:
            loop.close()

    def update(kind, **payload):
        event = RuntimeEvent(snapshot["last_seq"] + 1, kind, sid, payload=payload)
        return projector.project_incremental(snapshot, event)

    measure("tokens", lambda: update("context_tokens", total=1024), 50)
    for i in range(min(50, turns)):
        snapshot = update("hook_finished", hook_id=str(i), status="ok", duration_ms=i)
        snapshot = update("approval_resolved", approval_id=str(i), args={"path": "x", "a": [1, 2]})
        snapshot = update("interaction_resolved", interaction_id=str(i), answers={"x": "text"})
    measure("tokens_mixed", lambda: update("context_tokens", total=1024), 50)
    measure("execution_mixed", lambda: update("execution_recorded", execution_id="id", status="running"), 50)
    measure("model_mixed", lambda: update("model_tool", tool_call_id="id", content="value"), 50)
    for i in range(5):
        snapshot = update("extension_state_changed", plugin_id=f"p{i}", namespace="v", revision=1,
                          value=[{"v": "sample", "n": j} for j in range(turns)])
    measure("extension_event", lambda: update("extension_event", plugin_id="p1", event_name="changed"))
    measure("extension_update", lambda: update("extension_state_changed", plugin_id="p1", namespace="v",
                                               revision=2, value={"n": 1}))


async def matrix(root, repeats):
    for turns in (2, 400):
        for count in (1, 2, 4, 6, 8):
            await title_case(root / f"case-{turns}-{count}", turns, count, repeats)
            await asyncio.sleep(0.15)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--cache", action="store_true")
    modes.add_argument("--stages", action="store_true")
    parser.add_argument("--repeats", type=int, default=5)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp).resolve()
        isolate(scratch)
        if args.cache:
            cache_case(scratch)
        elif args.stages:
            for length in (2, 400):
                stage_case(scratch / f"stage-{length}", length)
        else:
            asyncio.run(matrix(scratch, args.repeats))
