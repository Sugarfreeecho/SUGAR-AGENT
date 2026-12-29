import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


@pytest.fixture(autouse=True)
def _clean_registry(monkeypatch):
    import background_tools
    from execution_services import jobs, shell

    monkeypatch.setattr(jobs, "_SERVICE", None)
    # Exercise compatibility without the execution plugin unless the test
    # explicitly installs an isolated job service.
    monkeypatch.setattr(shell, "jobs_enabled", lambda: False)

    background_tools.configure_committer(None)
    yield
    background_tools.configure_committer(None)
    background_tools._running.clear()


def test_execution_scope_forwards_then_isolates_state_and_emit():
    import background_tools

    emitted = []

    async def emit(event):
        emitted.append(event)

    live = {"session_id": "s", "stream_events": [], "llm_history": ["h"]}
    scope = background_tools.execution_scope(
        live, emit, tool_call={"name": "web_fetch", "id": "c1", "args": {}})
    state = scope.state
    state["scratch_only"] = 1
    assert live["scratch_only"] == 1, "attached scope must behave like the live state"

    scope.detach()

    state["scratch_only"] = 2
    state["stream_events"].append({"type": "status"})
    state.pop("_pending_human_request", None)
    assert live["scratch_only"] == 1
    assert live["stream_events"] == []
    assert state.get("_background_tool") is True
    assert asyncio.run(scope.emit({"type": "status"})) is None
    assert emitted == []


def test_scoped_state_keeps_history_lists_independent():
    import background_tools

    live = {"session_id": "s", "llm_history": [1], "work_messages": [2], "stream_events": []}
    scope = background_tools.execution_scope(live, None, tool_call={"name": "t", "id": "c"})
    scope.detach()
    scope.state["llm_history"].append(3)
    scope.state["work_messages"].append(4)
    assert live["llm_history"] == [1]
    assert live["work_messages"] == [2]


def test_note_lines_report_status_and_truncate():
    import background_tools

    rows = [
        {"tool": "web_fetch", "args": {"url": "https://example.com"}, "status": "completed",
         "result": "ok"},
        {"tool": "grep", "args": {}, "status": "failed",
         "result": "x" * (background_tools.NOTE_RESULT_LIMIT + 10)},
    ]
    lines = background_tools.note_lines(rows)
    assert "web_fetch" in lines[0] and "已完成" in lines[0]
    assert lines[0].endswith("\nok")
    assert "失败" in lines[1]
    assert lines[1].endswith("完整结果见工具记录）")


def test_claim_notes_is_one_shot_and_restorable(tmp_path):
    import background_tools

    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    background_tools._write_pending_note(session_dir, {"tool": "t", "status": "completed", "result": "r"})
    rows = background_tools.claim_notes("sess", session_dir)
    assert len(rows) == 1
    assert background_tools.claim_notes("sess", session_dir) == []
    background_tools.restore_notes(session_dir, rows)
    assert len(background_tools.claim_notes("sess", session_dir)) == 1


def test_claim_notes_keeps_a_running_call_registered(tmp_path):
    import background_tools

    session_dir = tmp_path / "sess-live"
    session_dir.mkdir()
    committed = []

    async def committer(session_id, event):
        committed.append(event)

    background_tools.configure_committer(committer)

    async def scenario():
        loop = asyncio.get_running_loop()
        task = loop.create_future()
        scope = background_tools.execution_scope(
            {}, None, tool_call={"name": "grep", "id": "c-live"})
        assert background_tools.register(
            session_id="sess-live", run_id="r", session_dir=session_dir,
            scope=scope, task=task)
        # The next round runs while the tool is still going: claiming must not
        # discard the ownership that produces the eventual result.
        assert background_tools.claim_notes("sess-live", session_dir) == []
        assert background_tools.is_backgrounded("sess-live", "c-live")
        task.set_result({"type": "tool", "tool_name": "grep", "tool_args": {},
                         "tool_id": "c-live", "result": "hit",
                         "tool_detail_llm": "hit", "tool_detail_ui": "hit"})
        for _ in range(50):
            await asyncio.sleep(0.01)
            if committed:
                break

    asyncio.run(scenario())
    assert committed and committed[0]["tool_call_id"] == "c-live"


def test_close_unfinished_calls_uses_background_text():
    from runtime_v2.execution_journal import close_unfinished_calls
    from agent_messages import AssistantMessage

    message = AssistantMessage(
        content="",
        tool_calls=[{"id": "a", "name": "web_fetch", "args": {}},
                    {"id": "b", "name": "run_shell", "args": {}}],
    )
    _out, added = close_unfinished_calls([message], [], background_ids={"a"})
    texts = {row.tool_call_id: str(row.content) for row in added}
    assert "转入后台继续执行" in texts["a"]
    assert "用户追问打断" in texts["b"]


