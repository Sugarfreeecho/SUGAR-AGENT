"""Background child results wake the parent without a browser producer."""
import asyncio
import sys
import threading
from types import SimpleNamespace

import pytest


@pytest.fixture
def wakeup(tmp_path, monkeypatch):
    import agent_harness
    import agent_loop
    import agent_subagent_notifications as notifications
    import session_control.integration as integration
    from session_control.api import register_control
    from remote_control.store import RemoteControlStore
    from runtime_v2 import RuntimeHistoryOps
    from fastapi import FastAPI

    monkeypatch.setenv("RUNTIME_VERSION", "2")
    manager = agent_harness.SessionManager(tmp_path, tmp_path / "sessions.json")
    owner = manager.get_or_create_session()[0]
    manager.append_ui_event(owner, {"type": "user", "content": "do the work"})
    manager.append_ui_event(owner, {"type": "final", "content": "waiting", "run_id": "parent-run"})
    admission = {"busy": False, "human": 0, "stopped": False}
    calls, released, delivered, actors = [], [], [], []

    def reserve(sid, run_id):
        if admission["busy"]:
            return None
        admission["busy"] = True
        return run_id

    def release(sid, token):
        released.append((sid, token))
        admission["busy"] = False

    monkeypatch.setattr(manager, "is_interrupt_requested", lambda *args: admission["stopped"])

    async def continuation(sid, **kwargs):
        from session_permissions import get_turn_actor
        actors.append(get_turn_actor(sid))
        calls.append((sid, kwargs))
        rows = manager.claim_pending_subagent_notifications(
            sid, kwargs["run_id"], result_ids=kwargs["subagent_batch"])
        delivered.extend(row["result"] for row in rows)
        manager.resolve_pending_subagent_claim(sid, kwargs["run_id"], consumed=True)
        RuntimeHistoryOps(manager.sessions_dir, path_resolver=manager._resolve_session_path).commit_assistant_final(
            sid, "combined", operation_id="final:" + kwargs["run_id"], run_id=kwargs["run_id"])
        yield {"type": "final", "content": "combined"}

    monkeypatch.setattr(agent_loop, "astream_events_continuation", continuation)
    notifications._failed_batches.clear()
    control = register_control(FastAPI(), SimpleNamespace(session_manager=manager, reserve_start=reserve,
        release_start=release, is_stream_active=lambda _: admission["busy"], astream_events=None),
        tmp_path / "control", RemoteControlStore(tmp_path / "remote"), callbacks={
            "continue": lambda *args, **kwargs: agent_loop.astream_events_continuation(*args, **kwargs),
            "pending_human": lambda _: admission["human"], "manually_stopped": lambda _: admission["stopped"]})
    monkeypatch.setattr(integration, "_application", control)
    original_continue = notifications._continue
    async def with_backend_started(*args, **kwargs):
        # Each isolated asyncio.run models an application event-loop lifecycle.
        await control.start()
        return await original_continue(*args, **kwargs)
    monkeypatch.setattr(notifications, "_continue", with_backend_started)

    def complete(child="child-1", parent_run="parent-run", *, level="owner", subject="", channel="", sender=""):
        manager.append_pending_subagent_result(owner, {
            "actor": {"level": level, "subject": subject, "channel": channel, "sender": sender},
            "agent_id": child, "run_id": child + "-run", "parent_run_id": parent_run,
            "status": "completed", "result": child + " result",
        })

    def run(coroutine):
        async def lifecycle():
            await control.start()
            try:
                return await coroutine
            finally:
                # Dedicated pools outlive asyncio.run; the application must
                # explicitly stop and drain its workers before releasing state.
                await control.close()
        return asyncio.run(lifecycle())

    yield SimpleNamespace(manager=manager, owner=owner, admission=admission, calls=calls, actors=actors,
                          released=released, delivered=delivered, complete=complete, control=control, run=run)
    if control.service.engine and control.service.engine._listener:
        from session_event_bus import remove_event_listener
        remove_event_listener(control.service.engine._listener)


def test_queued_wakeup_claims_only_its_own_result_ids_and_actor(wakeup):
    import session_permissions as sp
    from agent_subagent_notifications import _continue
    w = wakeup
    channel = "sugar-assistant:qq"
    meta = w.manager._load_metadata(w.owner)
    meta.update(origin=channel, shared=True)
    w.manager._save_metadata(w.owner, meta)

    def finish(child, level, subject):
        w.complete(child, level=level, subject=subject, channel=channel)

    async def scenario():
        w.admission["human"] = 1
        sp.set_turn_actor(w.owner, level="private", subject="active", channel=channel)
        try:
            finish("first", "whitelist", "alice")
            assert await _continue(w.manager, w.owner)
            assert sp.get_turn_actor(w.owner)["subject"] == "active"
        finally:
            sp.clear_turn_actor(w.owner)
        finish("second", "group", "bob")
        finish("third", "whitelist", "carol")
        finish("fourth", "whitelist", "alice")
        w.admission["human"] = 0
        w.control.service._request_dispatch()
        for _ in range(200):
            if w.delivered and not w.admission["busy"]:
                break
            await asyncio.sleep(.025)
        assert w.delivered == ["first result"]
        for _ in range(3):
            await _continue(w.manager, w.owner)
        assert w.delivered == [f"{n} result" for n in ("first", "second", "third", "fourth")]
        assert [(a["level"], a["subject"]) for a in w.actors] == [
            ("whitelist", "alice"), ("group", "bob"), ("whitelist", "carol"), ("whitelist", "alice")]
        assert all(a["channel"] == channel for a in w.actors)

    w.run(scenario())


