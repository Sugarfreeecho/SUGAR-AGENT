import asyncio
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


@pytest.fixture
def idle_session(monkeypatch, tmp_path):
    import runtime_v2
    import webui

    monkeypatch.setattr(runtime_v2, "runtime_v2_primary", lambda: True)
    monkeypatch.setattr(webui, "_runtime_v2_snapshot", lambda _sid, **kwargs: {
        "runs": {"old": {"status": "finished", "started_seq": 1, "finished_seq": 2}},
    })
    monkeypatch.setattr(webui, "is_run_live", lambda _sid: False)
    monkeypatch.setattr(webui, "_is_subagent_execution_active", lambda _sid: False)
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 0)
    monkeypatch.setattr(webui, "_session_was_manually_stopped", lambda _sid: False)
    monkeypatch.setattr(webui, "_react_recovery_workers", {})
    monkeypatch.setattr(webui, "_human_interaction_recovery_workers", {})
    monkeypatch.setattr(webui, "session_manager", SimpleNamespace(
        # The real reservation checks a physical fence. Missing the resolver
        # means unknown ownership and correctly prevents a new writer.
        _resolve_session_path=lambda sid: tmp_path / sid,
        can_continue_react_session=lambda _sid: False,
        get_interrupt_reason=lambda _sid: "",
        clear_interrupt=lambda _sid, _run_id="": None,
        is_interrupt_requested=lambda _sid, _run_id="": False,
    ))
    return webui


def _seed_start(webui, sid, age_sec, token="tok"):
    with webui._chat_start_lock:
        webui._chat_starting_by_session[sid] = (time.time() - age_sec, token)
        webui._active_chat_last_seen[sid] = time.time()
        webui._active_chat_tasks_by_session[sid] = {_AliveTask()}
        webui._active_chat_by_session[sid] = 1


def _drop(webui, sid):
    with webui._chat_start_lock:
        webui._chat_starting_by_session.pop(sid, None)
        webui._active_chat_tasks_by_session.pop(sid, None)
        webui._active_chat_by_session.pop(sid, None)
        webui._active_chat_last_seen.pop(sid, None)


class _AliveTask:
    def done(self):
        return False


class _FakeRequest:
    def __init__(self, disconnected=False):
        self._disconnected = disconnected

    async def is_disconnected(self):
        return self._disconnected


def test_is_run_live_respects_mark_run_terminal_and_run_id():
    import session_lifecycle

    sid = "liveness-unit-test"

    async def scenario():
        gate = asyncio.Event()
        task = asyncio.create_task(gate.wait())
        session_lifecycle.register_run_task(sid, task, run_id="run-1")
        try:
            assert session_lifecycle.is_run_active(sid) is True
            assert session_lifecycle.is_run_live(sid) is True
            assert session_lifecycle.is_run_live(sid, "run-1") is True
            assert session_lifecycle.is_run_live(sid, "other-run") is False

            # Durable terminal commits before the asyncio task finishes draining.
            session_lifecycle.mark_run_terminal(sid, "run-1")
            assert session_lifecycle.is_run_active(sid) is True
            assert session_lifecycle.is_run_live(sid) is False
            assert session_lifecycle.is_run_live(sid, "run-1") is False
        finally:
            gate.set()
            await task
        assert session_lifecycle.is_run_active(sid) is False
        assert session_lifecycle.is_run_live(sid) is False

    asyncio.run(scenario())


def test_residual_start_with_lingering_sse_still_reports_ready(idle_session):
    """The 2026-11-23 incident: run finished, start reservation and SSE left behind."""
    webui = idle_session
    sid = "residual-start"
    _seed_start(webui, sid, age_sec=71)
    try:
        assert webui._queued_followup_start_state(sid) == "ready"
        assert sid not in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_short_terminal_run_residual_start_is_dropped_immediately(idle_session, monkeypatch):
    """Even a <30s finished run whose token matches a terminal run must not block follow-ups."""
    webui = idle_session
    sid = "short-terminal-run"
    monkeypatch.setattr(webui, "_session_run_state_fields", lambda _sid: {"stream_active": False})
    _seed_start(webui, sid, age_sec=4, token="old")
    try:
        assert webui._queued_followup_start_state(sid) == "ready"
        assert sid not in webui._chat_starting_by_session
        assert webui._is_session_stream_active(sid) is False
    finally:
        _drop(webui, sid)


