import asyncio
import inspect
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_interrupt_checkpoint_precedes_abort_and_tool_visibility():
    import agent_loop
    import webui

    react_source = inspect.getsource(agent_loop._react_node_once)
    # 流式消费循环的首个中断检查：2026-09-30 起由节流轮询的 _StreamSteerPoller 承担；
    # 切片保留"检查块内"的语义（到块尾 break 为止），abort 事件在 checkpoint 处才发送。
    stream_detection = react_source.split("if stream_steer_poller.requested():", 1)[1].split(
        "break", 1
    )[0]
    assert "_emit_steer_abort_event" not in stream_detection

    interrupted = react_source.split("if steer_interrupted_this_call:", 1)[1].split(
        "if stream_error is not None:", 1
    )[0]
    assert interrupted.index("_persist_state_with_model_append") < interrupted.index(
        "_emit_steer_abort_event"
    )
    assert interrupted.index("_emit_tool_call_sse") < interrupted.index(
        "_emit_steer_abort_event"
    )

    steer_endpoint = inspect.getsource(webui.post_session_steer)
    assert '"cleanup_scope": "none"' in steer_endpoint
    assert '"checkpoint_ok": False' in steer_endpoint


def test_tool_result_is_persisted_before_publication(monkeypatch):
    import agent_loop

    order = []

    async def persist(manager, sid, event, **kwargs):
        return event

    async def publish(sid, event):
        order.append("publish")

    async def deliver(event):
        order.append("deliver")

    monkeypatch.setattr(agent_loop, "session_manager", SimpleNamespace(
        append_ui_event=lambda sid, event: order.append("persist")))
    monkeypatch.setattr(agent_loop, "persist_execution_event", persist)
    monkeypatch.setattr(agent_loop, "publish_session_event", publish)
    monkeypatch.setattr(agent_loop, "should_persist_ui_event", lambda event: True)
    emit = agent_loop._build_stream_event_emitter(
        get_state=lambda: {}, session_id="tool", run_id="run", mode="chat",
        runtime_lifecycle=SimpleNamespace(allows_stream_event=lambda kind: True),
        queue=SimpleNamespace(put=deliver), is_consumer_attached=lambda: True,
        process_timing=SimpleNamespace(annotate=lambda ev: None),
    )
    asyncio.run(emit({"type": "tool_call", "tool_call_id": "one"}))
    assert order == ["persist", "publish", "deliver"]


def test_interrupt_stream_frontend_runtime():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for frontend runtime checks")
    result = subprocess.run(
        [node, str(ROOT / "tests" / "js" / "interrupt_stream_runtime.cjs")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "interrupt stream runtime checks passed" in result.stdout