def test_shared_im_subject_does_not_merge_group_senders(wakeup):
    from agent_subagent_notifications import _continue
    from session_control.policy import Principal
    w = wakeup
    channel = "sugar-assistant:qq"
    meta = w.manager._load_metadata(w.owner)
    meta.update(origin=channel, shared=True)
    w.manager._save_metadata(w.owner, meta)
    for sender in ("qq:a", "qq:b"):
        actor = w.control.service._actor_fields(Principal("plugin"), {
            "_level": "group", "_source": {"id": "sugar-assistant"}, "_channel": "qq",
            "_subject": "sugar:sugar-assistant:owner", "_sender": sender,
        })
        assert actor["sender"] == sender
        w.complete(sender, level=actor["level"], channel=actor["channel"],
                   subject=actor["subject"], sender=actor["sender"])

    async def scenario():
        assert await _continue(w.manager, w.owner)
        assert w.delivered == ["qq:a result"]
        assert not await _continue(w.manager, w.owner)
        assert [a["sender"] for a in w.actors] == ["qq:a", "qq:b"]
    w.run(scenario())


def test_unknown_result_never_wakes_or_joins_owner_turn(wakeup):
    from agent_subagent_notifications import _continue
    w = wakeup
    w.manager.append_pending_subagent_result(w.owner, {
        "agent_id": "legacy", "status": "failed", "result": "startup failed",
    })
    w.complete("invalid", level="invalid")

    async def scenario():
        assert not await _continue(w.manager, w.owner)
        assert not w.calls
        w.complete()
        await _continue(w.manager, w.owner)
        assert w.delivered == ["child-1 result"]
        assert w.actors[0]["level"] == "owner" and not w.actors[0]["channel"]
        assert not w.manager.claim_pending_subagent_notifications(w.owner, "unrelated")
        assert len(w.manager._load_pending_subagent_results(w.owner)) == 2
    w.run(scenario())


def test_busy_parent_retries_then_consumes_late_results_once(wakeup):
    from agent_subagent_notifications import _continue
    w = wakeup
    w.complete()
    w.complete("child-2")
    w.admission["busy"] = True

    async def scenario():
        accepted = asyncio.create_task(_continue(w.manager, w.owner))
        await asyncio.sleep(.6)
        assert not accepted.done()
        assert w.calls == []
        assert w.manager.has_pending_subagent_notifications(w.owner)
        w.admission["busy"] = False
        assert await asyncio.wait_for(accepted, 5) is False
        assert await _continue(w.manager, w.owner) is False

    w.run(scenario())
    assert len(w.calls) == 1
    assert w.calls[0][0] == w.owner
    assert w.calls[0][1]["run_id"].startswith("control-")
    assert sorted(w.delivered) == ["child-1 result", "child-2 result"]
    assert not w.manager.has_pending_subagent_notifications(w.owner)
    assert sum(event["type"] == "user" for event in w.manager._load_ui_events_for_active_runtime(w.owner)) == 1
    assert not w.admission["busy"]


def test_children_finishing_after_separate_continuations_and_newer_user_turn_still_wake_parent(wakeup):
    from agent_subagent_notifications import _continue
    w = wakeup

    async def scenario():
        w.complete()
        await _continue(w.manager, w.owner)
        w.complete("child-2")
        await _continue(w.manager, w.owner)
        # A background child spawned in an earlier turn that finishes after a newer
        # user turn still belongs to this conversation and must wake the parent.
        w.manager.append_ui_event(w.owner, {"type": "user", "content": "new task"})
        w.manager.append_ui_event(w.owner, {"type": "final", "content": "new answer", "run_id": "new-run"})
        w.complete("cross-turn-child")
        assert await _continue(w.manager, w.owner) is False
        # An anchor pointing past the visible tail (truncated history) must stay skipped.
        w.manager.append_pending_subagent_result(w.owner, {
            "actor": {"level": "owner"},
            "agent_id": "truncated-child",
            "run_id": "truncated-run",
            "parent_run_id": "parent-run",
            "status": "completed",
            "result": "truncated result",
            "after_final_index": 999,
        })
        assert await _continue(w.manager, w.owner) is False

    w.run(scenario())
    assert len(w.calls) == 3
    assert w.delivered == ["child-1 result", "child-2 result", "cross-turn-child result"]
    assert w.manager.has_pending_subagent_notifications(w.owner)


