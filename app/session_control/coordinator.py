"""Shared admission owner for HTTP, transports, workflows and plugin workers."""
from __future__ import annotations

import asyncio
import logging
import threading

logger = logging.getLogger(__name__)


async def reserve_start_async(reserve_fn, release_fn, session_id, run_id="", *, pool=None):
    """Run a blocking chat-start reservation off-loop and release on cancellation.

    Cancellation cannot stop a reservation already inside a file/host lock.
    Transfer token ownership under a lock so a cancelled caller never orphans a
    busy reservation regardless of whether the worker runs in ``pool`` or
    ``asyncio.to_thread``.
    """
    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    state = {"cancelled": False, "token": None, "released": False}

    def run_reserve():
        token = reserve_fn(session_id, run_id)
        with lock:
            cancelled = state["cancelled"]
            if not cancelled:
                state["token"] = token
                return token
            state["released"] = True
        if token:
            try:
                release_fn(session_id, token)
            except Exception:
                logger.debug("Cancelled chat reservation cleanup failed: %s", session_id, exc_info=True)
            try:
                loop.call_soon_threadsafe(lambda: None)
            except RuntimeError:
                pass
        return None

    coro = pool.run("@reservation", run_reserve) if pool else asyncio.to_thread(run_reserve)
    reservation = asyncio.create_task(coro)
    try:
        return await asyncio.shield(reservation)
    except asyncio.CancelledError:
        with lock:
            state["cancelled"] = True
            token = state["token"]
            already_released = state["released"]
            if token and not already_released:
                state["released"] = True

        def _consume_late_error(task: asyncio.Task) -> None:
            if not task.cancelled():
                try:
                    task.exception()
                except Exception:
                    pass

        reservation.add_done_callback(_consume_late_error)
        if token and not already_released:
            try:
                release_fn(session_id, token)
            except Exception:
                logger.debug("Cancelled chat reservation cleanup failed: %s", session_id, exc_info=True)
        raise


class SessionExecutionCoordinator:
    def __init__(self, dependencies):
        self.dependencies = dependencies

    def reserve(self, session_id, run_id=""):
        return self.dependencies.reserve_start(session_id, run_id)

    def release(self, session_id, token=""):
        self.dependencies.release_start(session_id, token)

    async def reserve_async(self, session_id, run_id="", *, pool=None):
        return await reserve_start_async(
            self.reserve,
            self.release,
            session_id,
            run_id,
            pool=pool,
        )
