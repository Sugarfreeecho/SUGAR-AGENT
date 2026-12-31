from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _make_runtime_v2_session_env(monkeypatch, tmp_path: Path):
    import agent_loop
    from runtime_v2.event_log import SessionEventLog
    from runtime_v2.history_ops import RuntimeHistoryOps

    class _SessionManager:
        sessions_dir = tmp_path

        def _resolve_session_path(self, session_id: str) -> Path:
            path = tmp_path / session_id
            path.mkdir(parents=True, exist_ok=True)
            return path

        def clear_interrupt(self, *args, **kwargs):
            pass

        def append_ui_event(self, *args, **kwargs):
            pass

        def _load_metadata(self, session_id: str):
            return {"name": "existing"}

        def set_session_name(self, *args, **kwargs):
            pass

        def mark_session_unread_result(self, *args, **kwargs):
            pass

        def clear_session_unread_result(self, *args, **kwargs):
            pass

        def can_continue_after_subagents(self, *args, **kwargs):
            return True

    manager = _SessionManager()
    event_log = SessionEventLog(tmp_path, manager._resolve_session_path)
    history_ops = RuntimeHistoryOps(tmp_path, manager._resolve_session_path)

    monkeypatch.setattr(agent_loop, "session_manager", manager)
    monkeypatch.setattr(agent_loop, "_runtime_v2_is_primary", lambda: True)
    monkeypatch.setattr(agent_loop, "_runtime_v2_react_history_ops", lambda: history_ops)
    agent_loop._STEER_QUEUES.clear()
    agent_loop._STEER_QUEUE_SIGNATURES.clear()
    return agent_loop, event_log, manager


@pytest.mark.parametrize("source", ["desktop", "im", "control", "browser-use", "sugar-bili-scroll"])
@pytest.mark.parametrize("mode", ["append", "interrupt"])
def test_user_and_im_in_turn_steers_prefix_model_only_and_preserve_ui(
    monkeypatch, tmp_path, source, mode
):
    from runtime_v2.ui_projection import RuntimeUiProjection

    agent_loop, event_log, manager = _make_runtime_v2_session_env(monkeypatch, tmp_path)
    sid = f"s-tag-{source}-{mode}"
    enq = agent_loop.enqueue_session_steer(
        sid,
        "改用简短结论",
        client_id=f"cid-{source}-{mode}",
        ui_content="改用简短结论",
        mode=mode,
        source=source,
    )
    assert enq["ok"] is True

    emitted: list[dict] = []

    async def emit(ev):
        emitted.append(ev)

    state = {
        "session_id": sid,
        "_runtime_v2_run_id": "run-1",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    consumed = asyncio.run(agent_loop._consume_steer_messages(state, emit=emit, modes={mode}))
    assert consumed is True

    # Model-facing messages receive "[补充] " prefix.
    assert state["llm_history"][-1].content == "[补充] 改用简短结论"
    assert state["work_messages"][-1].content == "[补充] 改用简短结论"

    # Live SSE user_steer event keeps the original UI text.
    assert emitted[-1]["type"] == "user_steer"
    assert emitted[-1]["content"] == "改用简短结论"

    # Durable commit stores tagged model content and clean ui_content.
    committed = [ev for ev in event_log.read_all(sid) if ev.type == "user_turn_committed"]
    assert len(committed) == 1
    assert committed[0].payload["ui_type"] == "user_steer"
    assert committed[0].payload["content"] == "[补充] 改用简短结论"
    assert committed[0].payload["ui_content"] == "改用简短结论"

    # UI projection renders clean text without "[补充] ".
    projected = RuntimeUiProjection(tmp_path, manager._resolve_session_path).read_ui_events(sid)
    steer_rows = [row for row in projected if row.get("type") == "user_steer"]
    assert len(steer_rows) == 1
    assert steer_rows[0]["content"] == "改用简短结论"


def test_after_turn_queued_followup_is_not_tagged_unless_promoted_to_steer(monkeypatch, tmp_path):
    import webui
    from starlette.requests import Request

    agent_loop, _, _ = _make_runtime_v2_session_env(monkeypatch, tmp_path)
    monkeypatch.setattr(webui, "WORK_DIR", tmp_path)
    monkeypatch.setattr(webui, "_is_session_stream_active", lambda sid: True)
    monkeypatch.setattr(webui, "enqueue_session_steer", agent_loop.enqueue_session_steer)
    monkeypatch.setattr(webui, "get_session_steer", agent_loop.get_session_steer)
    monkeypatch.setattr(webui, "transition_session_steer", agent_loop.transition_session_steer)
    monkeypatch.setattr(webui, "abort_session_steer_run", lambda *args, **kwargs: True)
    monkeypatch.setattr(webui, "_is_subagent_execution_active", lambda sid: False)

    # 1) Queued turn consumed at turn boundary (after_turn=True) is NOT a steer and NOT tagged.
    sid_queued = "s-queued-turn"
    agent_loop.sync_session_followup_queue(
        sid_queued,
        [{
            "client_id": "q-1",
            "content": "下一轮正常提问",
            "ui_content": "下一轮正常提问",
            "source": "desktop",
            "mode": "append",
        }],
    )
    state_q = {
        "session_id": sid_queued,
        "_runtime_v2_run_id": "run-q",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state_q, after_turn=True)) is True
    assert state_q["llm_history"][-1].content == "下一轮正常提问"
    assert state_q["stream_events"][-1]["type"] == "user"
    assert state_q["stream_events"][-1]["content"] == "下一轮正常提问"

    # 2) Queued turn promoted mid-turn via /steer becomes an in-turn steer and gets "[补充] ".
    sid_promoted = "s-promoted-steer"
    agent_loop.sync_session_followup_queue(
        sid_promoted,
        [{
            "client_id": "p-1",
            "content": "立即插话内容",
            "ui_content": "立即插话内容",
            "mode": "append",
        }],
    )
    body = {"message": "立即插话内容", "client_id": "p-1", "mode": "append"}

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode("utf-8"), "more_body": False}

    req = Request(
        {"type": "http", "method": "POST", "path": "/", "headers": [(b"host", b"127.0.0.1")], "client": ("127.0.0.1", 123)},
        receive,
    )
    resp = asyncio.run(webui.post_session_steer(sid_promoted, req))
    assert resp.status_code == 200
    promoted_item = json.loads(resp.body)["item"]
    assert promoted_item["after_turn"] is False
    assert promoted_item["source"] == "desktop"

    state_p = {
        "session_id": sid_promoted,
        "_runtime_v2_run_id": "run-p",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state_p, modes={"append"})) is True
    assert state_p["llm_history"][-1].content == "[补充] 立即插话内容"
    assert state_p["stream_events"][-1]["type"] == "user_steer"
    assert state_p["stream_events"][-1]["content"] == "立即插话内容"


