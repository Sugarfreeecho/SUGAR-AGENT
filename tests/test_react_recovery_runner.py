import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def test_discover_recoverable_react_sessions_finds_background_sessions(monkeypatch, tmp_path):
    import webui
    from run_ownership import RunFenceOwner
    from workflow_extensions import session_workflows

    cleaned, candidates = [], ("current", "background", "running", "goal", "complete", "waiting")
    for sid in candidates:
        (tmp_path / sid).mkdir()
        (tmp_path / sid / "active_run_fence.json").write_text("{}", encoding="utf-8")

    class FakeSessionManager:
        sessions_dir = tmp_path

        def can_continue_react_session(self, sid):
            return sid in {"current", "background", "running", "goal", "waiting"}

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("absent"))
    monkeypatch.setattr(session_workflows, "continuation_source", lambda sid: "agent-goal" if sid == "goal" else "")
    monkeypatch.setattr(webui, "_has_local_worker_activity", lambda sid: sid == "running")
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(webui, "_runtime_v2_active_runs_are_recent", lambda _snapshot: False)
    monkeypatch.setattr(webui, "_runtime_observability_active_runs_are_recent", lambda _sid, _snapshot: False)
    monkeypatch.setattr(webui, "_runtime_v2_snapshot", lambda _sid: {})
    monkeypatch.setattr(
        webui,
        "_cleanup_orphan_runtime_v2_active_runs",
        lambda sid, reason, respect_grace, **_: cleaned.append((sid, reason, respect_grace)) or 0,
    )
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda sid: 1 if sid == "waiting" else 0)
    monkeypatch.setattr(
        webui,
        "_runtime_v2_auto_resume_pending",
        lambda sid, **_: sid != "complete",
    )

    assert sorted(webui._iter_recoverable_react_sessions()) == ["background", "current"]
    assert cleaned
    assert all(reason == "no_local_activity" and respect_grace is True for _, reason, respect_grace in cleaned)


def test_workflow_session_still_reconciles_a_dead_owner_run(monkeypatch):
    """A Goal session's ghost run must be closed even though the Goal resumes it."""
    import webui
    from run_ownership import RunFenceOwner
    from workflow_extensions import session_workflows

    cleaned = []

    class FakeSessionManager:
        @staticmethod
        def can_continue_react_session(_sid):
            return True

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_has_local_worker_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("dead", 1234, "run-1"))
    monkeypatch.setattr(webui, "_runtime_v2_snapshot", lambda _sid: {"active_runs": [{"run_id": "run-1"}]})
    monkeypatch.setattr(
        webui, "_cleanup_orphan_runtime_v2_active_runs",
        lambda sid, reason, **kwargs: cleaned.append(
            (sid, reason, kwargs.get("respect_grace"), kwargs.get("snapshot") is not None)
        ) or 1,
    )
    monkeypatch.setattr(session_workflows, "continuation_source", lambda _sid: "agent-goal")

    assert webui._is_recoverable_react_session("goal-session") is False
    assert cleaned == [("goal-session", "no_local_activity", False, True)]


def test_run_has_live_owner_matches_the_fenced_run(monkeypatch):
    import webui
    from run_ownership import RunFenceOwner

    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("live", 42, "run-a"))
    assert webui.run_has_live_owner("s", "run-a") is True
    assert webui.run_has_live_owner("s", "run-b") is False

    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("unknown", 42, "run-a"))
    assert webui.run_has_live_owner("s", "run-a") is True  # unverifiable fence fails closed
    assert webui.run_has_live_owner("s", "run-b") is False  # the fence names another run

    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("dead", 42, "run-a"))
    assert webui.run_has_live_owner("s", "run-a") is False


