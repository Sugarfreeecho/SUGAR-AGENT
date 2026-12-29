"""Thread-safe submission to lazy, independently owned asyncio loops."""
from __future__ import annotations

import asyncio
from concurrent.futures import Future
import contextvars
import os
import threading


def enabled(key):
    return os.getenv(key, "1").strip().lower() not in {"0", "no", "false", "off"}


class _Runner:
    def __init__(self, name, cleanup):
        self.cleanup = cleanup
        self.tasks = set()
        self.stopping = False
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._main, name=name, daemon=True)
        self.thread.start()
        self.ready.wait()
        if not hasattr(self, "loop"):
            raise RuntimeError(f"Could not start {name}")

    def _main(self):
        async def serve():
            self.loop = asyncio.get_running_loop()
            self.idle = asyncio.Event()
            self.ready.set()
            await self.idle.wait()
            if self.cleanup:
                await self.cleanup()

        try:
            asyncio.run(serve())
        finally:
            self.ready.set()

    def drain(self):
        self.stopping = True
        if not self.tasks:
            self.idle.set()

    def start(self, factory, result, cancellable):
        # Session ownership survives a disconnected caller. A running slot is
        # released only after its finally blocks, like a ThreadPoolExecutor.
        if result.cancelled() or (not cancellable and not result.set_running_or_notify_cancel()):
            return

        async def run():
            return await factory()

        task = self.loop.create_task(run())
        self.tasks.add(task)

        def finished(done):
            self.tasks.discard(done)
            if self.stopping and not self.tasks:
                self.idle.set()
            # For network I/O a caller may have cancelled during cleanup.
            error = asyncio.CancelledError() if done.cancelled() else done.exception()
            if cancellable and not result.set_running_or_notify_cancel():
                return
            if error is None:
                result.set_result(done.result())
            else:
                result.set_exception(error)

        task.add_done_callback(finished)
        if cancellable:
            def cancel(future):
                if future.cancelled() and not task.done():
                    try:
                        self.loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        pass  # The task completed and its owner closed.
            result.add_done_callback(cancel)


class SharedLoop:
    """A generation drains before its loop-bound clients and executor close."""
    def __init__(self, name, cleanup=None):
        self.name = name
        self.cleanup = cleanup
        self._lock = threading.Lock()
        self._runner = None

    def submit(self, factory, *, cancellable=False):
        result = Future()
        with self._lock:
            if self._runner is None:
                self._runner = _Runner(self.name, self.cleanup)
            runner = self._runner
            # call_soon_threadsafe carries the submitter's ContextVars.
            runner.loop.call_soon_threadsafe(runner.start, factory, result, cancellable)
        return result

    def shutdown(self, *, wait=False):
        with self._lock:
            runner, self._runner = self._runner, None
            if runner:
                runner.loop.call_soon_threadsafe(runner.drain, context=contextvars.Context())
        if wait and runner and runner.thread is not threading.current_thread():
            runner.thread.join()


sessions = SharedLoop("myagent-sessions")
# A run can finish while a tool adopted by execution services still needs its
# event loop. Keep that lifecycle independent of the desktop/IM consumer.
react = SharedLoop("myagent-react")


def shared_runs():
    return enabled("MYAGENT_SHARED_RUN_LOOPS")


def submit_desktop(factory, name):
    if shared_runs():
        return sessions.submit(factory)
    context = contextvars.copy_context()
    result = Future()

    def run():
        if result.set_running_or_notify_cancel():
            try:
                result.set_result(asyncio.run(factory()))
            except BaseException as exc:
                result.set_exception(exc)

    threading.Thread(target=context.run, args=(run,), name=name, daemon=True).start()
    return result


def shutdown_runs(*, wait=False):
    sessions.shutdown(wait=wait)
    react.shutdown(wait=wait)