def test_parent_subagent_steer_and_model_switch_handover_are_not_tagged(monkeypatch, tmp_path):
    import agent_subagent

    agent_loop, _, _ = _make_runtime_v2_session_env(monkeypatch, tmp_path)

    class _SubagentSessionManager:
        sessions_dir = tmp_path

        def get_session_subagent_depth(self, sid):
            return 0 if sid == "parent" else 1

        def is_interrupt_requested(self, child):
            return False

        def validate_subagent_resume(self, parent, child):
            return child if parent == "parent" else None

        def _load_metadata(self, child):
            return {"model_profile_id": "profile-fast", "is_subagent": True}

        def switch_subagent_model_profile(self, child, profile_id, **kwargs):
            return {
                "switch_id": kwargs["switch_id"],
                "from_profile_id": "profile-fast",
                "to_profile_id": profile_id,
            }

        def upsert_subagent_task(self, parent, child, patch):
            pass

        def append_ui_event(self, child, event):
            pass

    monkeypatch.setattr(agent_subagent, "session_manager", _SubagentSessionManager())
    registry = agent_subagent.SubagentTaskRegistry()
    monkeypatch.setattr(agent_subagent, "subagent_registry", registry)
    assert registry.try_reserve("child-parent-steer", "run-child-1", parent_session_id="parent")
    assert registry.try_reserve("child-handover", "run-child-2", parent_session_id="parent")
    monkeypatch.setattr(agent_loop, "abort_session_steer_run", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        agent_subagent,
        "list_executor_model_profile_choices",
        lambda: [
            {"id": "profile-fast", "model": "fast-model"},
            {"id": "profile-deep", "model": "deep-model"},
        ],
    )
    monkeypatch.setattr(agent_subagent, "reset_executor_failure_state_for_session", lambda child: 1)

    # 1) Parent-to-child task(action="steer") -> source="parent_agent" -> NOT tagged.
    parent_steer_res = asyncio.run(
        agent_subagent._run_single_subagent(
            tool_args={
                "action": "steer",
                "resume": "child-parent-steer",
                "prompt": "Use the narrower implementation.",
                "steer_mode": "interrupt",
            },
            parent_session_id="parent",
        )
    )
    assert "Queued steer for running subagent child-parent-steer" in parent_steer_res
    listed_parent = agent_loop.list_session_steers("child-parent-steer")["items"]
    assert listed_parent[-1]["source"] == "parent_agent"
    assert listed_parent[-1]["target_run_id"] == "run-child-1"
    assert not agent_loop._claim_session_steers("child-parent-steer", "other-run")

    state_parent = {
        "session_id": "child-parent-steer",
        "_runtime_v2_run_id": "run-child-1",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state_parent, modes={"interrupt"})) is True
    assert state_parent["llm_history"][-1].content == "Use the narrower implementation."

    # 2) Subagent model-switch handover -> source="model_switch" -> NOT tagged.
    switch_res = asyncio.run(
        agent_subagent.switch_subagent_model_profile(
            "parent",
            "child-handover",
            "profile-deep",
            instruction="Continue from step 3.",
            requested_by="user",
        )
    )
    assert switch_res["continuation_queued"] is True
    listed_switch = agent_loop.list_session_steers("child-handover")["items"]
    assert listed_switch[-1]["source"] == "model_switch"

    state_switch = {
        "session_id": "child-handover",
        "_runtime_v2_run_id": "run-child-2",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state_switch, modes={"interrupt"})) is True
    assert str(state_switch["llm_history"][-1].content).startswith("## Runtime model switch\n")
    assert not str(state_switch["llm_history"][-1].content).startswith("[补充]")

    # 3) Legacy model-switch handover without explicit source is still excluded by client_id prefix.
    agent_loop.enqueue_session_steer(
        "child-legacy-switch",
        "## Runtime model switch\nLegacy handover.",
        client_id="model-switch-legacy-1",
        mode="interrupt",
    )
    state_legacy = {
        "session_id": "child-legacy-switch",
        "_runtime_v2_run_id": "run-child-3",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state_legacy, modes={"interrupt"})) is True
    assert state_legacy["llm_history"][-1].content == "## Runtime model switch\nLegacy handover."

    # 4) Human user directly steering a running subagent from Desktop DOES get "[补充] ".
    agent_loop.enqueue_session_steer(
        "child-human-steer",
        "顺便检查边界条件",
        client_id="human-subagent-1",
        mode="append",
        source="desktop",
    )
    state_human = {
        "session_id": "child-human-steer",
        "_runtime_v2_run_id": "run-child-4",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state_human, modes={"append"})) is True
    assert state_human["llm_history"][-1].content == "[补充] 顺便检查边界条件"