@pytest.mark.parametrize("streaming,managed,waiting", [
    pytest.param(False, False, False, id="direct-batch"),
    pytest.param(True, False, False, id="direct-stream"),
    pytest.param(False, True, False, id="managed-batch"),
    pytest.param(True, True, False, id="managed-stream"),
    pytest.param(False, False, True, id="waiting-for-workspace"),
])
def test_interrupt_hands_running_shell_to_background(monkeypatch, tmp_path, streaming, managed, waiting):
    """Run a real process and release it only after the next model request."""
    import threading
    import uuid
    import agent_loop as agent
    import agent_tools
    import background_tools
    from execution_services import jobs, shell
    import security.runtime as security
    from runtime_v2.execution_journal import ExecutionJournal
    from tests.test_compaction_steer_deferral import _make_turn, _patch_minimal_react_harness

    sid = str(uuid.uuid4())
    script = tmp_path / "background_fixture.py"
    script.write_text(
        "from pathlib import Path\nimport time\n"
        "print('before-steer', flush=True)\n"
        "root = Path(__file__).parent\n(root / 'started').touch()\n"
        "while not (root / 'release').exists(): time.sleep(0.02)\n"
        "print('shell-finished-once')\n", encoding="utf-8")
    call = {"id": "cmd", "index": 0, "name": "run_shell",
            "args": {"command": f'python "{script.as_posix()}"', "timeout_ms": 20000}}
    turns = [_make_turn(tool_calls=[call]), _make_turn("continued")]
    definitions = [d for d in agent_tools.OPENAI_TOOL_DEFINITIONS
                   if d.get("function", {}).get("name") == "run_shell"]
    control, calls = _patch_minimal_react_harness(
        monkeypatch, tmp_path, sid, turns=turns, runtime_v2_primary=True)
    monkeypatch.setattr(agent_tools, "OPENAI_TOOL_DEFINITIONS", definitions)
    monkeypatch.setattr(agent, "WORK_DIR", tmp_path)
    monkeypatch.setattr(agent, "session_work_root", lambda meta: tmp_path)
    monkeypatch.setattr(security, "session_permission_mode", lambda sid: security.PermissionMode.FULL_ACCESS)
    service = jobs.ExecutionService()
    monkeypatch.setattr(jobs, "_SERVICE", service)
    monkeypatch.setattr(shell, "jobs_enabled", lambda: managed)
    lease_wait = asyncio.Event()
    if waiting:
        import workspace_lease_policy as leases

        async def wait_for_lease(lock):
            lease_wait.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(leases, "workspace_write_lock", lambda meta, tool: threading.Lock())
        monkeypatch.setattr(leases, "acquire_workspace_write_lock", wait_for_lease)
    monkeypatch.setattr(agent, "estimate_full_input_tokens_for_messages",
                        lambda *a, **kw: (100, "local_calculated") if kw.get("return_source") else 100)
    monkeypatch.setattr(agent, "estimate_full_input_tokens_for_llm_history", lambda *a, **kw: 100)
    monkeypatch.setattr(agent, "estimate_hybrid_input_tokens_for_llm_history", lambda *a, **kw: (100, "local_calculated"))
    end_stream = threading.Event()

    def worker(queue, client, model, messages, **kwargs):
        calls.append(list(messages))
        if len(calls) == 1:
            queue.put(("tool_call_delta", {"index": 0, "id": "cmd", "name_delta": "run_shell",
                                          "arguments_delta": json.dumps(call["args"])}))
            end_stream.wait(12)
        else:
            queue.put(("turn", turns[1]))
        queue.put(None)

    if streaming:
        monkeypatch.setattr(agent, "EXECUTOR_STREAM", True)
        monkeypatch.setattr(agent, "run_chat_completion_stream_worker", worker)

    journal = ExecutionJournal(tmp_path)
    journal.log.append(sid, "user_turn_committed", {"content": "initial"}, run_id="run-1")
    events, results = [], []

    async def emit(event):
        events.append(event)
        journal.record(sid, {"run_id": "run-1", **event})

    async def commit(session_id, event):
        journal.record(session_id, event)
        results.append(event)

    background_tools.configure_committer(commit)
    state = {"session_id": sid, "_runtime_v2_run_id": "run-1", "_steer_control": control,
             "user_input": "initial", "key_context": "", "llm_calls": [], "stream_events": []}
    for field in ("work_messages", "llm_history", "dialogue"):
        state[field] = [agent.UserMessage(content="initial")]

    def row():
        records = [r for r in journal.read(sid)["execution_records"] if r.get("tool_call_id") == "cmd"]
        assert len(records) == 1
        return records[0]

    async def scenario():
        run = asyncio.create_task(agent._react_node_replanning(state, emit=emit))
        try:
            while not lease_wait.is_set() and not (tmp_path / "started").exists():
                if run.done():
                    await run
                    pytest.fail(str([e.get("result") for e in events if e["type"] == "tool_call"]))
                await asyncio.sleep(0.02)
            if managed:
                original, = service.jobs.values()
                assert not original.visible and original.pid
                pid = original.pid
            agent.enqueue_session_steer(sid, "continue now", mode="interrupt", client_id="steer")
            control.abort("steer")
            end_stream.set()
            assert (await run)["final_response"] == "continued"
            assert len(calls) == 2 and any("continue now" in str(m.content) for m in calls[1])
            if waiting:
                assert lease_wait.is_set() and not (tmp_path / "started").exists()
                assert not background_tools.is_backgrounded(sid, "cmd")
                assert not any(e.get("background_execution") or e.get("executed") for e in events)
                return
            assert any(e.get("preserve_tool_call_ids") == ["cmd"] for e in events)
            assert not results
            pending = row()
            if managed:
                job, = await service.call(service.list_jobs, sid)
                assert job["id"] == original.id and job["pid"] == pid
                assert pending["background_job_id"] == job["id"]
                assert pending["status"] == "completed" and job["status"] == "running"
                assert any(job["id"] in str(m.content) for m in calls[1])
                assert any(e.get("background_job_ids") == {"cmd": job["id"]} for e in events)
            else:
                assert any("转入后台" in str(m.content) for m in calls[1])
                assert pending["status"] == "background" and pending["background_execution"]
        finally:
            end_stream.set()
            (tmp_path / "release").touch()
            if not run.done():
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
        if managed:
            output = await service.call(service.output, sid, original.id, True, 5000, offset=0)
            assert output["job"]["status"] == "completed" and output["job"]["exit_code"] == 0
            assert output["text"].count("before-steer") == output["text"].count("shell-finished-once") == 1
            assert len(await service.call(service.notices, sid)) == 1
            from execution_services.integration import consume_notices
            notes = []
            assert await consume_notices(state, lambda _, message: notes.append(message.content))
            assert not await consume_notices(state, lambda _, message: notes.append(message.content))
            assert len(notes) == 1 and original.id in notes[0] and "job_output" in notes[0]
            assert not results and row()["result"] == pending["result"]
            assert "shell-finished-once" not in pending["result"]
            assert not background_tools.pending_exists(tmp_path / sid)
            return
        while not results:
            await asyncio.sleep(0.02)
        done = row()
        assert done["execution_id"] == pending["execution_id"]
        assert done["status"] == "completed" and done["background_execution"]
        assert len(results) == 1 and "shell-finished-once" in done["result"]
        assert done["tool_status"]["exit_code"] == 0
        assert done["process_state"] == "stopped" and done["exit_code"] == 0

    async def check_shell():
        try:
            await asyncio.wait_for(scenario(), 15)
        finally:
            await service.shutdown()

    asyncio.run(check_shell())


