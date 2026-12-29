"""The IM step boundary must follow text commit without delaying early tools."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("mode", ["text_before_tool", "tool_before_text", "tool_only"])
def test_im_tool_step_commit_after_early_tool_and_before_result(tmp_path, mode):
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(tmp_path), mode],
                            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, timeout=40)
    assert result.returncode == 0, result.stdout[-5000:]
    assert "ordered IM step boundary passed" in result.stdout


def scenario(scratch: Path, mode: str):
    import asyncio
    from contextlib import ExitStack
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from unittest.mock import patch

    os.environ.update({"MYAGENT_DOTENV_OVERRIDE": "0", "WORK_DIR": str(scratch),
                       "MYAGENT_SECURITY_HOME": str(scratch / "security"), "MCP_ENABLED": "false",
                       "MYAGENT_UI_CLOSED_NOTIFY": "0", "MYAGENT_TOOL_SEARCH": "off"})
    sys.path.insert(0, str(ROOT / "app"))
    import agent_loop as agent
    import agent_harness as harness
    from openai import OpenAI

    observed_pending = threading.Event()
    handler_errors = []
    requests = []
    sample = scratch / "fixture.txt"
    sample.write_text("local test fixture\n", encoding="utf-8")
    text = "I will check the local fixture."

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_POST(self):
            try:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(payload)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()

                def send(delta, finish=None):
                    frame = ("data: " + json.dumps({"id": "fixture", "object": "chat.completion.chunk", "created": 1,
                        "model": "local-model", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}) + "\n\n").encode()
                    self.wfile.write(f"{len(frame):x}\r\n".encode() + frame + b"\r\n")
                    self.wfile.flush()

                if len(requests) == 1:
                    if mode == "text_before_tool":
                        send({"content": text})
                    send({"tool_calls": [{"index": 0, "id": "read-once", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": str(sample)})}}]})
                    # Keep the model stream open until the actual host has
                    # published an early tool preview. No timing assumptions.
                    assert observed_pending.wait(8), "early tool waited for model completion"
                    if mode == "tool_before_text":
                        send({"content": text})
                    send({}, "tool_calls")
                else:
                    assert len(requests) == 2
                    rows = [m for m in payload["messages"] if m["role"] == "tool"]
                    assert len(rows) == 1 and "local test fixture" in str(rows[0])
                    send({"content": "Done."})
                    send({}, "stop")
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except Exception as exc:
                handler_errors.append(repr(exc))
                self.close_connection = True

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    http = harness.RequestResponseLogger(trust_env=False, timeout=15)
    client = OpenAI(api_key="local-test", base_url=f"http://127.0.0.1:{server.server_port}/v1", http_client=http, max_retries=0)
    sid, *_ = harness.session_manager.get_or_create_session(work_dir=str(scratch))
    events = []

    async def collect():
        async for event in agent.astream_events("Check the local fixture.", session_id=sid, run_source="im"):
            events.append(event)
            if event.get("type") == "tool_pending" and event.get("tool_call_id") == "read-once":
                observed_pending.set()

    try:
        config = lambda _sid: (client, "local-model", 1024, 1_000_000)
        with ExitStack() as patches:
            for module in (agent, harness):
                patches.enter_context(patch.object(module, "resolve_executor_config_for_session", config))
                patches.enter_context(patch.object(module, "executor_http_client", http))
            patches.enter_context(patch.object(agent, "EXECUTOR_STREAM", True))
            asyncio.run(asyncio.wait_for(collect(), 20))
        assert not handler_errors, handler_errors
        assert len(requests) == 2
        names = [event.get("type") for event in events]
        markers = [event for event in events if event.get("type") == "llm_tool_step_committed"]
        assert len(markers) == 1, names
        marker = markers[0]
        assert marker["has_text"] is (mode != "tool_only")
        assert marker["ephemeral"] is True
        assert names.index("tool_pending") < names.index("llm_tool_step_committed") < names.index("tool_call"), names
        if mode != "tool_only":
            assert names.index("llm_response") < names.index("llm_tool_step_committed"), names
        assert any(e.get("type") == "final" and e.get("content") == "Done." for e in events)
        print("ordered IM step boundary passed")
    finally:
        observed_pending.set()
        server.shutdown()
        server.server_close()
        client.close()


if __name__ == "__main__":
    scenario(Path(sys.argv[1]), sys.argv[2])
