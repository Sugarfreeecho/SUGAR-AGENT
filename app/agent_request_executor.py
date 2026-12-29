"""Dispatch model calls without tying up a worker thread per HTTP stream."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
import os
import threading


_guard = threading.Lock()
_executor: ThreadPoolExecutor | None = None


def _request_executor() -> ThreadPoolExecutor:
    global _executor
    with _guard:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=min(32, (os.cpu_count() or 1) + 4),
                thread_name_prefix="myagent-llm-request",
            )
        return _executor


async def run_request_worker(function, /, *args, trace=None, **kwargs):
    """Preserve to_thread context, cancellation and exceptions on a separate pool."""
    return await _dispatch(function, args, kwargs, trace, None)


async def run_model_request(client, function, /, *args, trace=None, **kwargs):
    """Select once, before any send. Never replay a failed async request here."""
    import agent_async_http
    return await _dispatch(function, args, kwargs, trace, agent_async_http.route_for(client))


async def _dispatch(function, args, kwargs, trace, selected):
    if trace is not None:
        trace.mark("worker_dispatch_entered")

    def call():
        if trace is not None:
            trace.mark("worker_entered")
        from agent_request_timing import send_path_scope
        with send_path_scope("request_worker"):
            return function(*args, **kwargs)

    if trace is not None:
        trace.mark("worker_submitted")
    lane = None
    if selected is not None:
        import agent_async_http
        lane = selected.websocket_lane
        if lane is None or not lane.acquire(blocking=False):
            return await agent_async_http.run(call)
    try:
        future = _request_executor().submit(contextvars.copy_context().run, call)
    except BaseException:
        if lane is not None:
            lane.release()
        raise
    if lane is not None:
        future.add_done_callback(lambda _: lane.release())
    return await asyncio.wrap_future(future)


def shutdown_request_executor(*, wait=False) -> None:
    """Cancel queued requests at shutdown; active workers keep their caller's abort path."""
    global _executor
    import agent_async_http
    agent_async_http.shutdown(wait=wait)
    with _guard:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=wait, cancel_futures=True)