@pytest.mark.parametrize("outcome", ["completed", "failed", "killed"])
def test_steer_adopts_one_tool_job_and_delivers_only_through_jobs(monkeypatch, tmp_path, outcome):
    import agent_loop
    import background_tools
    from execution_services import jobs, shell

    service = jobs.ExecutionService()
    monkeypatch.setattr(jobs, "_SERVICE", service)
    monkeypatch.setattr(shell, "jobs_enabled", lambda: True)
    monkeypatch.setattr(agent_loop, "_active_session_path", lambda sid: tmp_path)
    state = {"session_id": "owner", "_runtime_v2_run_id": "run", "stream_events": []}
    scope = background_tools.execution_scope(
        state, None, tool_call={"name": "read_file", "id": "file", "args": {}})

    async def check():
        release = asyncio.Event()

        async def read():
            await release.wait()
            return {"type": "tool", "tool_detail_llm": "payload", "tool_failed": outcome == "failed"}

        task = asyncio.create_task(read())
        scope.marker["executing"] = True
        try:
            assert all(await asyncio.gather(*(
                agent_loop._handoff_background_scope(state, None, scope, task) for _ in range(2))))
            job, = await service.call(service.list_jobs, "owner", active_only=True)
            assert job["kind"] == "tool" and job["id"] == state["_steer_job_ids"]["file"]
            assert scope.detached and not background_tools.is_backgrounded("owner", "file")
            with pytest.raises(ValueError, match="not found"):
                await service.call(service.kill, "other-owner", job["id"])
            if outcome == "killed":
                await service.call(service.kill, "owner", job["id"])
            else:
                release.set()
            result = await service.call(service.output, "owner", job["id"], True, 3000, offset=0)
            assert result["job"]["status"] == outcome
            assert task.cancelled() == (outcome == "killed")
            assert result["text"] == ("" if outcome == "killed" else "payload")
            assert len(await service.call(service.notices, "owner")) == int(outcome != "killed")
            assert not background_tools.pending_exists(tmp_path)
        finally:
            release.set()
            await service.shutdown()

    asyncio.run(check())