def test_fresh_unstarted_reservation_still_blocks_followup_adoption(idle_session):
    """A genuinely fresh startup reservation (not yet in durable runs) must report busy."""
    webui = idle_session
    sid = "fresh-inflight"
    _seed_start(webui, sid, age_sec=1, token="brand-new-run")
    try:
        assert webui._queued_followup_start_state(sid) == "busy"
        assert sid in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_is_session_stream_active_and_local_worker_prune_expired_start(idle_session, monkeypatch):
    """Control dispatch and local-worker guards must not stay stuck on expired start locks."""
    webui = idle_session
    sid = "dispatch-prune"
    monkeypatch.setattr(webui, "_CHAT_START_TIMEOUT_SEC", 30)
    monkeypatch.setattr(webui, "_session_run_state_fields", lambda _sid: {"stream_active": False})
    _seed_start(webui, sid, age_sec=35)
    try:
        assert webui._is_session_stream_active(sid) is False
        assert sid not in webui._chat_starting_by_session
        _seed_start(webui, sid, age_sec=35)
        assert webui._has_local_worker_activity(sid) is False
        assert sid not in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_history_rewrite_ignores_lingering_connection(idle_session):
    webui = idle_session
    sid = "history-fence"
    _seed_start(webui, sid, age_sec=240)
    try:
        assert webui._history_mutation_run_active(sid) is False
    finally:
        _drop(webui, sid)


def test_stale_start_cleanup_is_not_blocked_by_a_live_connection(idle_session, monkeypatch):
    webui = idle_session
    sid = "cleanup"
    monkeypatch.setattr(webui, "_CHAT_START_TIMEOUT_SEC", 30)
    _seed_start(webui, sid, age_sec=31)
    try:
        assert webui._cleanup_stale_active_chat() is True
        assert sid not in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_ready_admission_can_release_a_residual_start(idle_session):
    webui = idle_session
    sid = "release"
    _seed_start(webui, sid, age_sec=45)
    try:
        assert webui._clear_stale_chat_start_if_ready(sid) is True
        assert sid not in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_fresh_start_is_still_protected(idle_session):
    webui = idle_session
    sid = "fresh"
    _seed_start(webui, sid, age_sec=1)
    try:
        assert webui._clear_stale_chat_start_if_ready(sid) is False
        assert sid in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_chat_retry_clears_residual_start_after_manual_stop(idle_session, monkeypatch, caplog):
    """Explicit user /chat after a manual stop must still recover a stale reservation."""
    webui = idle_session
    sid = "paused-residual"
    monkeypatch.setattr(webui, "_session_was_manually_stopped", lambda _sid: True)
    monkeypatch.setattr(webui, "_runtime_v2_legacy_only_migration_pending", lambda _sid: {"pending": False})
    monkeypatch.setattr(webui, "_runtime_v2_chat_protocol_enabled", lambda *_args: True)
    monkeypatch.setattr(webui, "_session_run_state_fields", lambda _sid: {"stream_active": False, "active_run": None, "stream_connections": 0})
    monkeypatch.setattr(webui, "discover_skills", lambda: [])

    caplog.set_level("INFO", logger="agent_harness")

    async def fake_stream(*_args, **_kwargs):
        yield {"type": "status", "content": "New Agent Loop Start"}
        yield {"type": "final", "content": "ok"}

    monkeypatch.setattr(webui, "astream_events", fake_stream)
    _seed_start(webui, sid, age_sec=15, token="orphan-tok")
    try:
        async def run():
            resp = await webui.chat(
                request=_FakeRequest(),
                message="retry after stop",
                session_id=sid,
                client_run_id="new-run",
                stream_protocol="runtime_v2",
                followup_steer=False,
                queued_followup=False,
                queued_followup_manual=False,
                steer_id="",
                selected_skills="[]",
                ui_message="retry after stop",
                ui_language="zh-CN",
                attachments="[]",
                preserve_unread_result=False,
            )
            assert resp.status_code == 200
            chunks = [chunk async for chunk in resp.body_iterator]
            return chunks

        chunks = asyncio.run(run())
        assert any('"type": "final"' in str(c) for c in chunks)
        assert sid not in webui._chat_starting_by_session
        assert "chat_first_status session=paused-residual run_id=new-run" in caplog.text
    finally:
        _drop(webui, sid)