def test_reconcile_orphaned_control_operations_closes_only_dead_owners(monkeypatch):
    import time
    from types import SimpleNamespace

    import webui
    from run_ownership import RunFenceOwner
    from session_control import public as control_public

    updated = []

    class FakeStore:
        @staticmethod
        def operations(*, status=None, limit=100):
            if status == "cancelling":
                return []
            assert status == "running"
            now = time.time()
            return [
                {"id": "op-dead", "session_id": "s-dead", "run_id": "run-1",
                 "method": "session.continue", "updated": now - 600},
                {"id": "op-live", "session_id": "s-live", "run_id": "run-2",
                 "method": "session.continue", "updated": now - 600},
                {"id": "op-young", "session_id": "s-fresh", "run_id": "run-3",
                 "method": "session.continue", "updated": now - 1},
            ]

        @staticmethod
        def update_operation(oid, *, expected=None, **fields):
            updated.append((oid, expected, fields.get("status")))
            return True

    monkeypatch.setattr(
        control_public, "control_application",
        lambda: SimpleNamespace(service=SimpleNamespace(store=FakeStore())),
    )
    monkeypatch.setattr(webui, "_has_local_run_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_has_running_subagent_activity", lambda _sid: False)
    monkeypatch.setattr(
        webui, "_react_run_fence_owner",
        lambda sid: RunFenceOwner("live", 1, "run-2") if sid == "s-live" else RunFenceOwner("dead", 2, "run-1"),
    )

    assert asyncio.run(webui.reconcile_orphaned_control_operations()) == 1
    assert updated == [("op-dead", "running", "interrupted")]


def test_fence_discovery_ignores_sessions_without_a_fence(monkeypatch, tmp_path):
    import webui

    (tmp_path / "finished").mkdir()
    (tmp_path / "interrupted").mkdir()
    (tmp_path / "interrupted" / "active_run_fence.json").write_text("{}", encoding="utf-8")

    class FakeSessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())

    assert list(webui._iter_fenced_recovery_candidates()) == ["interrupted"]


def test_orphan_feed_schedules_only_recoverable_sessions(monkeypatch):
    import webui

    scheduled = []
    monkeypatch.setattr(
        webui, "_evaluate_react_recovery",
        lambda sid, *, expected_run_id: (sid, expected_run_id) == ("orphan-a", "a"),
    )
    monkeypatch.setattr(webui, "_schedule_react_recovery", lambda sid: scheduled.append(sid) or True)

    result = asyncio.run(
        webui.recover_orphaned_sessions([
            {"session_id": "orphan-a", "run_id": "previous"},
            {"session_id": "orphan-a", "run_id": "a"},
            {"session_id": "orphan-a", "run_id": "a"},
            {"session_id": "done", "run_id": "b"}, {},
        ])
    )

    assert result == ["orphan-a"]
    assert scheduled == ["orphan-a"]


def test_recovery_scan_does_not_take_over_a_fresh_cross_process_run(monkeypatch, tmp_path):
    import webui
    from run_ownership import RunFenceOwner
    from workflow_extensions import session_workflows

    (tmp_path / "foreign-live").mkdir()
    (tmp_path / "foreign-live" / "active_run_fence.json").write_text("{}", encoding="utf-8")

    class FakeSessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("absent"))
    monkeypatch.setattr(session_workflows, "continuation_source", lambda _sid: "")
    monkeypatch.setattr(webui, "_has_local_worker_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(webui, "_runtime_v2_snapshot", lambda _sid: {"active_runs": [{"run_id": "live"}]})
    monkeypatch.setattr(webui, "_runtime_v2_active_runs_are_recent", lambda _snapshot: False)
    monkeypatch.setattr(webui, "_runtime_observability_active_runs_are_recent", lambda _sid, _snapshot: True)
    monkeypatch.setattr(
        webui,
        "_cleanup_orphan_runtime_v2_active_runs",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("fresh foreign run must not be cleaned")),
    )
    monkeypatch.setattr(
        webui,
        "_runtime_v2_auto_resume_pending",
        lambda _sid, **_: (_ for _ in ()).throw(AssertionError("fresh foreign run must not be resumed")),
    )

    assert list(webui._iter_recoverable_react_sessions()) == []