@pytest.mark.parametrize("stop", [False, True], ids=["complete", "kill"])
def test_adopted_tool_survives_react_and_sender_loop_shutdown(monkeypatch, tmp_path, stop):
    import threading
    from types import SimpleNamespace
    import agent_loop
    import background_tools
    import runtime_files
    from execution_services import jobs, shell

    service = jobs.ExecutionService()
    monkeypatch.setattr(jobs, "_SERVICE", service)
    monkeypatch.setattr(shell, "jobs_enabled", lambda: True)
    monkeypatch.setattr(agent_loop, "WORK_DIR", tmp_path)
    monkeypatch.setattr(agent_loop, "session_manager", SimpleNamespace(_load_metadata=lambda sid: {}))
    release = threading.Event()
    finished = threading.Event()
    worker_loops = []

    async def react(state, emit):
        worker_loops.append(asyncio.get_running_loop())
        source = runtime_files.current_run(tmp_path).temporary_path("input.txt")
        source.write_text("after foreground exit", encoding="utf-8")
        state["source"] = source
        scope = background_tools.execution_scope(
            state, emit, tool_call={"name": "read_file", "id": "read"})

        async def read():
            try:
                while not release.is_set():
                    await asyncio.sleep(.01)
                return {"type": "tool", "result": source.read_text(encoding="utf-8")}
            finally:
                finished.set()

        task = asyncio.create_task(read())
        scope.marker["executing"] = True
        assert await agent_loop._handoff_background_scope(state, emit, scope, task)
        return state

    async def emit(event):
        pass

    monkeypatch.setattr(agent_loop, "_react_node_replanning", react)

    async def collect(identifier):
        job, = await service.call(service.list_jobs, "owner", active_only=True)
        assert job["id"] == identifier and not finished.is_set()
        if stop:
            await service.call(service.kill, "owner", identifier)
        else:
            release.set()
        result = await service.call(service.output, "owner", identifier, True, 3000, offset=0)
        assert result["job"]["status"] == ("killed" if stop else "completed")
        assert result["text"] == ("" if stop else "after foreground exit")
        assert finished.is_set()
        for _ in range(100):
            if worker_loops[0].is_closed():
                break
            await asyncio.sleep(.01)
        assert worker_loops[0].is_closed()

    try:
        state = asyncio.run(asyncio.wait_for(agent_loop._run_react_node_off_loop(
            {"session_id": "owner", "stream_events": []}, emit if stop else None), 5))
        assert state["source"].exists()
        # Drain the shared generation while the adopted call is still running.
        # Its loop must stay alive until the tool and file cleanup have settled.
        from agent_async_runtime import react
        react.shutdown()
        assert not worker_loops[0].is_closed()
        asyncio.run(collect(state["_steer_job_ids"]["read"]))
        assert not state["source"].exists()
    finally:
        release.set()
        asyncio.run(service.shutdown())


def test_job_limit_keeps_steered_tool_in_foreground(monkeypatch):
    import agent_loop
    import background_tools
    from execution_services import jobs, shell

    service = jobs.ExecutionService(max_concurrent=1)
    monkeypatch.setattr(jobs, "_SERVICE", service)
    monkeypatch.setattr(shell, "jobs_enabled", lambda: True)
    state = {"session_id": "owner"}
    scope = background_tools.execution_scope(
        state, None, tool_call={"name": "read_file", "id": "limited"})
    scope.marker["executing"] = True
    deferred = []

    async def check():
        release = asyncio.Event()
        def set_deferred(sid, value, **kwargs):
            deferred.append(value)
            if value:
                release.set()
        monkeypatch.setattr(agent_loop, "_set_session_steers_deferred", set_deferred)
        first = await service.call(service.admit, "owner", "tool", "other")
        task = asyncio.create_task(release.wait())
        try:
            assert not await agent_loop._handoff_background_scope(state, None, scope, task)
            assert deferred == [True, False] and task.result()
            assert not scope.detached and not background_tools.is_backgrounded("owner", "limited")
            assert [job["id"] for job in await service.call(service.list_jobs, "owner")] == [first.id]
        finally:
            release.set()
            await service.call(service.settle, first)
            await service.shutdown()

    asyncio.run(asyncio.wait_for(check(), 5))


def test_abort_preserves_background_tool_status(tmp_path):
    from runtime_v2.execution_journal import ExecutionJournal

    journal = ExecutionJournal(tmp_path)
    journal.log.append("s", "user_turn_committed", {"content": "work"}, run_id="r")

    def emit(kind, **fields):
        return journal.record("s", {"type": kind, "run_id": "r", "stream_seq": 1,
                                    "react_iter": 1, **fields})

    def record_for(tool_id):
        return next(row for row in journal.read("s")["execution_records"]
                    if row.get("tool_call_id") == tool_id)

    emit("tool_pending", tool_call_id="bg", tool_call_index=0, tool="web_fetch", args={})
    emit("tool_execution_state", tool_call_id="bg", tool_call_index=0,
         status="running", executed=True)
    emit("llm_stream_aborted", reason="user_steer", preserve_tool_call_ids=["bg"])
    assert record_for("bg")["status"] == "background"

    emit("tool_pending", tool_call_id="fg", tool_call_index=1, tool="web_fetch", args={})
    emit("tool_execution_state", tool_call_id="fg", tool_call_index=1,
         status="running", executed=True)
    emit("llm_stream_aborted", reason="user_steer")
    assert record_for("fg")["status"] == "interrupted"


def test_background_state_ignores_steer_and_stop(monkeypatch):
    import agent_loop

    def _boom(*args, **kwargs):
        raise AssertionError("background state must not poll the foreground run")

    monkeypatch.setattr(agent_loop.session_manager, "is_interrupt_requested", _boom)
    state = {"session_id": "s", "_runtime_v2_run_id": "r", "_background_tool": True}
    assert agent_loop._steer_requested(state) is False
    assert agent_loop._state_interrupt_requested(state) is False


