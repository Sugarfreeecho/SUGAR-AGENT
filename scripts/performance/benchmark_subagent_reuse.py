"""Sanitized task replay using the actual desktop agent loop and a scripted loopback model."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import statistics
import tempfile
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from benchmark_session_cost import isolate


def run(root):
    isolate(root)
    for template in (Path(__file__).resolve().parents[2] / "app").glob("*.md"):
        shutil.copyfile(template, root / "app" / template.name)
    os.environ.update(MYAGENT_TOOL_SEARCH="off", NO_PROXY="*", OPENAI_HEDGE_MAX_ATTEMPTS="0",
                      OPENAI_TOTAL_REQUEST_BUDGET="1", RESPONSES_WEBSOCKET_MODE="disabled")
    import agent_harness as harness
    import agent_loop as agent
    import agent_subagent as sub
    import agent_subagent_directory as directory
    import session_permissions as permissions
    from openai import OpenAI
    from runtime_v2 import RuntimeModelProjection

    manager = harness.session_manager
    assert manager.sessions_dir.resolve().is_relative_to(root)
    sequence, requests = [], []

    class Model(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload["messages"])
            step = sequence.pop(0) if sequence else "unexpected model request"
            tool_name = "task"
            if isinstance(step, tuple):
                tool_name, step = step
            message = {"role": "assistant", "content": ""}
            if isinstance(step, dict):
                message["tool_calls"] = [{"type": "function", "id": f"item-{len(requests)}", "function": {
                    "name": tool_name, "arguments": json.dumps(step, ensure_ascii=False)}}]
            else:
                message["content"] = step
            if "tool_calls" in message:
                message["tool_calls"][0]["index"] = 0
            finish = "tool_calls" if isinstance(step, dict) else "stop"
            frames = [{"id": f"turn-{len(requests)}", "model": "fixture", "created": 1,
                       "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta,
                       "finish_reason": reason}]} for delta, reason in ((message, None), ({}, finish))]
            body = b"".join(b"data: " + json.dumps(frame).encode() + b"\n\n" for frame in frames) + b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    async def replay():
        def check_prefix(original, saved):
            for i, row in enumerate(original):
                assert i < len(saved) and row == saved[i], (
                    "history changed", i, len(original), len(saved), str(row)[:300], str(saved[i:i+1])[:300])

        work = Path(os.environ["WORK_DIR"])
        parent = manager.get_or_create_session(work_dir=str(work))[0]
        permissions.set_turn_actor(parent, level="owner", subject="actor-A")
        wallet = manager.create_subagent_session(parent, "支付宝登录与账单", "generalPurpose", 1)
        for index in range(46):
            manager.create_subagent_session(parent, f"其他目标 {index}", "generalPurpose", 1)
        battery = manager.create_subagent_session(parent, "电池计划", "generalPurpose", 1)
        directory._read_entry.cache_clear()
        costs = []
        for _ in range(21):
            before = time.process_time_ns()
            listing = sub._format_subagent_status_report(parent, query="支付宝")
            costs.append(round((time.process_time_ns() - before) / 1e6, 3))
            assert wallet in listing and battery not in listing
        cache = directory._read_entry.cache_info()
        assert cache.hits == 48 * 20
        requests_by_turn = []
        hits = 0
        resumed = set()
        targets = []

        async def turn(text, steps, answer="done"):
            before = len(requests)
            sequence.extend([*steps, answer])
            expected = len(sequence)
            errors, finals = [], []
            async for event in agent.astream_events(text, session_id=parent):
                if event.get("type") in ("error", "run_failed"):
                    errors.append(str(event.get("error") or event.get("content"))[:150])
                if event.get("type") == "final":
                    finals.append(event.get("content"))
            count = len(requests) - before
            assert not errors and finals == [answer] and count == expected and not sequence, (
                text, errors, finals, count, expected, [(len(r), str(r[-1])[-160:]) for r in requests[before:]])
            requests_by_turn.append(count)
            return requests[before:]

        async def follow(cid, text, lookup=None):
            nonlocal hits
            previous = manager._load_metadata(cid).get("subagent_run_id")
            steps = [lookup] if lookup else []
            steps.extend([{"action": "resume", "resume": cid, "prompt": text}, "child output"])
            rows = await turn(text, steps)
            if lookup:
                assert rows[1][-1]["role"] == "tool" and cid in str(rows[1][-1]["content"]), str(rows[1][-1])[:220]
                hits += 1
            meta = manager._load_metadata(cid)
            targets.append(meta.get("subagent_work") == text and meta.get("subagent_run_id") != previous)
            assert meta["subagent_run_status"] == "completed" and meta["subagent_run_id"] != previous
            resumed.add(meta["subagent_run_id"])

        await follow(wallet, "扫码登录", {"action": "status", "query": "支付宝"})
        # The same actor keeps the prefix, a different actor below must not receive it.
        prefix_end = len(requests)
        await follow(wallet, "刷新二维码", {"action": "start", "description": "刷码", "prompt": "刷新二维码"})
        assert wallet in str(requests[prefix_end]) and "child output" in str(requests[prefix_end])
        for step in ("查看登录状态", "核对账单", "检查保活"):
            await follow(wallet, step)
        await follow(battery, "补充待机计划", {"action": "status", "query": "电池"})
        for i in range(8):
            await follow(battery, f"调整电池计划第{i + 2}步")
        after = manager.list_subagents_flat(parent, metadata_only=True)
        duplicates = len(after) - 48
        assert len(resumed) == 14 and not duplicates and all(targets)
        new = {"action": "start", "description": "独立的项目", "prompt": "整理新项目", "isolation": "shared"}
        write = ("write_file", {"path": "independent.md", "contents": "new report"})
        rows = await turn("新项目", [new, new, write, "independent output"])
        assert "尚未创建" in str(rows[1][-1])
        after = manager.list_subagents_flat(parent, metadata_only=True)
        independent = [c for c in after if c["meta"].get("subagent_goal") == "独立的项目"]
        assert len(after) == 49 and len(independent) == 1
        assert (work / "independent.md").read_text() == "new report", str(rows[3][-1])[:200]
        assert independent[0]["meta"]["subagent_resources"] == [{"kind": "file", "path": "independent.md"}]
        projection = RuntimeModelProjection(manager.sessions_dir, path_resolver=manager._resolve_session_path)
        original = projection.read_message_dicts(parent)
        permissions.set_turn_actor(parent, level="owner", subject="actor-B")
        different = await turn("我的任务", [{"action": "status"}], answer="only visible to B")
        foreign = sum(any(token in str(r) for token in (wallet, battery, "child output", "independent output"))
                      for r in different)
        assert not foreign
        assert "没有 subagent" in str(different[-1][-1])
        saved = projection.read_message_dicts(parent)
        check_prefix(original, saved)
        assert "only visible to B" in str(saved)
        permissions.set_turn_actor(parent, level="owner", subject="actor-A")
        returned = await turn("继续对话", [])
        assert all(text in str(returned) for text in (wallet, battery, "independent output"))
        assert "only visible to B" not in str(returned)
        check_prefix(saved, projection.read_message_dicts(parent))
        permissions.clear_turn_actor(parent)
        print(json.dumps(dict(candidate_hits=hits, candidate_checks=3, same_goal_extra_starts=duplicates,
                              distinct_followup_runs=len(resumed), independent_created=len(after) - 48,
                              wrong_merges=targets.count(False), foreign_visible=foreign,
                              loopback_requests=sum(requests_by_turn),
                              per_turn=requests_by_turn, directory_cold_cpu_ms=costs[0],
                              directory_warm_median_cpu_ms=round(statistics.median(costs[1:]), 3),
                              cached_reads=cache.hits), ensure_ascii=False))

    with ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Model))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        http = harness.RequestResponseLogger(trust_env=False, timeout=15)
        model = stack.enter_context(OpenAI(api_key="offline", base_url=f"http://127.0.0.1:{server.server_port}/v1",
                                            http_client=http, max_retries=0))
        for module in (harness, agent):
            stack.enter_context(patch.object(module, "resolve_executor_config_for_session",
                                             lambda _: (model, "fixture", 2048, 1000000)))
            stack.enter_context(patch.object(module, "executor_http_client", http))
        stack.enter_context(patch.object(harness, "warm_llm_connections_if_stale", lambda: False))
        stack.enter_context(patch.object(agent, "setup_logging", lambda *a, **kw: None))
        stack.enter_context(patch.object(agent, "EXECUTOR_STREAM", True))
        stack.enter_context(patch.object(agent, "schedule_session_title_generation", lambda *a: False))
        stack.enter_context(patch.object(sub, "list_executor_model_profile_choices", lambda: []))
        asyncio.run(replay())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        run(Path(temp).resolve())