def test_cross_process_run_lease_reads_the_uncached_observability_heartbeat(monkeypatch, tmp_path):
    import webui

    session_dir = tmp_path / "foreign-live"
    session_dir.mkdir()
    (session_dir / "runtime_observability.json").write_text(
        json.dumps(
            {
                "runs": [
                    {
                        "run_id": "run-live",
                        "status": "running",
                        "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        webui.session_manager,
        "_resolve_session_path",
        lambda sid: session_dir if sid == "foreign-live" else tmp_path / sid,
    )
    snapshot = {"active_runs": [{"run_id": "run-live"}]}

    assert webui._runtime_observability_active_runs_are_recent("foreign-live", snapshot)


def test_ui_verify_server_is_isolated_from_live_sessions_and_cleans_before_shutdown():
    source = (ROOT / "scripts/subagent_ui_verify.py").read_text(encoding="utf-8")

    assert 'env["WORK_DIR"] = str(owned_work_dir)' in source
    assert 'env["MYAGENT_DOTENV_OVERRIDE"] = "0"' in source
    assert "_seed_subagents(session_root / session_sub)" in source
    assert 'ROOT / "workspace" / "sessions" / session_sub' not in source
    cleanup = source.split("finally:", 1)[1]
    assert cleanup.index("for sid in created_sessions:") < cleanup.index("server.terminate()")


def test_load_app_dotenv_can_preserve_an_explicit_child_environment(monkeypatch, tmp_path):
    import agent_harness

    env_path = tmp_path / ".env"
    env_path.write_text("WORK_DIR=from-dotenv\n", encoding="utf-8")
    monkeypatch.setattr(agent_harness, "dotenv_file_path", lambda: env_path)

    monkeypatch.setenv("WORK_DIR", "explicit-child-workspace")
    monkeypatch.setenv("MYAGENT_DOTENV_OVERRIDE", "0")
    agent_harness.load_app_dotenv()
    assert os.environ["WORK_DIR"] == "explicit-child-workspace"

    monkeypatch.setenv("WORK_DIR", "explicit-child-workspace")
    monkeypatch.setenv("MYAGENT_DOTENV_OVERRIDE", "1")
    agent_harness.load_app_dotenv()
    assert os.environ["WORK_DIR"] == "from-dotenv"


def test_runtime_state_read_is_observational_and_never_cleans_orphans(monkeypatch):
    import runtime_v2
    import webui

    monkeypatch.setattr(runtime_v2, "runtime_v2_primary", lambda: True)
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(
        webui,
        "_cleanup_orphan_runtime_v2_active_runs",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a state read must not append run_interrupted")
        ),
    )
    monkeypatch.setattr(
        webui,
        "_runtime_v2_active_run_info",
        lambda sid: {
            "session_id": sid,
            "run_id": "run-live",
            "run_active": True,
            "started_at": "2026-09-05T00:00:00+00:00",
        },
    )

    state = webui._session_run_state_fields("session-live")

    assert state["run_active"] is True
    assert state["stream_active"] is True
    assert state["active_run"]["run_id"] == "run-live"


def test_runtime_orphan_grace_default_is_nonzero():
    source = (APP_DIR / "webui.py").read_text(encoding="utf-8")
    env_example = (APP_DIR / ".env.example").read_text(encoding="utf-8")

    assert 'os.getenv("RUNTIME_V2_ORPHAN_GRACE_SEC", "30")' in source
    assert "RUNTIME_V2_ORPHAN_GRACE_SEC=30" in env_example


def test_recover_interrupted_react_sessions_schedules_every_candidate(monkeypatch):
    import webui

    scheduled = []
    monkeypatch.setattr(webui, "_iter_recoverable_react_sessions", lambda: iter(["s1", "s2"]))
    monkeypatch.setattr(
        webui,
        "_schedule_react_recovery",
        lambda sid: scheduled.append(sid) is None or True,
    )

    result = asyncio.run(webui.recover_interrupted_react_sessions())

    assert result == ["s1", "s2"]
    assert scheduled == ["s1", "s2"]


def test_recovery_schedules_first_candidate_before_scan_finishes(monkeypatch):
    import threading
    import webui

    release_scan = threading.Event()

    def candidates():
        yield "first"
        assert release_scan.wait(3)
        yield "second"

    monkeypatch.setattr(webui, "_iter_recoverable_react_sessions", candidates)

    async def run():
        first_scheduled = asyncio.Event()
        scheduled = []

        def schedule(sid):
            scheduled.append(sid)
            if sid == "first":
                first_scheduled.set()
            return True

        monkeypatch.setattr(webui, "_schedule_react_recovery", schedule)
        task = asyncio.create_task(webui.recover_interrupted_react_sessions())
        await asyncio.wait_for(first_scheduled.wait(), 2)
        assert not task.done()
        release_scan.set()
        assert await task == ["first", "second"]
        assert scheduled == ["first", "second"]

    asyncio.run(run())


def test_live_fence_owner_blocks_recovery_before_snapshot_read(monkeypatch):
    import webui
    from run_ownership import RunFenceOwner
    from workflow_extensions import session_workflows

    monkeypatch.setattr(session_workflows, "continuation_source", lambda _sid: "")
    monkeypatch.setattr(webui, "_has_local_worker_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("live", 1234))
    monkeypatch.setattr(
        webui, "_runtime_v2_snapshot",
        lambda _sid: (_ for _ in ()).throw(AssertionError("live writer must not be inspected")),
    )

    assert webui._is_recoverable_react_session("foreign-live") is False


def test_dead_fence_owner_bypasses_heartbeat_grace(monkeypatch):
    import webui
    from run_ownership import RunFenceOwner
    from workflow_extensions import session_workflows

    cleanup_calls = []

    class FakeSessionManager:
        @staticmethod
        def can_continue_react_session(_sid):
            return True

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(session_workflows, "continuation_source", lambda _sid: "")
    monkeypatch.setattr(webui, "_has_local_worker_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("dead", 1234))
    monkeypatch.setattr(webui, "_runtime_v2_snapshot", lambda _sid: {"active_runs": [{"run_id": "old"}]})
    monkeypatch.setattr(
        webui, "_runtime_v2_active_runs_are_recent",
        lambda _snapshot: (_ for _ in ()).throw(AssertionError("dead owner needs no grace")),
    )
    monkeypatch.setattr(
        webui, "_cleanup_orphan_runtime_v2_active_runs",
        lambda sid, reason, respect_grace, **_: cleanup_calls.append((sid, reason, respect_grace)) or 1,
    )
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 0)
    monkeypatch.setattr(webui, "_runtime_v2_auto_resume_pending", lambda _sid, **_: True)

    assert webui._is_recoverable_react_session("old") is True
    assert cleanup_calls == [("old", "no_local_activity", False)]


def test_orphan_cleanup_rechecks_live_owner_under_session_lock(monkeypatch, tmp_path):
    import agent_loop
    import runtime_v2
    import webui
    from run_ownership import RunFenceOwner

    class FakeSessionManager:
        sessions_dir = tmp_path

    monkeypatch.setattr(agent_loop, "session_manager", FakeSessionManager())
    monkeypatch.setattr(runtime_v2, "runtime_v2_primary", lambda: True)
    monkeypatch.setattr(webui, "_has_local_run_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_has_running_subagent_activity", lambda _sid: False)
    monkeypatch.setattr(webui, "_react_run_fence_owner", lambda _sid: RunFenceOwner("live", 321))
    monkeypatch.setattr(
        webui, "_runtime_v2_snapshot",
        lambda _sid: (_ for _ in ()).throw(AssertionError("live owner must not be interrupted")),
    )

    assert webui._cleanup_orphan_runtime_v2_active_runs("foreign-live") == 0


def test_targeted_recovery_does_not_wait_for_global_scan(monkeypatch):
    import webui

    class FakeSessionManager:
        @staticmethod
        def get_session_summary(_sid):
            return {"id": "visible", "archived": False}

    scheduled = []
    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_is_recoverable_react_session", lambda sid: sid == "visible")
    monkeypatch.setattr(webui, "_schedule_react_recovery", lambda sid: scheduled.append(sid) or True)

    assert asyncio.run(webui.recover_react_session("visible")) is True
    assert scheduled == ["visible"]


def test_auto_resume_is_not_pending_while_human_interaction_waits(monkeypatch):
    import webui

    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 1)
    monkeypatch.setattr(
        webui,
        "_runtime_v2_snapshot",
        lambda _sid: (_ for _ in ()).throw(AssertionError("run state must not be inspected")),
    )

    assert webui._runtime_v2_auto_resume_pending("waiting") is False


def test_auto_resume_is_not_pending_after_manual_stop_even_if_latest_event_is_cancelled(monkeypatch):
    import webui

    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 0)
    monkeypatch.setattr(webui, "_session_was_manually_stopped", lambda _sid: True)
    monkeypatch.setattr(
        webui,
        "_runtime_v2_snapshot",
        lambda _sid: (_ for _ in ()).throw(AssertionError("run state must not override manual stop")),
    )

    assert webui._runtime_v2_auto_resume_pending("stopped") is False


def test_manual_stop_uses_the_durable_interrupt_reason(monkeypatch):
    import webui

    class FakeSessionManager:
        reason = "user_button"

        @staticmethod
        def is_interrupt_requested(_sid):
            return True

        @classmethod
        def get_interrupt_reason(cls, _sid):
            return cls.reason

    manager = FakeSessionManager()
    monkeypatch.setattr(webui, "session_manager", manager)

    assert webui._session_was_manually_stopped("stopped") is True
    FakeSessionManager.reason = "runtime_watchdog"
    assert webui._session_was_manually_stopped("recoverable") is False


def test_background_recovery_drains_generator_without_a_ui(monkeypatch):
    import webui

    observed = {"events": 0, "released": None}

    class FakeSessionManager:
        def can_continue_react_session(self, sid):
            return sid == "background"

        def is_interrupt_requested(self, _sid):
            return False

    async def fake_continuation(session_id, **kwargs):
        assert session_id == "background"
        assert kwargs["continuation_source"] == "recovery"
        assert kwargs["recovery_reason"] == "process_or_network_interruption"
        for _ in range(2):
            observed["events"] += 1
            yield {"type": "status"}

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 0)
    monkeypatch.setattr(webui, "_runtime_v2_auto_resume_pending", lambda sid: sid == "background")
    monkeypatch.setattr(webui, "_reserve_session_chat_start", lambda sid, run_id: "token")
    monkeypatch.setattr(
        webui,
        "_release_session_chat_start",
        lambda sid, token: observed.update(released=(sid, token)),
    )
    monkeypatch.setattr(webui, "astream_events_continuation", fake_continuation)

    asyncio.run(webui._run_react_recovery_background("background"))

    assert observed["events"] == 2
    assert observed["released"] == ("background", "token")


def test_background_recovery_stops_when_human_interaction_is_pending(monkeypatch):
    import webui

    observed = {"continuations": 0, "released": None}

    class FakeSessionManager:
        def can_continue_react_session(self, _sid):
            return True

    async def fake_continuation(_session_id, **_kwargs):
        observed["continuations"] += 1
        yield {"type": "status"}

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 1)
    monkeypatch.setattr(webui, "_runtime_v2_auto_resume_pending", lambda _sid: True)
    monkeypatch.setattr(webui, "_reserve_session_chat_start", lambda _sid, _run_id: "token")
    monkeypatch.setattr(
        webui,
        "_release_session_chat_start",
        lambda sid, token: observed.update(released=(sid, token)),
    )
    monkeypatch.setattr(webui, "astream_events_continuation", fake_continuation)

    asyncio.run(webui._run_react_recovery_background("waiting"))

    assert observed["continuations"] == 0
    assert observed["released"] == ("waiting", "token")


