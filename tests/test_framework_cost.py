"""Work avoided inside one tool invocation must not outlive its inputs."""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
for directory in (ROOT, ROOT / "app"):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))


@pytest.fixture
def policy(tmp_path, monkeypatch):
    from security import runtime
    import session_authorized_dirs

    inside, outside = tmp_path / "inside", tmp_path / "outside"
    inside.mkdir()
    outside.mkdir()
    grants = {"a": [inside], "b": [inside, outside]}
    reads = Mock(side_effect=lambda sid, root: list(grants[sid]))
    store = runtime.SecurityStore(tmp_path / "security.db")
    monkeypatch.setattr(runtime, "security_store", lambda: store)
    monkeypatch.setattr(runtime, "session_permission_mode", lambda sid: runtime.PermissionMode.ASK_FOR_APPROVAL)
    monkeypatch.setattr(runtime, "_session_tempoutput_dirs", lambda *a, **kw: [])
    monkeypatch.setattr(session_authorized_dirs, "get_authorized_dirs_for_session", reads)
    return runtime, inside, outside, grants, reads


@pytest.mark.parametrize("name", [
    "read_file", "ls", "list_dir", "glob", "grep", "write_file", "delete_file", "apply_patch",
])
def test_authorization_matches_standalone_policy_without_a_second_preview(policy, name):
    runtime, inside, outside, _, reads = policy
    path = outside / "note.txt"
    path.write_text("test")
    args = {"path": str(path)}
    if name == "apply_patch":
        args = {"patch": f"*** Begin Patch\n*** Add File: local.txt\n+x\n*** Delete File: {path}\n*** End Patch"}
    preview = runtime.classify_tool(name, args, inside, session_id="a")
    reads.reset_mock()
    expected, _ = runtime.authorize_request(session_id="a", request=preview, workspace=inside)
    policy_lookups = reads.call_args_list
    reads.reset_mock()
    checked, decision, _ = runtime.authorize_tool(
        session_id="a", tool_name=name, arguments=args, workspace=inside,
    )
    # External writes still have the independent grant recheck on ASK.
    assert policy_lookups and reads.call_args_list == policy_lookups
    assert checked.metadata["required_dirs"] == [str(outside.resolve())]
    assert checked == preview
    assert (decision.outcome, decision.rule_id) == (expected.outcome, expected.rule_id)


def test_preflight_does_not_grant_execution_after_mutation_or_revocation(policy, monkeypatch):
    runtime, inside, outside, grants, reads = policy
    args = {"path": "local.txt"}

    def check(sid):
        return runtime.authorize_tool(session_id=sid, tool_name="write_file", arguments=args, workspace=inside)

    local, _, _ = check("a")
    args["path"] = str(outside / "new.txt")
    external, denied, _ = check("a")
    granted, allowed, _ = check("b")
    grants["b"].remove(outside)
    revoked, rechecked, _ = check("b")
    assert "required_dirs" not in local.metadata and "required_dirs" not in granted.metadata
    assert local.args_digest != external.args_digest
    assert external.metadata == revoked.metadata
    assert denied.outcome == rechecked.outcome == runtime.DecisionOutcome.ASK
    assert allowed.outcome == runtime.DecisionOutcome.ALLOW
    assert reads.call_count == 6  # two external writes rechecked on ASK
    monkeypatch.setattr(runtime, "_parent_dir_strings", Mock(side_effect=OSError("directory unavailable")))
    with pytest.raises(OSError, match="directory unavailable"):
        check("b")