def test_await_steerable_moves_started_tool_to_background(monkeypatch, tmp_path):
    import agent_loop
    import background_tools

    session_dir = tmp_path / "sess-bg"
    session_dir.mkdir()
    monkeypatch.setattr(agent_loop, "_active_session_path", lambda sid: session_dir)
    committed = []

    async def committer(session_id, event):
        committed.append((session_id, event))

    background_tools.configure_committer(committer)

    state = {"session_id": "sess-bg", "_runtime_v2_run_id": "run-bg",
             "stream_events": [], "_active_stream_seq": 4}
    emitted = []

    async def emit(event):
        emitted.append(event)

    tool_call = {"name": "web_fetch", "id": "call-bg", "args": {"url": "u"}, "index": 0}
    scope = background_tools.execution_scope(
        state, emit, tool_call=tool_call, react_iter=2, stream_seq=4)

    steer = {"on": False}
    monkeypatch.setattr(agent_loop, "_steer_requested", lambda _state: steer["on"])

    gate = asyncio.Event()
    started = asyncio.Event()

    async def work():
        scope.marker["executing"] = True
        started.set()
        await gate.wait()
        return {"type": "tool", "tool_name": "web_fetch", "tool_args": {"url": "u"},
                "tool_id": "call-bg", "result": "page", "tool_detail_llm": "page",
                "tool_detail_ui": "page"}

    async def scenario():
        task = asyncio.create_task(
            agent_loop._await_steerable(state, work(), emit, "tool", background=scope))
        await started.wait()
        steer["on"] = True
        with pytest.raises(agent_loop._SteerRestartRequested):
            await task
        assert scope.detached is True
        assert background_tools.is_backgrounded("sess-bg", "call-bg")
        gate.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if committed:
                break

    asyncio.run(scenario())

    assert committed, "the finished background tool must be committed"
    session_id, event = committed[0]
    assert session_id == "sess-bg"
    assert event["tool_call_id"] == "call-bg"
    assert event["execution_status"] == "completed"
    assert event["background_execution"] is True
    rows = json.loads((session_dir / background_tools.RESULTS_FILENAME).read_text(encoding="utf-8"))
    assert rows[0]["tool"] == "web_fetch" and rows[0]["status"] == "completed"


def test_await_steerable_cancels_call_that_never_started(monkeypatch, tmp_path):
    import agent_loop
    import background_tools

    monkeypatch.setattr(agent_loop, "_active_session_path", lambda sid: tmp_path / "sess")
    state = {"session_id": "sess-cancel", "_runtime_v2_run_id": "run",
             "stream_events": []}
    scope = background_tools.execution_scope(
        state, None, tool_call={"name": "web_fetch", "id": "call-x", "args": {}, "index": 0})

    steer = {"on": False}
    monkeypatch.setattr(agent_loop, "_steer_requested", lambda _state: steer["on"])
    cancelled = []

    async def work():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def scenario():
        task = asyncio.create_task(
            agent_loop._await_steerable(state, work(), None, "tool", background=scope))
        await asyncio.sleep(0.12)
        steer["on"] = True
        with pytest.raises(agent_loop._SteerRestartRequested):
            await task
        await asyncio.sleep(0.1)

    asyncio.run(scenario())

    assert cancelled == [True]
    assert scope.detached is False
    assert background_tools.is_backgrounded("sess-cancel", "call-x") is False


def test_native_tool_nested_await_steerable_passthrough_never_cancels(monkeypatch, tmp_path):
    """Builtin native tools pass background passthrough so inner polls never cancel them."""
    import agent_loop
    import background_tools

    source = (ROOT / "app/agent_loop.py").read_text(encoding="utf-8")
    native_block = source.split("_native_background = (", 1)[1].split(
        'if tool_name == "write_file"', 1
    )[0]
    assert native_block.count("background=_native_background") == 3

    session_dir = tmp_path / "sess-native"
    session_dir.mkdir()
    monkeypatch.setattr(agent_loop, "_active_session_path", lambda sid: session_dir)
    committed = []

    async def committer(session_id, event):
        committed.append((session_id, event))

    background_tools.configure_committer(committer)

    steer = {"on": False}
    monkeypatch.setattr(
        agent_loop,
        "_steer_requested",
        lambda st: False if (isinstance(st, dict) and st.get("_background_tool")) else steer["on"],
    )

    async def fake_prune(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent_loop, "_prune_stream_ephemeral", fake_prune)

    async def scenario():
        for delay_ms in (5, 20, 35, 50, 75, 90):
            background_tools._running.clear()
            committed.clear()
            steer["on"] = False
            sid = f"sess-native-{delay_ms}"
            cid = f"call-native-{delay_ms}"
            state = {"session_id": sid, "_runtime_v2_run_id": "run-native", "stream_events": []}
            scope = background_tools.execution_scope(
                state, None, tool_call={"name": "read_file", "id": cid, "args": {"path": "a.py"}, "index": 0},
                react_iter=1,
            )
            started = asyncio.Event()
            release = asyncio.Event()
            cancelled = []

            async def execute_native():
                await asyncio.sleep(0.025)
                scope.marker["executing"] = True
                started.set()

                async def native_body():
                    try:
                        await release.wait()
                        return {"type": "tool", "tool_name": "read_file", "tool_args": {"path": "a.py"},
                                "tool_id": cid, "result": "file-content", "tool_detail_llm": "file-content",
                                "tool_detail_ui": "file-content"}
                    except asyncio.CancelledError:
                        cancelled.append(True)
                        raise

                return await agent_loop._await_steerable(
                    scope.state,
                    native_body(),
                    scope.emit,
                    "tool",
                    cancel_on_parent=True,
                    background={"marker": scope.marker, "passthrough": True},
                )

            outer = asyncio.create_task(
                agent_loop._await_steerable(state, execute_native(), None, "tool", background=scope)
            )
            await started.wait()
            await asyncio.sleep(delay_ms / 1000.0)
            steer["on"] = True
            with pytest.raises(agent_loop._SteerRestartRequested):
                await outer
            assert cancelled == [], f"native tool was cancelled at delay_ms={delay_ms}"
            assert scope.detached is True
            assert background_tools.is_backgrounded(sid, cid)
            release.set()
            for _ in range(50):
                await asyncio.sleep(0.01)
                if committed:
                    break
            assert committed and committed[0][1]["tool_call_id"] == cid
            assert committed[0][1]["background_execution"] is True

    asyncio.run(scenario())


