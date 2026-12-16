"""Restart recovery across Runtime V2, control operations and the watchdog."""
import asyncio
import json
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    import agent_loop
    import runtime_v2
    import webui
    from runtime_v2.mirror import RuntimeMirror
    from runtime_v2.ui_projection import RuntimeUiProjection
    from workflow_extensions import session_workflows

    manager = SimpleNamespace(
        sessions_dir=tmp_path, repository=SimpleNamespace(sessions_dir=tmp_path),
        _resolve_session_path=lambda sid: tmp_path / sid,
        can_continue_react_session=RuntimeUiProjection(tmp_path).has_unanswered_user,
        get_session_summary=lambda sid: {"id": sid, "archived": sid == "archived"},
        is_interrupt_requested=lambda sid: sid == "stopped",
        get_interrupt_reason=lambda sid: "manual_stop",
    )
    monkeypatch.setattr(runtime_v2, "runtime_v2_primary", lambda: True)
    monkeypatch.setattr(webui, "session_manager", manager)
    monkeypatch.setattr(agent_loop, "session_manager", manager)
    monkeypatch.setattr(webui, "_has_local_worker_activity", lambda sid: False)
    monkeypatch.setattr(webui, "_has_running_subagent_activity", lambda sid: False)
    monkeypatch.setattr(webui, "_session_pending_human_count", lambda sid: int(sid == "waiting"))
    monkeypatch.setattr(session_workflows, "continuation_source",
                        lambda sid: "agent-goal" if sid == "goal" else "")
    monkeypatch.setattr(webui, "_schedule_react_recovery", lambda sid: True)
    return webui, RuntimeMirror(tmp_path)


def test_graceful_restart_needs_no_fence_or_open_ui(recovery, tmp_path):
    webui, mirror = recovery
    for sid in ("resume", "waiting", "stopped", "archived", "goal", "manual"):
        mirror.mirror_run_started(sid, "r")
        mirror.append(sid, "message_user", {"content": "unfinished"}, run_id="r")
        reason = "manual_stop" if sid == "manual" else "process_restart"
        mirror.mirror_run_interrupted(sid, "r", {"reason": reason})
    assert not (tmp_path / "resume/active_run_fence.json").exists()
    assert asyncio.run(webui.recover_interrupted_react_sessions()) == ["resume"]
    mirror.mirror_run_started("resume", "new")
    mirror.mirror_run_finished("resume", "new")
    assert "resume" not in webui._iter_fenced_recovery_candidates()
    assert "manual" not in webui._iter_fenced_recovery_candidates()


def test_startup_observation_keeps_exact_run_and_covers_older_versions(recovery, tmp_path):
    import runtime_observability as obs
    from runtime_v2.event_log import REACT_RECOVERY_MARKER

    webui, mirror = recovery
    obs.configure(tmp_path)
    mirror.mirror_run_started("s", "old")
    mirror.append("s", "message_user", {"content": "unfinished"}, run_id="old")
    mirror.mirror_run_interrupted("s", "old", {"reason": "process_restart"})
    (tmp_path / "s" / REACT_RECOVERY_MARKER).unlink()
    obs.start_run("s", "old")
    obs.finish_run("s", "old", "interrupted", reason="process_restart")
    candidates = []
    assert obs.reconcile_orphaned_runs(interrupted=candidates) == []
    assert asyncio.run(webui.recover_orphaned_sessions(candidates)) == ["s"]
    mirror.mirror_run_started("s", "new")
    mirror.mirror_run_interrupted("s", "new", {"reason": "cancelled"})
    assert asyncio.run(webui.recover_orphaned_sessions(candidates)) == []


def test_terminal_overtaking_orphan_cleanup_is_not_overwritten(recovery):
    webui, mirror = recovery
    mirror.mirror_run_started("s", "r")
    old = webui._runtime_v2_snapshot("s")
    mirror.mirror_run_finished("s", "r")
    assert not webui._cleanup_orphan_runtime_v2_active_runs("s", respect_grace=False, snapshot=old)
    assert webui._runtime_v2_snapshot("s")["runs"]["r"]["status"] == "finished"
    mirror.mirror_run_started("s", "new")
    assert not webui._cleanup_orphan_runtime_v2_active_runs("s", respect_grace=False, snapshot=old)
    assert webui._runtime_v2_snapshot("s")["runs"]["new"]["status"] == "running"