def test_followup_steer_restart_astream_events_tags_model_only(monkeypatch, tmp_path):
    agent_loop, event_log, _ = _make_runtime_v2_session_env(monkeypatch, tmp_path)
    captured_messages = []

    async def fake_run_react(state, emit):
        captured_messages.append(state["llm_history"][-1].content)
        return {**state, "final_response": "好的"}

    monkeypatch.setattr(agent_loop, "_load_key_context_for_run", lambda session_id: "")
    monkeypatch.setattr(agent_loop, "_load_model_history_dicts_v2_primary", lambda session_id, reconcile_legacy=True: [])
    monkeypatch.setattr(agent_loop, "_load_work_history_dicts_for_run", lambda session_id: [])
    monkeypatch.setattr(agent_loop.session_plan_store, "sync_session_from_key_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_append_model_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_session_messages_with_model_replace", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_run_react_node_off_loop", fake_run_react)
    monkeypatch.setattr(agent_loop, "WORK_DIR", tmp_path)

    # 1) Plain text interrupt-restart steer via astream_events(ui_user_event_type="user_steer")
    sid_text = "s-restart-text"

    async def run_text():
        return [
            ev async for ev in agent_loop.astream_events(
                "改用表格输出",
                session_id=sid_text,
                run_id="run-r1",
                ui_user_event_type="user_steer",
                ui_user_content="改用表格输出",
                user_operation_id="steer-op-1",
                run_source="desktop",
            )
        ]

    asyncio.run(run_text())
    assert captured_messages[-1] == "[补充] 改用表格输出"
    committed_text = [ev for ev in event_log.read_all(sid_text) if ev.type == "user_turn_committed"]
    assert committed_text[-1].payload["content"] == "[补充] 改用表格输出"
    assert committed_text[-1].payload["ui_content"] == "改用表格输出"

    # 2) Multimodal interrupt-restart steer via astream_events(ui_user_event_type="user_steer")
    sid_mm = "s-restart-mm"
    note_file = tmp_path / "spec.txt"
    note_file.write_text("hello", encoding="utf-8")
    raw_blocks = [
        {"type": "text", "text": "顺便参考这个文件"},
        {"type": "local_file", "local_file": {"path": str(note_file), "name": "spec.txt"}},
    ]

    async def run_mm():
        return [
            ev async for ev in agent_loop.astream_events(
                "顺便参考这个文件",
                session_id=sid_mm,
                run_id="run-r2",
                ui_user_event_type="user_steer",
                ui_user_content="顺便参考这个文件",
                user_content=raw_blocks,
                user_operation_id="steer-op-2",
                run_source="desktop",
            )
        ]

    asyncio.run(run_mm())
    assert captured_messages[-1][0] == {"type": "text", "text": "[补充] 顺便参考这个文件"}
    assert captured_messages[-1][1]["type"] == "local_file"
    # Caller's list/dict is not mutated.
    assert raw_blocks[0]["text"] == "顺便参考这个文件"
    committed_mm = [ev for ev in event_log.read_all(sid_mm) if ev.type == "user_turn_committed"]
    assert committed_mm[-1].payload["ui_content"] == "顺便参考这个文件"

    # 3) Ordinary user turn via astream_events(ui_user_event_type="user") is NOT tagged.
    sid_normal = "s-normal-user"

    async def run_normal():
        return [
            ev async for ev in agent_loop.astream_events(
                "正常首轮消息",
                session_id=sid_normal,
                run_id="run-r3",
                ui_user_event_type="user",
                ui_user_content="正常首轮消息",
                run_source="desktop",
            )
        ]

    asyncio.run(run_normal())
    assert captured_messages[-1] == "正常首轮消息"


def test_multimodal_im_inline_image_and_prefix_idempotency(monkeypatch, tmp_path):
    from PIL import Image
    from agent_openai import messages_to_openai_params
    from attachments.im import InlineImage

    agent_loop, _, _ = _make_runtime_v2_session_env(monkeypatch, tmp_path)
    monkeypatch.setattr(agent_loop, "WORK_DIR", tmp_path)
    monkeypatch.setenv("IM_INLINE_IMAGES", "on")

    # 1) IM steer with inline local image preserves InlineImage and prefixes text block only.
    img_path = tmp_path / "shot.png"
    Image.new("RGB", (24, 24), "red").save(img_path)
    prompt = f"本地文件路径：{img_path}\n补充这张截图"
    sid = "s-im-inline-steer"
    assert agent_loop.enqueue_session_steer(sid, prompt, mode="append", source="im")["ok"] is True

    emitted: list[dict] = []

    async def emit(ev):
        emitted.append(ev)

    state = {
        "session_id": sid,
        "_runtime_v2_run_id": "run-im",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }
    assert asyncio.run(agent_loop._consume_steer_messages(state, emit=emit, modes={"append"})) is True
    model_content = state["llm_history"][-1].content
    assert isinstance(model_content, list)
    assert model_content[0]["type"] == "text"
    assert model_content[0]["text"].startswith("[补充] ")
    assert any(isinstance(block, InlineImage) for block in model_content)

    # OpenAI request encoding emits both the "[补充] " text and inline base64 image.
    encoded = messages_to_openai_params(state["llm_history"])
    serialized = json.dumps(encoded, ensure_ascii=False)
    assert "[补充] " in serialized
    assert "data:image/png;base64," in serialized

    # Live SSE UI text stays untagged.
    assert emitted[-1]["type"] == "user_steer"
    assert not str(emitted[-1]["content"]).startswith("[补充]")

    # 2) InlineImage-only list does not mutate or corrupt InlineImage.
    inline_only = [InlineImage()]
    tagged_inline_only = agent_loop._prepend_user_steer_tag(inline_only)
    assert tagged_inline_only[0] == {"type": "text", "text": "[补充]"}
    assert isinstance(tagged_inline_only[1], InlineImage)
    assert len(inline_only) == 1

    # 3) Idempotency and non-false-positive prefix checks.
    assert agent_loop._prepend_user_steer_tag("[补充] 已有标签") == "[补充] 已有标签"
    assert agent_loop._prepend_user_steer_tag("[补充说明] 正文") == "[补充] [补充说明] 正文"