def _build_batch_harness(monkeypatch, tmp_path, *, steer_flag, emitted_events, scopes_by_id):
    import ast
    import inspect
    from types import SimpleNamespace
    import agent_loop
    import background_tools

    session_dir = tmp_path / "sess-batch"
    session_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(agent_loop, "_active_session_path", lambda sid: session_dir)
    monkeypatch.setattr(
        agent_loop,
        "_steer_requested",
        lambda st: False if (isinstance(st, dict) and st.get("_background_tool")) else steer_flag["on"],
    )

    async def fake_prune(*_args, **_kwargs):
        return None

    monkeypatch.setattr(agent_loop, "_prune_stream_ephemeral", fake_prune)

    tree = ast.parse(inspect.getsource(agent_loop._react_node_once)).body[0]

    def nested(name):
        return next(
            node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
        )

    read_desc = SimpleNamespace(
        parallel_safe=True, pressure_limited=False, early_stream_safe=True,
        effect="read", interactive=False, interruptibility="safe", execution_name="read_file",
    )

    async def emit(event):
        emitted_events.append(dict(event))

    state = {"session_id": "sess-batch", "_runtime_v2_run_id": "run-batch", "stream_events": [], "_active_stream_seq": 1}

    def make_scope(call):
        sc = background_tools.execution_scope(state, emit, tool_call=call, react_iter=1, stream_seq=1)
        scopes_by_id[call["id"]] = sc
        return sc

    scope = {
        **vars(agent_loop),
        "state": state,
        "emit": emit,
        "iter_count": 1,
        "llm_stream_seq": 1,
        "early_tool_tasks": {},
        "early_tool_results": {},
        "early_tool_scopes": {},
        "early_tool_cancel_events": {},
        "early_ordered_tool_lock": asyncio.Lock(),
        "tool_registry": SimpleNamespace(resolve=lambda _name: read_desc),
        "tool_search": SimpleNamespace(BRIDGE_NAMES=set(), call_descriptor=lambda _reg, _call: read_desc),
        "cpu_pressure": SimpleNamespace(tool_parallelism=lambda limit: limit),
        "_state_run_has_write_fence": lambda _state: True,
        "_state_interrupt_requested": lambda _state: False,
        "_background_eligible": lambda _call: True,
        "_background_scope_for": make_scope,
    }
    funcs = [
        nested(name) for name in (
            "_run_early_tool_call", "is_read_only_tool", "_batch_barrier_positions",
            "_early_task_for", "_early_cancel_event_for", "run_tool_batch",
        )
    ]
    exec(compile(ast.Module(body=funcs, type_ignores=[]), "batch_bg_harness", "exec"), scope)
    return scope, session_dir


