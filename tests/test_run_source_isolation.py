from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def _patch_minimal_agent_loop(monkeypatch, tmp_path, *, fake_run_react):
    import agent_loop

    class _SessionManager:
        sessions_dir = tmp_path

        def clear_interrupt(self, *args, **kwargs):
            pass

        def append_ui_event(self, *args, **kwargs):
            pass

        def _load_metadata(self, session_id):
            return {"name": "existing"}

        def set_session_name(self, *args, **kwargs):
            pass

        def mark_session_unread_result(self, *args, **kwargs):
            pass

        def clear_session_unread_result(self, *args, **kwargs):
            pass

        def can_continue_after_subagents(self, *args, **kwargs):
            return True

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_load_key_context_for_run", lambda session_id: "")
    monkeypatch.setattr(agent_loop, "_load_model_history_dicts_v2_primary", lambda session_id, reconcile_legacy=True: [])
    monkeypatch.setattr(agent_loop, "_load_work_history_dicts_for_run", lambda session_id: [])
    monkeypatch.setattr(agent_loop.session_plan_store, "sync_session_from_key_context", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_runtime_v2_append_model_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_state", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_persist_session_messages_with_model_replace", lambda *args, **kwargs: None)
    monkeypatch.setattr(agent_loop, "_run_react_node_off_loop", fake_run_react)
    return agent_loop


def test_im_images_survive_commit_but_not_event_serialization(monkeypatch, tmp_path):
    from PIL import Image
    from agent_openai import messages_to_openai_params
    from runtime_v2.event_log import SessionEventLog

    path = tmp_path / "new folder" / "shot.png"
    path.parent.mkdir()
    Image.new("RGB", (42, 42)).save(path)
    prompt = f"引用\\n本地文件路径：{path}\\n@助手 看图"
    sid = "s-im-images"
    requests = []

    async def fake_run_react(state, emit):
        requests.append(messages_to_openai_params(state["llm_history"]))
        assert agent.enqueue_session_steer(sid, prompt, mode="append", source="im")["ok"]
        assert await agent._consume_steer_messages(state, emit, modes={"append"})
        requests.append(messages_to_openai_params(state["llm_history"]))
        return {**state, "final_response": "已收到"}

    agent = _patch_minimal_agent_loop(monkeypatch, tmp_path, fake_run_react=fake_run_react)
    monkeypatch.setattr(agent, "WORK_DIR", tmp_path)
    monkeypatch.setenv("IM_INLINE_IMAGES", "on")

    async def collect():
        return [ev async for ev in agent.astream_events(
            prompt, session_id=sid, run_id="im-1", run_source="im", ui_user_content=prompt)]

    streamed = asyncio.run(collect())
    assert len(requests) == 2, streamed
    for index, request in enumerate(requests, 1):
        assert str(request).count("data:image/png;base64,") == index
        assert "shot.png" not in str(request)
    events = SessionEventLog(tmp_path).read_all(sid)
    assert len([e for e in events if e.type == "user_turn_committed"]) == 2
    assert "base64" not in str(events) and "shot.png" not in str(events)
    assert not list(tmp_path.rglob("image.*"))