def test_recover_sessions_endpoint_reports_all_scheduled_sessions(monkeypatch):
    import webui

    async def fake_recover():
        return ["s1", "s2"]

    monkeypatch.setattr(webui, "recover_interrupted_react_sessions", fake_recover)

    response = asyncio.run(webui.recover_sessions())
    payload = json.loads(response.body.decode("utf-8"))

    assert payload == {"ok": True, "scheduled": ["s1", "s2"], "count": 2}


def test_recover_sessions_endpoint_can_prioritize_one_session(monkeypatch):
    import webui

    async def fake_targeted(sid):
        assert sid == "visible"
        return True

    monkeypatch.setattr(webui, "recover_react_session", fake_targeted)
    monkeypatch.setattr(
        webui, "recover_interrupted_react_sessions",
        lambda: (_ for _ in ()).throw(AssertionError("targeted request must not scan all sessions")),
    )
    response = asyncio.run(webui.recover_sessions("visible"))
    assert json.loads(response.body.decode("utf-8"))["scheduled"] == ["visible"]


def test_http_continue_uses_same_start_reservation_as_background_recovery(monkeypatch):
    import webui
    from workflow_extensions import session_workflows

    released = []

    class FakeSessionManager:
        def can_continue_react_session(self, _sid):
            return True

        def is_interrupt_requested(self, _sid):
            return False

    class FakeRequest:
        async def is_disconnected(self):
            return False

    async def fake_continuation(_session_id, **_kwargs):
        yield {"type": "status", "content": "running"}

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(
        webui,
        "_session_pending_human_counts",
        lambda _sid: {"questions": 0, "approvals": 0, "total": 0},
    )
    monkeypatch.setattr(session_workflows, "continuation_source", lambda _sid: "")
    monkeypatch.setattr(webui, "_reserve_session_chat_start", lambda _sid, _run_id: "token")
    monkeypatch.setattr(webui, "_release_session_chat_start", lambda sid, token: released.append((sid, token)))
    monkeypatch.setattr(webui, "astream_events_continuation", fake_continuation)
    monkeypatch.setattr(webui, "_active_chat_by_session", {})
    monkeypatch.setattr(webui, "_active_chat_last_seen", {})

    async def run():
        response = await webui.continue_react_session("s1", FakeRequest(), recovery=True)
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(run())

    assert any('"type": "status"' in str(chunk) for chunk in chunks)
    assert released == [("s1", "token")]