@pytest.mark.parametrize("status", ["running", "cancelling"])
def test_dead_goal_retry_does_not_coalesce_with_fresh_abandoned_worker(
    recovery, tmp_path, monkeypatch, status
):
    from run_ownership import RunFenceOwner
    from session_control import public
    from session_control.store import ControlStore

    webui, mirror = recovery
    store = ControlStore(tmp_path / "control.sqlite3")
    service = SimpleNamespace(store=store, workers={})
    monkeypatch.setattr(public, "control_application", lambda: SimpleNamespace(service=service))
    params = {"session_id": "goal", "_coalesce_key": "goal:continue"}
    old, _ = store.admit("goal", "old", "session.continue", params)
    store.update_operation(old["id"], status=status)
    mirror.mirror_run_started("goal", old["run_id"])
    monkeypatch.setattr(webui, "_RUNTIME_V2_ORPHAN_GRACE_SEC", 30)
    for owner in (RunFenceOwner("absent"), RunFenceOwner("dead", 11, "other"),
                  RunFenceOwner("live", 11, old["run_id"]), RunFenceOwner("unknown")):
        monkeypatch.setattr(webui, "_react_run_fence_owner", lambda sid: owner)
        assert asyncio.run(webui.reconcile_orphaned_control_operations()) == 0
    owner = RunFenceOwner("dead", 11, old["run_id"])
    assert asyncio.run(webui.reconcile_orphaned_control_operations()) == 1
    assert not webui._evaluate_react_recovery("goal")
    assert webui._runtime_v2_snapshot("goal")["active_runs"] == []
    new, reused = store.admit("goal", "retry", "session.continue", params)
    assert not reused and new["id"] != old["id"]


def test_patrol_retries_ownerless_operations_after_grace(recovery, tmp_path, monkeypatch):
    from session_control import public
    from session_control.store import ControlStore
    webui, _ = recovery
    store = ControlStore(tmp_path / "control.sqlite3")
    service = SimpleNamespace(store=store, workers={})
    monkeypatch.setattr(public, "control_application", lambda: SimpleNamespace(service=service))
    op, _ = store.admit("goal", "old", "session.continue", {"session_id": "goal"})
    store.update_operation(op["id"], status="running")
    monkeypatch.setattr(webui, "_RUNTIME_V2_ORPHAN_GRACE_SEC", 30)
    monkeypatch.setattr(webui, "_REACT_RECOVERY_PATROL_SECONDS", 0)

    async def expire(_seconds):
        with store.transaction() as db:
            db.execute("UPDATE operations SET updated=updated-60")

    monkeypatch.setattr(asyncio, "sleep", expire)
    asyncio.run(webui._run_startup_recovery_passes())
    assert store.get_operation(op["id"])["status"] == "interrupted"


def test_control_start_uses_host_ownership_before_dispatch(recovery, tmp_path, monkeypatch):
    from run_ownership import RunFenceOwner
    from tests.test_session_control import composed

    webui, _ = recovery
    app = composed.__wrapped__(tmp_path, monkeypatch)
    app.service.callbacks["reconcile_operations"] = webui.reconcile_orphaned_control_operations
    operations = {}
    for sid in ("dead", "live", "unknown", "finishing"):
        op, _ = app.store.admit("goal", sid, "session.continue", {"session_id": sid})
        app.store.update_operation(op["id"], status="running")
        operations[sid] = op

    def owner(sid):
        if sid == "finishing":
            # A writer completes after the operation read but before the CAS.
            app.store.update_operation(operations[sid]["id"], status="succeeded")
        return RunFenceOwner("dead" if sid == "finishing" else sid, 11, operations[sid]["run_id"])

    monkeypatch.setattr(webui, "_react_run_fence_owner", owner)

    async def run():
        try:
            await app.control.start()
            states = {sid: app.store.get_operation(op["id"])["status"] for sid, op in operations.items()}
            assert states == {"dead": "interrupted", "live": "running",
                              "unknown": "running", "finishing": "succeeded"}
        finally:
            await app.control.close()

    asyncio.run(run())


@pytest.mark.parametrize("ttl", [600, 0])
def test_sweep_rechecks_existing_sessions_and_nested_children(tmp_path, monkeypatch, ttl):
    import runtime_observability as obs
    obs.configure(tmp_path)
    (tmp_path / "existing").mkdir()
    obs.start_run("a", "old")
    obs.finish_run("a", "old", "finished")
    monkeypatch.setattr(obs, "_PATH_CACHE_TTL_SEC", ttl)
    monkeypatch.setattr(obs, "_session_tree_signature", lambda _: ("same",))
    original = obs._session_directories
    scans = []

    def directories(path):
        scans.append(path)
        return original(path)

    monkeypatch.setattr(obs, "_session_directories", directories)
    assert obs.scan_stale_runs(90, mark=False) == []
    for directory in (tmp_path / "existing", tmp_path / "a/subagents/child"):
        directory.mkdir(exist_ok=True, parents=True)
        (directory / "runtime_observability.json").write_text(json.dumps({
            "session_id": directory.name, "runs": [
                {"run_id": "run", "status": "running", "heartbeat_at": "2000-01-01T00:00:00Z"}],
        }), encoding="utf-8")
    monkeypatch.setattr(obs, "_last_full_scan_monotonic", time.monotonic() - obs._FULL_SCAN_INTERVAL_SEC - 1)
    assert {row["session_id"] for row in obs.scan_stale_runs(90, mark=False)} == {"existing", "child"}
    assert scans.count(tmp_path) == (1 if ttl else 2)