def test_desktop_run_with_mid_turn_steer_preserves_source_across_bus_log_and_stop_hook(monkeypatch, tmp_path):
    import agent_extensions
    import agent_loop
    from hooks.models import HookDispatchResult
    from runtime_v2.event_log import SessionEventLog
    from session_event_bus import add_event_listener, remove_event_listener

    sid = "s-desktop-steer-source"
    bus_events: list[dict] = []
    hook_calls: list[tuple[str, dict]] = []

    async def fake_dispatch_hook(event, payload, **kwargs):
        hook_calls.append((event, dict(payload)))
        return HookDispatchResult(event=event)

    async def fake_run_react(state, emit):
        out = dict(state)
        enq = agent_loop.enqueue_session_steer(
            sid,
            "请先给我方案",
            client_id="cli-steer-1",
            mode="append",
            source="desktop",
        )
        assert enq["ok"]
        consumed = await agent_loop._consume_steer_messages(out, emit, modes={"append"})
        assert consumed is True
        out["final_response"] = "桌面端方案正文"
        return out

    _patch_minimal_agent_loop(monkeypatch, tmp_path, fake_run_react=fake_run_react)
    monkeypatch.setattr(agent_extensions, "dispatch_hook", fake_dispatch_hook)

    def _on_bus(event_sid: str, event: dict):
        if event_sid == sid:
            bus_events.append(dict(event))

    add_event_listener(_on_bus)
    try:
        async def collect():
            return [
                ev
                async for ev in agent_loop.astream_events(
                    "我想让这两个工具开放出来",
                    session_id=sid,
                    run_id="run-desktop-1",
                    run_source="desktop",
                )
            ]

        streamed = asyncio.run(collect())
    finally:
        remove_event_listener(_on_bus)

    # 1) Live bus and streamed events carry explicit source="desktop" even after mid-turn steer
    finals = [ev for ev in bus_events if ev.get("type") == "final"]
    assert finals and all(ev.get("source") == "desktop" for ev in finals)
    assert any(ev.get("type") == "run_finished" and ev.get("source") == "desktop" for ev in streamed)

    # 2) Durable events.jsonl records authoritative source on run_started, initial user turn, final, and run_finished
    events = SessionEventLog(tmp_path).read_all(sid)
    run_started = [e for e in events if e.type == "run_started"]
    assert len(run_started) == 1
    assert run_started[0].payload.get("source") == "desktop"

    user_turns = [e for e in events if e.type == "user_turn_committed"]
    assert len(user_turns) == 2
    assert user_turns[0].payload.get("ui_type") == "user"
    assert user_turns[0].payload.get("source") == "desktop"
    assert user_turns[1].payload.get("ui_type") == "user_steer"
    assert user_turns[1].payload.get("steer_source") == "desktop"

    final_commits = [e for e in events if e.type == "assistant_final_committed"]
    assert len(final_commits) == 1
    assert final_commits[0].payload.get("source") == "desktop"

    run_finished = [e for e in events if e.type == "run_finished"]
    assert len(run_finished) == 1
    assert run_finished[0].payload.get("source") == "desktop"

    # 3) Stop hook receives explicit source / run_source directly
    stop_hooks = [payload for name, payload in hook_calls if name == "Stop"]
    assert stop_hooks
    assert stop_hooks[-1].get("source") == "desktop"
    assert stop_hooks[-1].get("run_source") == "desktop"


def test_continuation_inherits_chat_run_source_and_respects_explicit_override(monkeypatch, tmp_path):
    from agent_goal import GoalManager
    from runtime_v2.event_log import SessionEventLog

    # The source-only fixture has no goal snapshot repository.
    monkeypatch.setattr(GoalManager, "get", lambda self, session_id: None)

    async def fake_run_react(state, emit):
        out = dict(state)
        out["final_response"] = "continued"
        return out

    agent_loop = _patch_minimal_agent_loop(monkeypatch, tmp_path, fake_run_react=fake_run_react)
    monkeypatch.setattr(
        agent_loop,
        "_load_runtime_v2_model_history_dicts",
        lambda session_id: [{"type": "human", "content": "hi"}],
    )

    # Case A: Desktop chat turn + steer -> subagent/recovery continuation inherits "desktop"
    sid_desk = "s-cont-desktop"
    async def run_desktop_and_continue():
        async for _ in agent_loop.astream_events("私聊问题", session_id=sid_desk, run_source="desktop"):
            pass
        return [
            ev
            async for ev in agent_loop.astream_events_continuation(
                sid_desk,
                require_pending_subagents=False,
                continuation_source="subagent",
            )
        ]

    desk_cont_events = asyncio.run(run_desktop_and_continue())
    desk_finals = [ev for ev in desk_cont_events if ev.get("type") == "final"]
    assert desk_finals and desk_finals[-1].get("source") == "desktop"

    # Case B: Explicit override (e.g. automation continuation) overrides desktop inheritance
    async def run_automation_override():
        return [
            ev
            async for ev in agent_loop.astream_events_continuation(
                sid_desk,
                require_pending_subagents=False,
                continuation_source="session-control",
                run_source="automation",
            )
        ]

    auto_cont_events = asyncio.run(run_automation_override())
    auto_finals = [ev for ev in auto_cont_events if ev.get("type") == "final"]
    assert auto_finals and auto_finals[-1].get("source") == "automation"

    # Case C: IM chat turn -> recovery continuation inherits "im"
    sid_im = "s-cont-im"
    async def run_im_and_continue():
        async for _ in agent_loop.astream_events("飞书问题", session_id=sid_im, run_source="im"):
            pass
        return [
            ev
            async for ev in agent_loop.astream_events_continuation(
                sid_im,
                require_pending_subagents=False,
                continuation_source="recovery",
            )
        ]

    im_cont_events = asyncio.run(run_im_and_continue())
    im_finals = [ev for ev in im_cont_events if ev.get("type") == "final"]
    assert im_finals and im_finals[-1].get("source") == "im"
    im_started = [e for e in SessionEventLog(tmp_path).read_all(sid_im) if e.type == "run_started"]
    assert im_started[-1].payload.get("mode") == "continuation"
    assert im_started[-1].payload.get("source") == "im"