def test_http_continue_rejects_pending_human_interaction(monkeypatch):
    import webui

    class FakeRequest:
        pass

    monkeypatch.setattr(
        webui,
        "_session_pending_human_counts",
        lambda _sid: {"questions": 1, "approvals": 0, "total": 1},
    )

    response = asyncio.run(webui.continue_react_session("waiting", FakeRequest(), recovery=True))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert payload["reason"] == "pending_human_interaction"
    assert payload["pending_human_interactions"]["questions"] == 1


def test_http_auto_recovery_rejects_manually_stopped_session(monkeypatch):
    import webui

    class FakeRequest:
        pass

    monkeypatch.setattr(
        webui,
        "_session_pending_human_counts",
        lambda _sid: {"questions": 0, "approvals": 0, "total": 0},
    )
    monkeypatch.setattr(webui, "_session_was_manually_stopped", lambda _sid: True)

    response = asyncio.run(webui.continue_react_session("stopped", FakeRequest(), recovery=True))
    payload = json.loads(response.body.decode("utf-8"))

    assert response.status_code == 409
    assert payload["reason"] == "manually_stopped"


def test_background_recovery_backoff_does_not_sleep_after_final_attempt(monkeypatch):
    import webui

    attempts = []
    waits = []
    real_wait_for = asyncio.wait_for

    async def spy_wait_for(coro, timeout):
        waits.append(timeout)
        return await real_wait_for(coro, timeout=0.001)

    monkeypatch.setattr(webui, "_REACT_RECOVERY_RESERVE_BACKOFF_SEC", (1.0, 3.0))
    monkeypatch.setattr(
        webui, "_reserve_session_chat_start",
        lambda sid, run_id: attempts.append((sid, run_id)) or None,
    )
    monkeypatch.setattr(webui, "_runtime_v2_auto_resume_pending", lambda _sid: True)
    monkeypatch.setattr(webui.asyncio, "wait_for", spy_wait_for)

    asyncio.run(webui._run_react_recovery_background("busy-session"))

    # 2 个退避间隔 → 共 3 次尝试（第 3 次失败后不得再睡一次）
    assert len(attempts) == 3
    assert waits == [1.0, 3.0]


