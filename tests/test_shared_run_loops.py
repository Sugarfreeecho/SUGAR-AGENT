"""Session scheduling must preserve ownership and context across loop boundaries."""
import asyncio
from contextvars import ContextVar
from pathlib import Path
import sys
import threading

import pytest

APP = str(Path(__file__).resolve().parents[1] / "app")
if APP not in sys.path:
    sys.path.insert(0, APP)

import agent_async_runtime as runtime
from background_tools import run_react_worker
from session_control import configuration as cfg
from session_control.resources import ControlResources
from tests.test_session_control import composed as composed


@pytest.fixture(autouse=True)
def cleanup(monkeypatch):
    monkeypatch.setenv("MYAGENT_SHARED_RUN_LOOPS", "1")
    monkeypatch.setenv("MYAGENT_CONTROL_RUN_WORKERS", "0")
    monkeypatch.setenv("MYAGENT_CONTROL_RUN_PER_SOURCE", "0")
    yield
    runtime.shutdown_runs(wait=True)


def test_fifty_mixed_runs_share_loops_without_sharing_identity():
    resources = ControlResources()
    loops, react_loops, arrived = set(), set(), set()
    request = ContextVar("incoming")
    gate = asyncio.Event()

    def check(sid):
        assert cfg.active_config(sid)["model_profile_id"] == sid
        assert cfg._principal_context.get() == sid
        assert cfg._authority_check.get()() == sid
        assert request.get() == sid

    async def react(sid):
        react_loops.add(asyncio.get_running_loop())
        arrived.add(sid)
        if len(arrived) == 50:
            gate.set()
        await asyncio.wait_for(gate.wait(), 4)
        check(sid)
        await asyncio.to_thread(check, sid)
        return sid

    async def consume(sid):
        loops.add(asyncio.get_running_loop())
        check(sid)
        answer = await run_react_worker(lambda: react(sid))
        check(sid)
        return answer

    async def exercise():
        ids = [f"turn-{i}" for i in range(50)]
        tasks = []
        for i, sid in enumerate(ids):
            request.set(sid)
            with cfg.runtime_scope(sid, {"model_profile_id": sid}, lambda key=sid: key, sid):
                if i % 2:
                    tasks.append(resources.runtime.try_submit("im", consume, sid))
                else:
                    future = runtime.submit_desktop(lambda key=sid: consume(key), sid)
                    tasks.append(asyncio.wrap_future(future))
        assert await asyncio.gather(*tasks) == ids
        assert arrived == set(ids)
        assert len(loops) == len(react_loops) == 1
        assert loops.isdisjoint(react_loops) and asyncio.get_running_loop() not in loops
        assert resources.runtime.snapshot()["outstanding"] == 0
        assert resources.runtime._executor is None

    try:
        asyncio.run(exercise())
    finally:
        resources.close()


def test_cancelled_im_waiter_keeps_slot_until_owner_releases(monkeypatch):
    monkeypatch.setenv("MYAGENT_CONTROL_RUN_WORKERS", "2")
    monkeypatch.setenv("MYAGENT_CONTROL_RUN_PER_SOURCE", "1")
    resources = ControlResources()
    pool = resources.runtime
    started, release, done = threading.Event(), threading.Event(), threading.Event()

    async def worker():
        try:
            started.set()
            assert await asyncio.to_thread(release.wait, 3)
        finally:
            done.set()

    async def exercise():
        first = pool.try_submit("a", worker)
        assert await asyncio.to_thread(started.wait, 1)
        first.cancel()
        await asyncio.sleep(.01)
        assert pool.try_submit("a", worker) is None
        second = pool.try_submit("b", worker)
        assert pool.try_submit("c", worker) is None
        assert pool.snapshot()["owners"] == {"a": 1, "b": 1}
        release.set()
        await second
        for _ in range(100):
            if not pool.snapshot()["outstanding"]:
                break
            await asyncio.sleep(.01)
        assert done.is_set() and pool.snapshot()["outstanding"] == 0

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        resources.close()


@pytest.mark.parametrize("shared", ["0", "1"])
def test_desktop_detachment_and_loop_recreation(monkeypatch, shared):
    monkeypatch.setenv("MYAGENT_SHARED_RUN_LOOPS", shared)
    entered, finish, settled = threading.Event(), threading.Event(), threading.Event()

    async def worker():
        entered.set()
        try:
            assert await asyncio.to_thread(finish.wait, 3)
            return "delivered"
        finally:
            settled.set()

    async def attach():
        future = runtime.submit_desktop(worker, "desktop")
        assert await asyncio.to_thread(entered.wait, 1)
        return future

    result = asyncio.run(attach())
    assert not result.cancel()
    runtime.shutdown_runs()
    try:
        # A new generation can start while the previous run drains.
        next_turn = runtime.submit_desktop(lambda: asyncio.sleep(0, result="next"), "next")
        assert next_turn.result(2) == "next"
        assert not settled.is_set()
    finally:
        finish.set()
    assert result.result(2) == "delivered" and settled.is_set()


def test_im_receipt_is_durable_before_final(composed):
    from tests.test_session_control import new_session, rpc
    c = composed
    original = c.service.deps.astream_events
    release = threading.Event()

    async def stream(*args, **kwargs):
        async for row in original(*args, **kwargs):
            if row["type"] == "user":
                yield {"protocol": "runtime_v2", "skip_ui": True, "runtime_event": {
                    "type": "user_turn_committed", "payload": {"operation_id": kwargs["user_operation_id"]}}}
                assert await asyncio.to_thread(release.wait, 3)
            else:
                yield row

    async def exercise():
        c.service.deps.astream_events = stream
        try:
            sid = await new_session(c)
            result = await rpc(c, "session.send", {"session_id": sid, "message": "hello"})
            oid = result.json()["operation_id"]
            for _ in range(200):
                item = c.store.get_operation(oid)
                if item["delivery"] == "committed":
                    break
                await asyncio.sleep(.01)
            assert item["delivery"] == "committed" and item["status"] == "running"
            release.set()
            await rpc(c, "operation.wait", {"id": oid, "timeout": 3})
            assert c.store.get_operation(oid)["status"] == "succeeded"
        finally:
            release.set()
            await c.control.close()

    asyncio.run(exercise())
