"""Count synchronous work in a single loopback desktop/IM eight-read turn.

Profiling perturbs timing. Only use the call counts, not the turn's durations.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import sys
import threading
from unittest.mock import patch

if __package__:
    from . import benchmark_model_concurrency as benchmark
else:
    import benchmark_model_concurrency as benchmark


TARGETS = {
    "authorize_tool": "security/runtime.py",
    "_session_tempoutput_dirs": "security/runtime.py",
    "get_authorized_dirs_for_session": "session_authorized_dirs.py",
    "_connect": "security/store.py",
    "_load_metadata": "agent_harness.py",
    "_resolve_session_path": "agent_harness.py",
    "_resolve_session_path_uncached": "agent_harness.py",
    "_prepare_hook_dispatch": "agent_extensions.py",
    "get_plugin_manager": "plugins/manager.py",
    "_early_tool_call_from_acc": "agent_loop.py",
    "_maybe_start_closed_tool_call": "agent_loop.py",
    "record": "runtime_v2/execution_journal.py",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entry", choices=("desktop", "im"))
    entry = parser.parse_args().entry
    pipeline = benchmark.pipeline
    counts = []
    local = threading.local()

    def count(frame, event, arg):
        if event != "call":
            return
        code = frame.f_code
        target = TARGETS.get(code.co_name)
        if target and code.co_filename.replace("\\", "/").endswith("/app/" + target):
            if not hasattr(local, "calls"):
                local.calls = Counter()
                counts.append(local.calls)
            local.calls[code.co_name] += 1

    async def instrument(*args):
        previous, workers = sys.getprofile(), threading.getprofile()
        threading.setprofile(count)
        sys.setprofile(count)
        try:
            await pipeline(*args)
        finally:
            sys.setprofile(previous)
            threading.setprofile(workers)

    argv = [sys.argv[0], "--full", "--entry", entry, "--sessions", "1", "--reads", "8"]
    with patch.object(benchmark, "pipeline", instrument), patch.object(sys, "argv", argv):
        benchmark.main()
    print(json.dumps(dict(entry=entry, counts=sum(counts, Counter()))))


if __name__ == "__main__":
    main()