def test_after_turn_queued_desktop_followup_switches_run_source_away_from_im(monkeypatch, tmp_path):
    from runtime_v2.event_log import SessionEventLog

    async def fake_run_react(state, emit):
        return dict(state)

    agent_loop = _patch_minimal_agent_loop(monkeypatch, tmp_path, fake_run_react=fake_run_react)
    sid = "s-queued-followup-switch"

    queued = agent_loop.sync_session_followup_queue(
        sid,
        [{
            "content": "桌面端排队的下一轮私聊",
            "ui_content": "桌面端排队的下一轮私聊",
            "client_id": "desk-q-1",
            "mode": "append",
            "source": "desktop",
        }],
    )
    assert queued["ok"]

    state = {
        "session_id": sid,
        "_runtime_v2_run_id": "run-im-1",
        "_run_source": "im",
        "work_messages": [],
        "llm_history": [],
        "dialogue": [],
        "stream_events": [],
    }

    consumed = asyncio.run(agent_loop._consume_steer_messages(state, emit=None, after_turn=True))
    assert consumed is True
    assert state["_run_source"] == "desktop"
    assert agent_loop._latest_chat_run_source(sid) == "desktop"

    turns = [e for e in SessionEventLog(tmp_path).read_all(sid) if e.type == "user_turn_committed"]
    assert len(turns) == 1
    assert turns[0].payload.get("ui_type") == "user"
    assert turns[0].payload.get("source") == "desktop"


def test_control_service_resolve_run_source():
    from session_control.service import SessionControlService

    assert SessionControlService._resolve_run_source(
        {"method": "session.send"},
        {"_run_source": "im", "_principal": {"id": "other"}},
    ) == "im"
    assert SessionControlService._resolve_run_source(
        {"method": "session.send"},
        {"_automation_id": "auto-1", "_principal": {"id": "admin"}},
    ) == "automation"
    assert SessionControlService._resolve_run_source(
        {"method": "session.continue"},
        {"_automation_id": "auto-1", "_principal": {"id": "admin"}},
    ) == "automation"
    assert SessionControlService._resolve_run_source(
        {"method": "session.send"},
        {"_principal": {"id": "sugar:ou_123"}},
    ) == "im"
    assert SessionControlService._resolve_run_source(
        {"method": "session.send"},
        {"_source": {"id": "sugar-assistant"}, "_principal": {"id": "device-1"}},
    ) == "im"
    assert SessionControlService._resolve_run_source(
        {"method": "session.send"},
        {"_principal": {"id": "cli-user"}},
    ) == "control"
    assert SessionControlService._resolve_run_source(
        {"method": "session.continue"},
        {"_continuation_source": "subagent-results", "_principal": {"id": "admin"}},
    ) == ""


def test_desktop_turn_im_source_guidance_is_scoped_to_im_sessions_and_desktop_sources():
    import agent_loop

    # 1) IM-origin / sugar-created / legacy IM-prompt sessions receive desktop guidance on desktop & webui turns
    im_metas = [
        {"origin": "sugar-assistant:qq"},
        {"origin": "sugar-assistant"},
        {"origin": "feishu-transport"},
        {"created_by": "sugar:sugar-assistant:owner"},
        {"system_context": "[当前对话身份]\n通道：QQ｜私聊"},
        {"system_context": "[应用：QQ] 当前对话在 QQ 内进行。"},
    ]
    for meta in im_metas:
        for src in ("desktop", "webui"):
            guidance = agent_loop._desktop_turn_im_source_guidance({"_run_source": src}, meta)
            assert "[当前轮次来源：本机桌面端]" in guidance
            assert "sugar_send_file" in guidance
            assert "sugar_notify" in guidance

    # 2) IM / automation / empty sources never receive desktop guidance even on IM-bound sessions
    for src in ("im", "automation", "schedule", ""):
        assert agent_loop._desktop_turn_im_source_guidance(
            {"_run_source": src},
            {"origin": "sugar-assistant:qq", "created_by": "sugar:sugar-assistant:owner"},
        ) == ""

    # 3) Ordinary desktop sessions (not IM-associated) never receive the IM desktop guidance
    assert agent_loop._desktop_turn_im_source_guidance(
        {"_run_source": "desktop"},
        {"name": "普通桌面会话", "origin": "", "created_by": "local"},
    ) == ""


