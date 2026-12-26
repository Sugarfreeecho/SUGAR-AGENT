"""Server-owned parent wakeups for completed background subagents."""
from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)
_runner = None
_loop = None
_manager = None
_pending = set()
_failed_batches = {}
_scheduled_handles = set()


def notify_pending(manager, owner, *, delay: float = 0.0):
    """Called after persistence, including from the subagent's worker loop.

    When ``delay > 0``, the timer is armed on the long-lived notification loop
    rather than the caller's loop, so ephemeral worker loops (such as WebUI
    ``/chat`` threads using ``asyncio.run``) cannot drop the wakeup on exit.
    """
    loop = _loop
    if manager is not _manager or loop is None or loop.is_closed():
        return
    delay_sec = max(0.0, float(delay or 0.0))
    try:
        def wake():
            if manager is not _manager or _loop is not loop:
                return
            _pending.add(str(owner))
            if _runner:
                _runner.wake()

        if delay_sec > 0.0:
            def schedule():
                if manager is not _manager or _loop is not loop:
                    return
                handle = None

                def fire():
                    if handle is not None:
                        _scheduled_handles.discard(handle)
                    wake()

                handle = loop.call_later(delay_sec, fire)
                _scheduled_handles.add(handle)

            loop.call_soon_threadsafe(schedule)
        else:
            loop.call_soon_threadsafe(wake)
    except RuntimeError:
        pass  # The application is shutting down.


def _batches(rows):
    """Group durable result IDs by identity, preserving completion order."""
    from session_permissions import subagent_actor_snapshot, turn_identity
    groups = {}
    for row in rows:
        actor = subagent_actor_snapshot(row.get("actor"))
        result_id = row.get("result_id")
        if not actor or actor["level"] == "stranger" or not result_id:
            # Legacy/invalid results stay available for manual owner review.
            continue
        key = turn_identity(actor)
        groups.setdefault(key, (actor, set()))[1].add(str(result_id))
    return [(actor, frozenset(ids)) for actor, ids in groups.values()]


def _next_batch(sid, rows, *, finished=frozenset()):
    # A failed wakeup must not block the next actor. New rows for the same
    # actor change the batch and permit one new attempt.
    batches = _batches(rows)
    failed = {ids for _, ids in batches
              if ids <= finished or ids in _failed_batches.get(sid, ())}
    if failed:
        _failed_batches[sid] = failed
    else:
        _failed_batches.pop(sid, None)
    return next(((actor, ids) for actor, ids in batches if ids not in failed), None)


async def _continue(manager, owner, *, wait=True, io=None):
    """Submit one durable wakeup per pending result batch."""
    from session_control.public import host_client, stable_key, register_source_lifecycle
    from session_control.errors import ControlError
    async def read(function, *args):
        return await io.run("@runtime/subagents", function, *args) if io else await asyncio.to_thread(function, *args)
    meta = await read(manager._load_metadata, owner)
    if not meta or meta.get("archived") or manager.is_interrupt_requested(owner):
        return False
    rows = await read(manager.prepare_pending_subagent_continuation, owner)
    selected = _next_batch(owner, rows)
    if not selected:
        return False
    actor, batch = selected

    def before(sid, _run_id, request):
        from session_permissions import same_subagent_actor
        expected = frozenset(request["_subagent_batch"])
        for current, ids in _batches(manager.prepare_pending_subagent_continuation(sid)):
            if ids & expected and same_subagent_actor(current, request["_subagent_actor"]):
                return
        raise ControlError("intent_obsolete", "Child results were consumed or changed", status=409)

    def after(sid, _run_id, operation):
        remaining = manager.prepare_pending_subagent_continuation(sid)
        accepted = frozenset(operation["request"]["_subagent_batch"])
        if _next_batch(sid, remaining, finished=accepted):
            notify_pending(manager, sid)
    register_source_lifecycle("@runtime/subagents", before=before, after=after)
    continue_params = {
        "session_id": owner,
        "_respect_stop": True,
        "_continuation_source": "subagent-results",
        "_require_pending_subagents": True,
        "_subagent_batch": sorted(batch),
        "_subagent_actor": actor,
    }
    client = host_client("@runtime/subagents", session_ids=[owner], runtime=True,
        capabilities=["session.continue", "operation.cancel"])
    key = stable_key("subagent-wakeup", [owner, actor, sorted(batch)])
    try:
        operation = await client.call("session.continue", continue_params, key=key, coalesce=True)
        if not wait:
            if operation["status"] in {"failed", "unknown", "stopped", "cancelled", "interrupted"}:
                if _next_batch(owner, rows, finished=batch):
                    notify_pending(manager, owner)
            return False
        if operation["status"] == "queued" and client.service.callbacks.get("pending_human", lambda _: 0)(owner):
            return True  # Backend now owns the queued wakeup.
        await client.wait(operation["operation_id"])
        remaining = await read(manager.prepare_pending_subagent_continuation, owner)
        # Admission can coalesce onto an earlier operation for this session.
        # Only suppress retries for a batch that actually got a chance to run.
        accepted = await client.find(key) if remaining else None
        return bool(_next_batch(owner, remaining, finished=batch if accepted else frozenset()))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if getattr(exc, "code", "") in {"queue_full", "work_pool_full"}:
            _pending.add(owner)
            return False
        log.exception("background subagent continuation failed: %s", owner)
        if _next_batch(owner, rows, finished=batch):
            notify_pending(manager, owner)
        return False


async def start_runner(manager):
    global _runner, _loop, _manager
    await stop_runner()
    _loop = asyncio.get_running_loop()
    _manager = manager

    from session_control.public import host_monitors
    from session_control.monitors import MonitorKey
    hub = await host_monitors()
    state = {"next_scan": 0.}
    def discover(rows):
        return [str(row["id"]) for row in rows
                if row.get("id") and manager.has_pending_subagent_notifications(row["id"])]
    async def tick():
        if time.monotonic() >= state["next_scan"]:
            rows = await hub.sessions(manager)
            _pending.update(await hub.resources.io.run("@runtime/subagents", discover, rows))
            state["next_scan"] = time.monotonic() + 30.
        for owner in list(_pending)[:32]:
            _pending.discard(owner)
            try:
                await _continue(manager, owner, wait=False, io=hub.resources.io)
            except Exception:
                _pending.add(owner)
                log.exception("subagent wakeup admission failed: %s", owner)
        if _pending and _runner:
            _runner.wake_in(.5)
    _runner = hub.subscribe(MonitorKey.make("subagent-results", str(manager.sessions_dir), namespace="@runtime/subagents"),
        "@runtime/subagents", tick, interval=30., events=("subagent_finished", "subagent_failed", "run_finished", "run_failed", "run_interrupted", "interaction_resolved"))


async def stop_runner():
    global _runner, _loop, _manager
    _loop = _manager = None
    for handle in list(_scheduled_handles):
        try:
            handle.cancel()
        except Exception:
            pass
    _scheduled_handles.clear()
    subscription = _runner
    _runner = None
    if subscription:
        await subscription.close()
    _pending.clear()
    _failed_batches.clear()