@pytest.mark.parametrize("managed", [False, True], ids=["legacy", "jobs"])
def test_batch_concurrent_reads_all_handoff_before_abort_and_unstarted_cancels(monkeypatch, tmp_path, managed):
    """Concurrent started reads must ALL detach before llm_stream_aborted; unstarted ones still cancel."""
    import agent_loop
    import background_tools
    import tool_cancel
    from execution_services import jobs, shell

    service = jobs.ExecutionService()
    monkeypatch.setattr(jobs, "_SERVICE", service)
    monkeypatch.setattr(shell, "jobs_enabled", lambda: managed)

    steer_flag = {"on": False}
    emitted = []
    scopes = {}
    committed = []

    async def committer(session_id, event):
        committed.append(event)

    background_tools.configure_committer(committer)
    harness, session_dir = _build_batch_harness(
        monkeypatch, tmp_path, steer_flag=steer_flag, emitted_events=emitted, scopes_by_id=scopes,
    )

    started_a, started_b, entered_c = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release_reads = asyncio.Event()
    cancel_events = {}
    cancelled_ids = []

    async def execute_one(call, scope=None):
        cid = call["id"]
        cancel_events[cid] = tool_cancel.current_cancel_event()
        if cid in ("cA", "cB"):
            scope.marker["executing"] = True
            (started_a if cid == "cA" else started_b).set()
            try:
                await release_reads.wait()
            except asyncio.CancelledError:
                cancelled_ids.append(cid)
                raise
            return {"type": "tool", "tool_name": "read_file", "tool_args": call["args"],
                    "tool_id": cid, "result": f"ok-{cid}", "tool_detail_llm": f"ok-{cid}",
                    "tool_detail_ui": f"ok-{cid}"}
        # cC has NOT entered executing=True (e.g. still waiting on approval/PreToolUse).
        entered_c.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled_ids.append(cid)
            raise

    harness["execute_one"] = execute_one
    calls = [
        {"name": "read_file", "id": "cA", "index": 0, "args": {"path": "a"}},
        {"name": "read_file", "id": "cB", "index": 1, "args": {"path": "b"}},
        {"name": "read_file", "id": "cC", "index": 2, "args": {"path": "c"}},
    ]

    async def scenario():
        batch = asyncio.create_task(harness["run_tool_batch"](calls))
        await asyncio.wait_for(asyncio.gather(started_a.wait(), started_b.wait(), entered_c.wait()), 2)
        steer_flag["on"] = True
        with pytest.raises(agent_loop._SteerRestartRequested):
            await batch
        # Simulate _react_node_replanning consuming & resetting steer immediately.
        steer_flag["on"] = False
        await asyncio.sleep(0.05)

        abort_events = [e for e in emitted if e.get("type") == "llm_stream_aborted"]
        assert len(abort_events) == 1
        assert abort_events[0].get("preserve_tool_call_ids") == ["cA", "cB"]
        assert scopes["cA"].detached is True
        assert scopes["cB"].detached is True
        assert scopes["cC"].detached is False
        if managed:
            job_ids = abort_events[0]["background_job_ids"]
            assert set(job_ids) == {"cA", "cB"} and len(set(job_ids.values())) == 2
            running = await service.call(service.list_jobs, "sess-batch", active_only=True)
            assert {job["id"] for job in running} == set(job_ids.values())
            assert not background_tools.background_ids("sess-batch")
        else:
            assert background_tools.background_ids("sess-batch") == {"cA", "cB"}
        assert "cC" in cancelled_ids
        assert "cA" not in cancelled_ids and "cB" not in cancelled_ids
        # Cooperative cancel events for detached reads must NOT be triggered.
        assert cancel_events["cA"] is not None and not cancel_events["cA"].is_set()
        assert cancel_events["cB"] is not None and not cancel_events["cB"].is_set()

        release_reads.set()
        if managed:
            for cid, identifier in job_ids.items():
                result = await service.call(service.output, "sess-batch", identifier, True, 3000, offset=0)
                assert result["job"]["status"] == "completed" and result["text"] == f"ok-{cid}"
            assert not committed and not background_tools.pending_exists(session_dir)
            return
        for _ in range(50):
            await asyncio.sleep(0.01)
            if len(committed) == 2:
                break

    try:
        asyncio.run(scenario())
    finally:
        asyncio.run(service.shutdown())
    if managed:
        return
    assert {ev["tool_call_id"] for ev in committed} == {"cA", "cB"}
    assert all(ev.get("background_execution") is True for ev in committed)
    rows = json.loads((session_dir / background_tools.RESULTS_FILENAME).read_text(encoding="utf-8"))
    assert {row["id"] for row in rows} == {"cA", "cB"}


def test_early_task_in_run_tool_batch_handoffs_without_premature_abort(monkeypatch, tmp_path):
    """An early-started read awaited inside run_tool_batch must never emit abort before detaching."""
    import threading
    import agent_loop
    import background_tools

    steer_flag = {"on": False}
    emitted = []
    scopes = {}
    committed = []

    async def committer(session_id, event):
        committed.append(event)

    background_tools.configure_committer(committer)
    harness, _session_dir = _build_batch_harness(
        monkeypatch, tmp_path, steer_flag=steer_flag, emitted_events=emitted, scopes_by_id=scopes,
    )

    started = asyncio.Event()
    release = asyncio.Event()

    async def execute_one(call, scope=None):
        scope.marker["executing"] = True
        started.set()
        await release.wait()
        return {"type": "tool", "tool_name": "read_file", "tool_args": call["args"],
                "tool_id": call["id"], "result": "early-ok", "tool_detail_llm": "early-ok",
                "tool_detail_ui": "early-ok"}

    harness["execute_one"] = execute_one
    call = {"name": "read_file", "id": "c-early", "index": 0, "args": {"path": "early.py"}}

    async def scenario():
        cancel_ev = threading.Event()
        harness["early_tool_cancel_events"][0] = cancel_ev
        harness["early_tool_tasks"][0] = asyncio.create_task(
            harness["_run_early_tool_call"](0, call, cancel_event=cancel_ev)
        )
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.025)  # put run_single poll out-of-phase with early_task
        batch = asyncio.create_task(harness["run_tool_batch"]([call]))
        await asyncio.sleep(0.015)
        steer_flag["on"] = True
        with pytest.raises(agent_loop._SteerRestartRequested):
            await batch
        steer_flag["on"] = False
        await asyncio.sleep(0.05)

        abort_events = [e for e in emitted if e.get("type") == "llm_stream_aborted"]
        assert len(abort_events) == 1
        assert abort_events[0].get("preserve_tool_call_ids") == ["c-early"]
        assert scopes["c-early"].detached is True
        assert not cancel_ev.is_set()
        release.set()
        for _ in range(50):
            await asyncio.sleep(0.01)
            if committed:
                break

    asyncio.run(scenario())
    assert committed and committed[0]["tool_call_id"] == "c-early"
    assert committed[0]["execution_status"] == "completed"


