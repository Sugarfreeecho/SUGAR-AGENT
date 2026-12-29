"""Run the loop's two nested stream handlers on bounded synthetic fragments.

No model, hooks or real tools. Every preflight deliberately defers execution.
"""
import ast
from collections import Counter
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional

if __package__:
    from .benchmark_session_capacity import Guard
else:
    from benchmark_session_capacity import Guard


def handlers(calls, counters):
    source = Path(__file__).resolve().parents[2] / "app" / "agent_loop.py"
    names = {"_early_tool_call_from_acc", "_maybe_start_closed_tool_call"}
    functions = [n for n in ast.walk(ast.parse(source.read_text(encoding="utf-8-sig")))
                 if isinstance(n, ast.FunctionDef) and n.name in names]
    assert len(functions) == 2

    def parse(text):
        counters["decodes"] += 1
        counters["chars"] += len(text)
        return json.loads(text)

    def check(**kw):
        calls.append(kw["arguments"])
        return None, SimpleNamespace(outcome="ask"), None

    scope = dict(globals(), early_tool_acc={}, early_tool_tasks={}, tool_search=SimpleNamespace(BRIDGE_NAMES=set()),
                 tool_registry=SimpleNamespace(resolve=lambda name: None), session_meta={}, state={"session_id": "test"},
                 session_work_root=lambda meta: None, merge_streamed_tool_name=lambda old, new: old + new,
                 _can_execute_closed_stream_tool=lambda name, descriptor: name != "switch_work_dir",
                 authorize_tool=check, DecisionOutcome=SimpleNamespace(ALLOW="allow"), json=SimpleNamespace(loads=parse))
    exec(compile(ast.Module(body=functions, type_ignores=[]), "stream-arguments", "exec"), scope)
    return scope["_maybe_start_closed_tool_call"]


def run(n, size, width):
    counters = Counter()
    calls = []
    consume = handlers(calls, counters)
    guard = Guard()
    expected = [{"path": str(i), "body": "v" * size} for i in range(n)]
    fragments = []
    for i, args in enumerate(expected):
        text = json.dumps(args)
        fragments.extend(dict(index=i, id=str(i), name_delta="" if offset else "read_file",
                              arguments_delta=text[offset:offset+width])
                         for offset in range(0, len(text), width))
    cpu, wall = time.process_time(), time.perf_counter()
    for j, delta in enumerate(fragments):
        if j % 100 == 0:
            guard.check()
        consume(delta)
    guard.check()
    assert calls == expected
    print(json.dumps(dict(n=n, size=size, width=width, calls=len(calls), **counters,
                          cpu_ms=round((time.process_time()-cpu)*1000, 3),
                          wall_ms=round((time.perf_counter()-wall)*1000, 3),
                          rss_mib=round(guard.peak/2**20, 2))))


if __name__ == "__main__":
    run(8, 32, 512)
    run(8, 4096, 128)
    run(16, 4096, 128)