def test_desktop_turn_im_guidance_injected_into_llm_request_without_polluting_history(monkeypatch, tmp_path):
    import agent_loop
    from agent_harness import UserMessage

    class _CapturedRequest(Exception):
        def __init__(self, messages):
            self.messages = list(messages)

    active_meta: dict = {}

    class _SessionManager:
        sessions_dir = tmp_path

        def _load_metadata(self, session_id):
            return dict(active_meta)

        def is_interrupt_requested(self, *args, **kwargs):
            return False

        def claim_pending_subagent_notifications(self, *args, **kwargs):
            return []

        def resolve_pending_subagent_claim(self, *args, **kwargs):
            pass

    class _EmptyRegistry:
        disclosure = None

        def definitions(self):
            return []

        def descriptors(self):
            return []

    monkeypatch.setattr(agent_loop, "session_manager", _SessionManager())
    monkeypatch.setattr(agent_loop, "_state_run_has_write_fence", lambda state: True)
    monkeypatch.setattr(agent_loop, "_await_context_policy_idle_for_session", lambda state, emit: asyncio.sleep(0))
    monkeypatch.setattr(agent_loop, "_prepare_react_iteration", lambda state, emit, fn: asyncio.sleep(0, result=(None, False)))
    monkeypatch.setattr(agent_loop, "_inject_plugin_context_step", lambda *args, **kwargs: asyncio.sleep(0))
    monkeypatch.setattr(agent_loop, "_build_static_segments_for_session", lambda sid, meta, lang: ("Base system",))
    monkeypatch.setattr(agent_loop, "_combined_tool_registry_revision", lambda *args, **kwargs: asyncio.sleep(0, result="rev-1"))
    monkeypatch.setattr(agent_loop, "build_combined_tool_registry_for_session", lambda *args, **kwargs: asyncio.sleep(0, result=_EmptyRegistry()))
    monkeypatch.setattr(agent_loop, "executor_runtime_snapshot_for_session", lambda *args, **kwargs: {"context_window": 128000})

    def _capture_outgoing(session_id, llm_messages, **kwargs):
        raise _CapturedRequest(llm_messages)

    monkeypatch.setattr(agent_loop, "estimate_full_input_tokens_for_messages", _capture_outgoing)

    def _capture_for(run_source: str, meta: dict):
        active_meta.clear()
        active_meta.update(meta)
        state = {
            "session_id": f"ee52b82e-test-{run_source}-{meta.get('origin') or 'plain'}",
            "user_input": "图呢",
            "work_messages": [UserMessage(content="图呢")],
            "llm_history": [UserMessage(content="图呢")],
            "dialogue": [],
            "final_response": "",
            "stream_events": [],
            "llm_calls": [],
            "key_context": "",
            "_runtime_v2_run_id": f"run-{run_source}",
            "_run_source": run_source,
            "_prompt_language": "zh-CN",
        }
        try:
            asyncio.run(agent_loop.react_node(state, emit=lambda _ev: None))
        except _CapturedRequest as cap:
            return cap.messages, state["llm_history"]
        raise AssertionError("react_node did not reach outgoing LLM request assembly")

    im_meta = {
        "name": "QQ私聊-小Sugar-Mac→机主",
        "origin": "sugar-assistant:qq",
        "created_by": "sugar:sugar-assistant:owner",
        "work_dir": str(tmp_path),
    }
    plain_meta = {
        "name": "普通桌面会话",
        "origin": "",
        "created_by": "local",
        "work_dir": str(tmp_path),
    }

    desk_im_msgs, desk_history = _capture_for("desktop", im_meta)
    im_im_msgs, _ = _capture_for("im", im_meta)
    desk_plain_msgs, _ = _capture_for("desktop", plain_meta)

    desk_im_sys = "\n".join(str(m.content) for m in desk_im_msgs if type(m).__name__ == "SystemMessage")
    im_im_sys = "\n".join(str(m.content) for m in im_im_msgs if type(m).__name__ == "SystemMessage")
    desk_plain_sys = "\n".join(str(m.content) for m in desk_plain_msgs if type(m).__name__ == "SystemMessage")

    assert "[当前轮次来源：本机桌面端]" in desk_im_sys
    assert "sugar_send_file" in desk_im_sys
    assert "[当前轮次来源：本机桌面端]" not in im_im_sys
    assert "[当前轮次来源：本机桌面端]" not in desk_plain_sys
    assert all("[当前轮次来源：本机桌面端]" not in str(getattr(m, "content", "")) for m in desk_history)