def test_journal_persists_background_execution_and_survives_same_run_stop_or_fail(tmp_path):
    """Same-run stops/failures must not relabel a backgrounded call as interrupted, except process recovery."""
    from runtime_v2.execution_journal import ExecutionJournal

    journal = ExecutionJournal(tmp_path)
    journal.log.append("s", "user_turn_committed", {"content": "work"}, run_id="r1")

    def emit(kind, **fields):
        return journal.record("s", {"type": kind, "run_id": "r1", "stream_seq": 1,
                                    "react_iter": 1, **fields})

    def record_for(tool_id):
        return next(row for row in journal.read("s")["execution_records"]
                    if row.get("tool_call_id") == tool_id)

    emit("tool_pending", tool_call_id="bg", tool_call_index=0, tool="web_fetch", args={})
    emit("tool_execution_state", tool_call_id="bg", tool_call_index=0, status="running", executed=True)
    emit("llm_stream_aborted", reason="user_steer", preserve_tool_call_ids=["bg"])
    assert record_for("bg")["status"] == "background"
    assert record_for("bg").get("background_execution") is True

    # Subsequent user stop / run failure / transport abort on the SAME run_id
    # must NOT overwrite the detached background tool back to interrupted/unknown.
    emit("run_interrupted", reason="user")
    assert record_for("bg")["status"] == "background"
    emit("run_failed", reason="llm_error")
    assert record_for("bg")["status"] == "background"
    emit("llm_stream_aborted", reason="transport_error")
    assert record_for("bg")["status"] == "background"

    # Real completion persists background_execution=True into the journal record.
    emit("tool_call", tool_call_id="bg", tool_call_index=0, tool="web_fetch", args={},
         result="done", execution_status="completed", background_execution=True)
    done_row = record_for("bg")
    assert done_row["status"] == "completed"
    assert done_row.get("background_execution") is True

    # Process-restart recovery MUST still converge stale background rows.
    emit("tool_pending", tool_call_id="bg2", tool_call_index=1, tool="web_fetch", args={})
    emit("tool_execution_state", tool_call_id="bg2", tool_call_index=1, status="running", executed=True)
    emit("llm_stream_aborted", reason="user_steer", preserve_tool_call_ids=["bg2"])
    assert record_for("bg2")["status"] == "background"
    emit("run_interrupted", reason="process_restart")
    assert record_for("bg2")["status"] == "interrupted"


def test_session_delete_clears_and_cancels_background_tools(tmp_path):
    import background_tools
    import session_lifecycle

    sid = "sess-delete-bg"
    session_dir = tmp_path / sid
    session_dir.mkdir()
    cancelled = []

    async def scenario():
        async def forever():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        task = asyncio.create_task(forever())
        scope = background_tools.execution_scope({}, None, tool_call={"name": "grep", "id": "c-del"})
        assert background_tools.register(
            session_id=sid, run_id="r", session_dir=session_dir, scope=scope, task=task,
        )
        assert background_tools.has_running(sid) is True
        session_lifecycle.mark_session_deleted(sid)
        await asyncio.sleep(0.05)

    try:
        asyncio.run(scenario())
        assert background_tools.has_running(sid) is False
        assert cancelled == [True]
        assert not (session_dir / background_tools.RESULTS_FILENAME).exists()
    finally:
        with session_lifecycle._lock:
            session_lifecycle._deleted.discard(sid)


def test_webui_lifecycle_listener_emits_background_tool_completed():
    import webui

    before = webui._sessions_state_signal.revision
    webui._on_session_lifecycle_event_invalidate_state(
        "sess-bg-notify",
        {
            "type": "tool_call",
            "run_id": "run-1",
            "tool_call_id": "call-bg-1",
            "execution_id": "run-1:tool:1:0",
            "execution_status": "completed",
            "execution_runtime_seq": 42,
            "background_execution": True,
        },
    )
    changes = webui._sessions_state_signal.changes_since(before)
    notices = [
        ev for ev in (changes.get("terminal_events") or [])
        if ev.get("type") == "background_tool_completed" and ev.get("session_id") == "sess-bg-notify"
    ]
    assert len(notices) == 1
    assert notices[0]["tool_call_id"] == "call-bg-1"
    assert notices[0]["execution_id"] == "run-1:tool:1:0"
    assert notices[0]["execution_runtime_seq"] == 42


def test_frontend_background_tool_protection_and_idle_sync_contract():
    sse = (ROOT / "frontend/src/app/modules/sse-handling.js").read_text(encoding="utf-8")
    assert "movedToolCalls[String(record.tool_call_id || '')] || record.status === 'background'" in sse
    assert "record.background_execution = true;" in sse
    assert "event.type === 'background_tool_completed'" in sse
    assert "syncBackgroundToolCompletion(sid)" in sse