def test_chat_early_exception_releases_reservation_and_rolls_back_steer(idle_session, monkeypatch):
    """Any exception between reservation and StreamingResponse must release start + steer."""
    webui = idle_session
    sid = "early-exception"
    transitions = []
    monkeypatch.setattr(webui, "_runtime_v2_legacy_only_migration_pending", lambda _sid: {"pending": False})
    monkeypatch.setattr(webui, "_runtime_v2_chat_protocol_enabled", lambda *_args: True)
    monkeypatch.setattr(webui, "_session_run_state_fields", lambda _sid: {"stream_active": False})
    monkeypatch.setattr(webui, "get_session_steer", lambda _sid, steer_id="": {
        "ok": True, "item": {"id": steer_id, "state": "queued", "after_turn": True},
    })

    def fake_transition(s, op_id, expected, target, **kwargs):
        transitions.append((s, op_id, set(expected), target))
        return {"ok": True}

    monkeypatch.setattr(webui, "transition_session_steer", fake_transition)
    monkeypatch.setattr(webui, "discover_skills", lambda: (_ for _ in ()).throw(RuntimeError("skills boom")))

    try:
        with pytest.raises(RuntimeError, match="skills boom"):
            asyncio.run(webui.chat(
                request=_FakeRequest(),
                message="hello",
                session_id=sid,
                client_run_id="run-x",
                stream_protocol="runtime_v2",
                followup_steer=False,
                queued_followup=True,
                queued_followup_manual=False,
                steer_id="steer-1",
                selected_skills='["my-skill"]',
                ui_message="hello",
                ui_language="zh-CN",
                attachments="[]",
                preserve_unread_result=False,
            ))
        assert sid not in webui._chat_starting_by_session
        assert transitions == [
            (sid, "steer-1", {"queued", "interrupting"}, "claimed"),
            (sid, "steer-1", {"claimed"}, "queued"),
        ]
    finally:
        _drop(webui, sid)


def test_chat_refuses_to_launch_when_reservation_superseded_mid_prepare(idle_session, monkeypatch):
    """If another caller replaces the reservation during setup, /chat must return 409."""
    webui = idle_session
    sid = "superseded-prepare"
    launched = False
    monkeypatch.setattr(webui, "_runtime_v2_legacy_only_migration_pending", lambda _sid: {"pending": False})
    monkeypatch.setattr(webui, "_runtime_v2_chat_protocol_enabled", lambda *_args: True)
    monkeypatch.setattr(webui, "_session_run_state_fields", lambda _sid: {
        "stream_active": False, "active_run": None, "stream_connections": 0,
    })

    def hijack_skills():
        with webui._chat_start_lock:
            webui._chat_starting_by_session[sid] = (time.time(), "other-run")
        return []

    async def should_not_run(*_args, **_kwargs):
        nonlocal launched
        launched = True
        yield {"type": "final", "content": "bad"}

    monkeypatch.setattr(webui, "discover_skills", hijack_skills)
    monkeypatch.setattr(webui, "astream_events", should_not_run)

    try:
        resp = asyncio.run(webui.chat(
            request=_FakeRequest(),
            message="hello",
            session_id=sid,
            client_run_id="run-a",
            stream_protocol="runtime_v2",
            followup_steer=False,
            queued_followup=False,
            queued_followup_manual=False,
            steer_id="",
            selected_skills='["s"]',
            ui_message="hello",
            ui_language="zh-CN",
            attachments="[]",
            preserve_unread_result=False,
        ))
        assert resp.status_code == 409
        assert json.loads(resp.body)["reason"] == "busy"
        assert launched is False
        # Must not clobber the replacement reservation.
        assert webui._chat_starting_by_session[sid][1] == "other-run"
    finally:
        _drop(webui, sid)


