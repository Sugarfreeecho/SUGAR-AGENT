"""Bounded, local framework measurements. Run in a fresh Python process."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time

if __package__:
    from .benchmark_session_capacity import Guard, isolate
else:
    from benchmark_session_capacity import Guard, isolate


def measure(guard, name, count, fn):
    guard.reset()
    start, wall = time.process_time(), time.monotonic()
    for i in range(count):
        fn()
        if i % 8 == 7:
            guard.check()
    cpu = time.process_time() - start
    duration = time.monotonic() - wall
    guard.check()
    print(json.dumps(dict(case=name, calls=count, cpu_ms=round(cpu * 1000, 3),
                          wall_ms=round(duration * 1000, 3), cpu_ms_per_call=round(cpu * 1000 / count, 4),
                          peak_rss_mib=round(guard.peak / 2**20, 2))))


def main():
    guard = Guard()
    with tempfile.TemporaryDirectory() as folder:
        isolate(Path(folder).resolve())
        from agent_harness import session_manager
        from plugins.manager import get_plugin_manager
        from security.runtime import authorize_tool, security_store, DecisionOutcome

        workspace = Path(os.environ["WORK_DIR"])
        workspace.mkdir(parents=True, exist_ok=True)
        sid, *_ = session_manager.get_or_create_session(work_dir=str(workspace))
        target = workspace / "note.txt"
        target.write_text("private fixture", encoding="utf-8")
        store = security_store()
        original = get_plugin_manager()

        def lookup():
            if get_plugin_manager() is not original:
                raise AssertionError("manager changed")

        def check():
            req, decision, _ = authorize_tool(
                session_id=sid, tool_name="read_file", arguments={"path": str(target)}, workspace=workspace,
            )
            if req.resource != str(target) or decision.outcome != DecisionOutcome.ALLOW:
                raise AssertionError("authorization mismatch")

        check()
        measure(guard, "authorization", 48, check)
        with sqlite3.connect(store.path) as db:
            rows = db.execute("SELECT outcome FROM audit_events WHERE session_id=?", (sid,)).fetchall()
        if rows != [("allow",)] * 49:
            raise AssertionError("unexpected security audit")
        measure(guard, "plugin_lookup", 120, lookup)


if __name__ == "__main__":
    main()