def test_targeted_recovery_wakes_worker_sleeping_in_backoff(monkeypatch):
    import time
    import webui

    calls = {"reserve": 0, "continued": 0}
    first_attempt_done = asyncio.Event()

    class FakeSessionManager:
        @staticmethod
        def get_session_summary(_sid):
            return {"id": "wake-me", "archived": False}

        @staticmethod
        def can_continue_react_session(_sid):
            return True

        @staticmethod
        def is_interrupt_requested(_sid, _rid=""):
            return False

    def fake_reserve(_sid, _run_id):
        calls["reserve"] += 1
        if calls["reserve"] == 1:
            first_attempt_done.set()
            return None
        return "token-after-wake"

    async def fake_continuation(_sid, **_kwargs):
        calls["continued"] += 1
        yield {"type": "status"}

    monkeypatch.setattr(webui, "session_manager", FakeSessionManager())
    monkeypatch.setattr(webui, "_REACT_RECOVERY_RESERVE_BACKOFF_SEC", (30.0,))
    monkeypatch.setattr(webui, "_reserve_session_chat_start", fake_reserve)
    monkeypatch.setattr(webui, "_release_session_chat_start", lambda _sid, _tok: None)
    monkeypatch.setattr(webui, "_runtime_v2_auto_resume_pending", lambda _sid: True)
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda _sid: 0)
    monkeypatch.setattr(webui, "_is_recoverable_react_session", lambda _sid: True)
    monkeypatch.setattr(webui, "astream_events_continuation", fake_continuation)
    webui._react_recovery_workers.clear()
    webui._react_recovery_wake_events.clear()
    webui._react_recovery_attempt_at.clear()

    async def scenario():
        started = time.monotonic()
        assert webui._schedule_react_recovery("wake-me") is True
        worker = webui._react_recovery_workers["wake-me"]
        await asyncio.wait_for(first_attempt_done.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        # 工人正卡在 30s 退避里，此时定向恢复应立即唤醒它而不是等满 30s
        assert await webui.recover_react_session("wake-me") is True
        await asyncio.wait_for(worker, timeout=2.0)
        elapsed = time.monotonic() - started
        assert elapsed < 3.0
        assert calls == {"reserve": 2, "continued": 1}

    asyncio.run(scenario())