def test_chat_exits_and_releases_start_even_when_sentinel_delivery_fails(idle_session, monkeypatch):
    """Lost terminal sentinel must not leak start reservation or spin keepalive forever."""
    webui = idle_session
    sid = "lost-sentinel"
    monkeypatch.setattr(webui, "_CHAT_SSE_KEEPALIVE_SEC", 0.05)
    monkeypatch.setattr(webui, "_runtime_v2_legacy_only_migration_pending", lambda _sid: {"pending": False})
    monkeypatch.setattr(webui, "_runtime_v2_chat_protocol_enabled", lambda *_args: True)
    monkeypatch.setattr(webui, "_session_run_state_fields", lambda _sid: {"stream_active": False})
    monkeypatch.setattr(webui, "discover_skills", lambda: [])

    async def fake_stream(*_args, **_kwargs):
        yield {"type": "status", "content": "working"}

    monkeypatch.setattr(webui, "astream_events", fake_stream)

    try:
        async def run():
            loop = asyncio.get_running_loop()
            real_call_soon = loop.call_soon_threadsafe

            def drop_none_sentinel(callback, *args):
                if getattr(callback, "__name__", "") == "put_nowait" and args == (None,):
                    raise RuntimeError("simulated sentinel delivery failure")
                return real_call_soon(callback, *args)

            monkeypatch.setattr(loop, "call_soon_threadsafe", drop_none_sentinel)
            try:
                resp = await webui.chat(
                    request=_FakeRequest(),
                    message="hello",
                    session_id=sid,
                    client_run_id="run-sentinel",
                    stream_protocol="runtime_v2",
                    followup_steer=False,
                    queued_followup=False,
                    queued_followup_manual=False,
                    steer_id="",
                    selected_skills="[]",
                    ui_message="hello",
                    ui_language="zh-CN",
                    attachments="[]",
                    preserve_unread_result=False,
                )
                chunks = []
                async for chunk in resp.body_iterator:
                    chunks.append(chunk)
                return chunks
            finally:
                monkeypatch.setattr(loop, "call_soon_threadsafe", real_call_soon)

        chunks = asyncio.run(asyncio.wait_for(run(), timeout=3.0))
        assert any('"content": "working"' in str(c) for c in chunks)
        assert chunks[-1] == "data: [DONE]\n\n"
        assert sid not in webui._chat_starting_by_session
        assert sid not in webui._active_chat_by_session
    finally:
        _drop(webui, sid)


def test_has_local_run_activity_ignores_lingering_sse_and_expired_start(idle_session, monkeypatch):
    """_has_local_run_activity must share the unified liveness semantics."""
    webui = idle_session
    sid = "local-run-unified"
    monkeypatch.setattr(webui, "_CHAT_START_TIMEOUT_SEC", 30)
    _seed_start(webui, sid, age_sec=35)
    try:
        assert webui._active_chat_by_session[sid] == 1
        assert webui._has_local_run_activity(sid) is False
        assert sid not in webui._chat_starting_by_session
    finally:
        _drop(webui, sid)


def test_interrupt_session_runtime_releases_chat_start_and_connections(idle_session, monkeypatch):
    """Canonical interrupt path clears both active connections and start reservations."""
    webui = idle_session
    sid = "interrupt-clears-start"
    monkeypatch.setattr(webui, "_interrupt_runtime_v2_active_runs", lambda *_args, **_kwargs: ["r1"])
    monkeypatch.setattr(webui, "session_manager", SimpleNamespace(
        request_interrupt=lambda *_args, **_kwargs: None,
        mark_session_unread_result=lambda *_args, **_kwargs: None,
        list_subagent_descendants=lambda _sid: [],
    ))
    _seed_start(webui, sid, age_sec=2, token="r1")
    try:
        interrupted = asyncio.run(webui._interrupt_session_runtime(sid, "r1", reason="user"))
        assert interrupted == ["r1"]
        assert sid not in webui._chat_starting_by_session
        assert sid not in webui._active_chat_by_session
    finally:
        _drop(webui, sid)


def test_control_stop_session_uses_registered_interrupt_callback(tmp_path):
    from session_control.service import SessionControlService

    calls = []
    svc = SessionControlService.__new__(SessionControlService)
    svc._pending_steers = {}
    svc.manager = SimpleNamespace(request_interrupt=lambda sid, reason="": calls.append(("req", sid, reason)))
    svc.store = SimpleNamespace(operations=lambda **_kwargs: [])

    async def fake_interrupt(sid, reason="control_stop"):
        calls.append(("cb", sid, reason))

    svc.callbacks = {"interrupt_session": fake_interrupt}
    asyncio.run(svc.stop_session("s-stop"))
    assert calls == [("req", "s-stop", "control_stop"), ("cb", "s-stop", "control_stop")]