def test_repeat_authorization_resolves_retargeted_link(policy):
    runtime, inside, outside, _, reads = policy
    link = inside / "current"
    try:
        link.symlink_to(inside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    kw = dict(session_id="a", tool_name="write_file", arguments={"path": "current/new.txt"}, workspace=inside)
    first = runtime.authorize_tool(**kw)
    link.unlink()
    link.symlink_to(outside, target_is_directory=True)
    second = runtime.authorize_tool(**kw)
    assert first[1].outcome == runtime.DecisionOutcome.ALLOW
    assert second[1].outcome == runtime.DecisionOutcome.ASK
    assert second[0].metadata["required_dirs"] == [str(outside.resolve())]
    assert reads.call_count == 3


def test_decision_connection_lifetime_and_live_policy(tmp_path, monkeypatch):
    from security import runtime

    store = runtime.SecurityStore(tmp_path / "security.db")
    peer = runtime.SecurityStore(store.path)
    monkeypatch.setattr(runtime, "security_store", lambda: store)
    monkeypatch.setattr(runtime, "_session_tempoutput_dirs", lambda *a, **kw: [])
    monkeypatch.setattr(runtime, "security_enabled", lambda: True)
    opened = []
    connect = store._connect

    def track():
        opened.append(connect())
        return opened[-1]

    monkeypatch.setattr(store, "_connect", track)
    kw = dict(session_id="a", tool_name="read_file", arguments={"path": "local.txt"}, workspace=tmp_path)
    assert runtime.authorize_tool(**kw)[1].outcome == runtime.DecisionOutcome.ALLOW
    if store.path.stat().st_ino:
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
    with store.authorization_scope():
        assert store.get_global_permission_mode() == "ask_for_approval"
        peer.set_global_permission_mode("full_access")
        assert store.get_global_permission_mode() == "full_access"
        peer.set_global_permission_mode("ask_for_approval")
        assert not store.active_permission_rules()
        rule = peer.add_permission_rule(
            source="user", behavior="deny", action="fs.read", pattern=str(tmp_path / "local.txt"),
        )
        assert [row["id"] for row in store.active_permission_rules()] == [rule]
        assert runtime.authorize_tool(**kw)[1].outcome == runtime.DecisionOutcome.DENY
        peer.delete_permission_rule(rule)
        assert not store.active_permission_rules()
    assert runtime.authorize_tool(**kw)[1].outcome == runtime.DecisionOutcome.ALLOW
    with sqlite3.connect(store.path) as db:
        assert [row[0] for row in db.execute(
            "SELECT outcome FROM audit_events WHERE session_id='a' ORDER BY id"
        )] == ["allow", "deny", "allow"]


def test_scoped_connections_isolate_workers_and_do_not_duplicate_once_grants(tmp_path):
    from security.store import SecurityStore

    store = SecurityStore(tmp_path / "security.db")
    store.add_grant("a", "digest", "once", ttl_seconds=None)
    ready = threading.Barrier(2, timeout=3)

    def worker():
        with store.authorization_scope():
            connection = store._decision_db()
            ready.wait()
            choice = store.consume_matching_grant("a", "digest", once_only=True)
            store.audit(session_id="a", event_type="checked")
            return connection, choice

    with ThreadPoolExecutor(max_workers=2) as workers:
        one, two = [task.result(timeout=5) for task in [workers.submit(worker) for _ in range(2)]]
    assert one[0] is not two[0] and {one[1], two[1]} == {None, "once"}


def test_scoped_connection_aborts_on_database_identity_change(tmp_path, monkeypatch):
    from security.store import SecurityStore

    store = SecurityStore(tmp_path / "security.db")
    if not store.path.stat().st_ino:
        pytest.skip("no stable file identities")
    with pytest.raises(RuntimeError, match="database changed"):
        with store.authorization_scope():
            monkeypatch.setattr(os.path, "samestat", lambda *a: False)
            store.policy_version()
    assert store._authorization.current is None


def test_no_hook_skips_workspace_only_and_late_registration_still_authorizes(tmp_path, monkeypatch):
    import agent_extensions as ext
    import agent_loop as loop
    from hooks import CommandSpec, HookDefinition, HookExecutionResult, HookManager

    execute = AsyncMock(return_value=HookExecutionResult(hook_id="probe", event="PreToolUse", source_id="project"))
    hooks = HookManager(tmp_path, include_project=False, definitions=[], enabled=True,
                        executor=SimpleNamespace(execute=execute))
    prepare = AsyncMock(return_value=(hooks, 0, 0, 0))
    monkeypatch.setattr(ext, "_prepare_hook_dispatch_async", prepare)
    started, finished = Mock(), Mock()
    monkeypatch.setattr(ext, "_audit_hook_started", started)
    monkeypatch.setattr(ext, "_audit_hook_result", finished)
    meta = Mock(return_value={"git_worktree_managed": True})
    monkeypatch.setattr(loop, "session_manager", SimpleNamespace(_load_metadata=meta))
    monkeypatch.setattr(loop, "session_work_root", lambda m: tmp_path)
    monkeypatch.setattr(loop, "session_work_root_raw", lambda m: str(tmp_path))
    capture = Mock(return_value={})
    monkeypatch.setattr(loop, "capture_workspace_state", capture)
    authorize = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(loop, "_authorize_hook_before_execute", authorize)
    state = {"session_id": "session", "_runtime_v2_run_id": "run"}

    async def dispatch():
        return await loop._dispatch_state_hook("PreToolUse", state, {"tool_name": "read_file"})

    async def sequence():
        await dispatch()
        meta.assert_not_called()
        capture.assert_not_called()
        started.assert_not_called()
        async with hooks._event_lock("PreToolUse"):
            queued = asyncio.create_task(dispatch())
            await asyncio.sleep(0)
            assert not queued.done()
            hooks.replace_definitions([HookDefinition(
                id="probe", event="PreToolUse", source_root=tmp_path, command=CommandSpec(command="unused"),
            )])
        await queued
        started.assert_called_once()
        finished.assert_called_once()
        execute.assert_not_called()
        await dispatch()
        hooks.replace_definitions([])
        await dispatch()

    asyncio.run(sequence())
    assert prepare.await_count == 4
    assert meta.call_count == started.call_count == finished.call_count == authorize.await_count == 2
    assert capture.call_count == 4
    assert execute.await_count == 1
    payload = execute.await_args.args[1]
    assert payload["project_root"] == payload["workspace_root"] == str(tmp_path)
    assert payload["worktree_isolated"] and "_hook_authorizer" not in payload
    assert authorize.await_args.args[-1] == tmp_path.resolve()


def test_lock_lookup_reuses_only_validated_session_paths(tmp_path, monkeypatch):
    from agent_harness import SessionManager
    from runtime_v2.event_log import SessionEventLog

    manager = SessionManager(tmp_path / "sessions", tmp_path / "sessions/index.json")
    parent, *_ = manager.get_or_create_session()
    child, *_ = manager.get_or_create_session()
    log = SessionEventLog(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    uncached = Mock(wraps=manager._resolve_session_path_uncached)
    monkeypatch.setattr(manager, "_resolve_session_path_uncached", uncached)
    with log.session_transaction(child):
        flat = log.session_dir(child)
        assert uncached.call_count == 1
    assert manager._session_path_scope.get() is None
    acquire = log._acquire_thread_lock

    def change_index_while_waiting(*args, **kwargs):
        manager._save_subagent_index({child: parent})
        return acquire(*args, **kwargs)

    monkeypatch.setattr(log, "_acquire_thread_lock", change_index_while_waiting)
    with log.session_transaction(child):
        moved = log.session_dir(child)
        assert moved != flat and moved.parent.parent.name == parent
        assert (moved / ".events.lock").is_file()
    assert manager._session_path_scope.get() is None


def test_stream_predecessor_proof_expires_on_append_and_rechecks_barriers():
    from scripts.performance.benchmark_stream_arguments import handlers

    calls, counters = [], Counter()
    consume = handlers(calls, counters)
    consume(dict(index=0, id="a", name_delta="read_file", arguments_delta='{"path":"a"}'))
    for delta in ('{"path":', '"b', 'x', 'y', '"}'):
        consume(dict(index=1, id="b", name_delta="" if counters["fragments"] else "read_file",
                     arguments_delta=delta))
        counters["fragments"] += 1
    assert calls == [{"path": "a"}, {"path": "bxy"}] and counters["decodes"] == 2
    calls[0]["path"] = "changed"
    consume(dict(index=0, arguments_delta=" \t"))
    assert calls[-1] == {"path": "a"}
    consume(dict(index=0, arguments_delta="junk"))
    consume(dict(index=2, id="c", name_delta="read_file", arguments_delta="{}"))
    assert len(calls) == 3
    consume = handlers(calls, counters)
    consume(dict(index=0, id="s", name_delta="switch_work_dir", arguments_delta="{}"))
    consume(dict(index=1, id="d", name_delta="read_file", arguments_delta="{}"))
    assert len(calls) == 3