def test_result_arriving_during_wakeup_gets_another_run_without_replaying_consumed_results(wakeup, monkeypatch):
    import agent_loop
    from agent_subagent_notifications import _continue
    w = wakeup
    original = agent_loop.astream_events_continuation

    async def continuation(sid, **kwargs):
        async for event in original(sid, **kwargs):
            if len(w.calls) == 1:
                await asyncio.to_thread(w.complete, "late-child")
            yield event

    monkeypatch.setattr(agent_loop, "astream_events_continuation", continuation)
    w.complete()

    async def scenario():
        assert await _continue(w.manager, w.owner) is True
        assert await _continue(w.manager, w.owner) is False

    w.run(scenario())
    assert len(w.calls) == 2
    assert w.delivered == ["child-1 result", "late-child result"]
    assert not w.manager.has_pending_subagent_notifications(w.owner)


@pytest.mark.parametrize("blocked", ["stopped", "archived", "human"])
def test_stop_archive_and_pending_human_interactions_block_automatic_generation(wakeup, blocked):
    from agent_subagent_notifications import _continue
    w = wakeup
    w.complete()
    if blocked == "archived":
        metadata = w.manager._load_metadata(w.owner)
        metadata["archived"] = True
        w.manager._save_metadata(w.owner, metadata)
    else:
        w.admission[blocked] = True
    assert w.run(_continue(w.manager, w.owner)) is (blocked == "human")
    assert w.calls == []
    assert w.manager.has_pending_subagent_notifications(w.owner)
    assert not w.released
    if blocked == "human":
        w.admission["human"] = 0
        w.run(_continue(w.manager, w.owner))
        assert len(w.calls) == 1


@pytest.mark.parametrize("outcome", ["error", "no-progress"])
def test_failed_or_empty_automatic_run_does_not_retry_the_same_batch(wakeup, monkeypatch, outcome):
    import agent_loop
    from agent_subagent_notifications import _continue
    w = wakeup
    w.complete()
    attempts = []

    async def failure(sid, **kwargs):
        attempts.append(sid)
        if outcome == "error":
            raise RuntimeError("model unavailable")
        yield {"type": "status", "content": "hook paused"}

    monkeypatch.setattr(agent_loop, "astream_events_continuation", failure)

    async def scenario():
        assert await _continue(w.manager, w.owner) is False
        assert await _continue(w.manager, w.owner) is False
        assert len(attempts) == 1
        assert w.manager.has_pending_subagent_notifications(w.owner)
        w.complete("child-2")
        await _continue(w.manager, w.owner)

    w.run(scenario())
    assert len(attempts) == 2
    assert not w.admission["busy"]


def test_runner_recovers_pending_and_accepts_worker_thread_results_without_browser(wakeup):
    import agent_subagent_notifications as notifications
    w = wakeup
    w.complete("persisted")
    w.admission["busy"] = True

    async def until(predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(.02)
        await asyncio.wait_for(wait(), 4)

    async def scenario():
        await notifications.start_runner(w.manager)
        try:
            await until(lambda: any(op['session_id'] == w.owner and op['status'] == 'queued'
                                    for op in w.control.store.operations()))
            assert w.calls == []
            w.admission["busy"] = False
            await until(lambda: len(w.calls) == 1 and not w.admission["busy"])
            await asyncio.to_thread(w.complete, "worker-thread-child")
            await until(lambda: len(w.calls) == 2 and not w.admission["busy"])
        finally:
            await notifications.stop_runner()
        assert not notifications._pending
        assert notifications._runner is None

    w.run(scenario())
    assert w.delivered == ["persisted result", "worker-thread-child result"]


def test_observer_shutdown_keeps_accepted_wakeup_backend_shutdown_releases_it(wakeup, monkeypatch):
    import agent_loop
    import agent_subagent_notifications as notifications
    w = wakeup

    async def scenario():
        started = threading.Event()

        async def waiting(sid, **kwargs):
            started.set()
            while not kwargs["should_stop"](sid):
                await asyncio.sleep(.01)
            if False:
                yield {}

        monkeypatch.setattr(agent_loop, "astream_events_continuation", waiting)
        w.complete()
        await notifications.start_runner(w.manager)
        assert await asyncio.to_thread(started.wait, 4)
        await notifications.stop_runner()
        assert w.admission["busy"]  # Only the observation task disconnected.
        await w.control.close()
        assert not w.admission["busy"]
        assert len(w.released) == 1
        assert w.manager.has_pending_subagent_notifications(w.owner)

    w.run(scenario())
