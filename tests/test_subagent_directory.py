"""Offline host tool replays. Only the child language model is replaced."""
import asyncio
import threading

import pytest

import agent_harness
import agent_loop
import agent_subagent as sub
import agent_subagent_directory as directory
import session_permissions as permissions
from agent_messages import SystemMessage
from tests.test_session_control import run_async
from tests.test_subagent_delegation import family
from tests.test_subagent_identity_followup import finish, invoke_host, offline


@pytest.fixture
def project(offline, tmp_path, monkeypatch):
    manager, parent, child, actor = offline
    work = tmp_path / "business"
    work.mkdir()
    manager.set_session_work_dir(parent, str(work))
    monkeypatch.setattr(sub, "inherited_executor_selection", lambda _: {})
    return manager, parent, child, actor, work


def start(title="支付宝账单", **kw):
    return dict(action="start", description=title, prompt="扫码登录", isolation="shared", **kw)


def test_native_resources_after_real_writes_only(project):
    import agent_tools

    manager, parent, child, _, work = project
    manager.patch_subagent_metadata(child, {"subagent_run_id": "live", "subagent_run_status": "running"})
    with agent_tools.tool_work_dir_override(work), agent_tools.capture_native_writes() as paths:
        assert "Successfully" in agent_tools.write_file("business.md", contents="ok")
        patch = "*** Begin Patch\n*** Add File: summary.md\n+result\n*** End Patch"
        assert "Done!" in agent_tools.apply_patch(patch)
        assert "Error:" in agent_tools.apply_patch(patch)
        assert "Successfully" in agent_tools.write_file("secret.key", contents="ignore")
    assert len(paths) == 3
    assert directory.deliverables(work, "已阅读 `business.md`") == []
    assert directory.deliverables(work, "已导出：summary.md") == [{"kind": "deliverable", "path": "summary.md"}]
    for run in ("previous", "live"):
        directory.record_changes(manager, {"session_id": child, "_runtime_v2_run_id": run}, work, {}, paths)
        meta = manager._load_metadata(child)
        assert [v["path"] for v in meta.get("subagent_resources", [])] == (
            ["business.md", "summary.md"] if run == "live" else [])


async def host(parent, args, run="test", call="call"):
    return (await invoke_host(parent, args, call, run=run)).content


@run_async
async def test_directory_search_authorization_pagination_and_cache(project, monkeypatch):
    manager, parent, first, actor, work = project
    for i in range(23):
        manager.create_subagent_session(parent, f"独立任务 {i}", "generalPurpose", 1)
    other = manager.create_subagent_session(parent, "私有任务", "generalPurpose", 1,
                                            parent_actor={**actor, "sender": "other"})
    monkeypatch.setattr(manager, "_load_ui_events_for_active_runtime",
                        lambda *a: pytest.fail("directory must not replay events"))
    directory._read_entry.cache_clear()
    pages = [await host(parent, dict(action="status", page=i)) for i in range(1, 4)]
    assert all(other not in page and "私有任务" not in page and "共 24 个" in page for page in pages)
    assert first not in pages[0] and first in pages[-1]
    assert len(set(line.split()[1] for page in pages for line in page.splitlines() if line.startswith("- "))) == 24
    assert directory._read_entry.cache_info().hits >= 50
    assert first in await host(parent, dict(action="status", query="登录页面"))
    manager.patch_subagent_metadata(first, {"subagent_actor": {**actor, "sender": "other"}})
    assert first not in await host(parent, dict(action="status", query="登录页面"))
    for args in ({"page": 0}, {"page": True}, {"query": []}, {"page_size": 21}, {"query": "a"*161}):
        assert (await host(parent, dict(action="status", **args))).startswith("Error:")


@run_async
async def test_first_start_suggests_once_and_scopes_decisions_to_actor_parent_and_run(project, monkeypatch):
    manager, parent, first, actor, work = project
    calls = []

    async def react(state, emit):
        calls.append(state["session_id"])
        return finish(state, "完成")

    monkeypatch.setattr(agent_loop, "react_node", react)
    try:
        report = await host(parent, start())
        assert first in report and "尚未创建" in report and not calls
        assert "自动通知" in await host(parent, start(), call="confirmed")
        assert "尚未创建" in await host(parent, start(), "next")
        assert "尚未创建" in await host(parent, start(), "another")
        assert first in await host(parent, {"action": "status"}, "checked")
        assert "自动通知" in await host(parent, start(), "checked", "independent")
        for child in list(sub.subagent_registry.running_runs()):
            await sub.subagent_registry.wait(child, 5)
        assert len(calls) == len(set(calls)) == 2
        permissions.set_turn_actor(parent, **{**actor, "sender": "foreign"})
        foreign = manager.create_subagent_session(parent, "other", "generalPurpose", 1)
        report = await host(parent, start(), "checked")
        assert foreign in report and first not in report and "尚未创建" in report
        permissions.set_turn_actor(parent, **actor)
        second = manager.get_or_create_session()[0]
        permissions.set_turn_actor(second, **actor)
        try:
            own = manager.create_subagent_session(second, "own", "generalPurpose", 1)
            report = await host(second, start(), "checked")
            assert own in report and first not in report and "尚未创建" in report
        finally:
            permissions.clear_turn_actor(second)
    finally:
        permissions.set_turn_actor(parent, **actor)
        for cid in list(sub.subagent_registry.running_runs()):
            await sub.subagent_registry.wait(cid, 5)


@run_async
async def test_checked_independent_goals_really_run_concurrently(project, monkeypatch):
    manager, parent, first, _, _ = project
    started, release = threading.Event(), threading.Event()
    children = set()

    async def react(state, emit):
        children.add(state["session_id"])
        if len(children) == 2:
            started.set()
        assert await asyncio.to_thread(release.wait, 6)
        return finish(state, "independent")

    monkeypatch.setattr(agent_loop, "react_node", react)
    assert first in await host(parent, {"action": "status"})
    try:
        replies = await asyncio.gather(*(host(parent, start(goal), call=goal) for goal in ("预算表", "行业调研")))
        assert all("自动通知" in reply for reply in replies)
        assert await asyncio.to_thread(started.wait, 4)
        assert len(children) == 2 and first not in children
        assert all(sub.subagent_registry.is_running(sid) for sid in children)
    finally:
        release.set()
        for sid in list(sub.subagent_registry.running_runs()):
            await sub.subagent_registry.wait(sid, 5)
    assert len(manager._load_pending_subagent_results(parent)) == 2


@run_async
async def test_goal_survives_step_changes_and_only_meaningful_effects_are_searchable(project, monkeypatch):
    manager, parent, first, actor, work = project
    manager.patch_subagent_metadata(first, {"archived": True})
    for name in ("ledger.csv", "bill.pdf", "guide.md", "read.txt", "denied.csv", "config.json", ".env",
                 "temporary.tmp", "output.log", "token.txt", "private.key", "ignored.csv"):
        (work / name).write_text("test")
    (work / "outside.csv").symlink_to(work.parent / "escape.csv")
    (work.parent / "escape.csv").write_text("other")
    ready, release = threading.Event(), threading.Event()
    calls = []

    async def react(state, emit):
        calls.append(state["session_id"])
        if len(calls) == 1:
            await emit({"type": "llm_response", "content": "正在确认扫码状态"})
            await emit({"type": "tool_call", "tool": "read_file", "args": {"path": "read.txt"}, "status": {"ok": True}})
            directory.record_changes(manager, state, work, dict(file_changes=[
                {"operation": "modified", "path": p.name} for p in work.iterdir()
                if p.name not in {"denied.csv", "read.txt", "bill.pdf", "ignored.csv"}] +
                [{"operation": "deleted", "path": "ignored.csv"}]))
            directory.record_changes(manager, state, work, dict(tool_failed=True, file_changes=[
                {"operation": "created", "path": "denied.csv"}]))
            ready.set()
            await asyncio.to_thread(release.wait, 5)
        return finish(state, "导出完成 [账单](bill.pdf)")

    monkeypatch.setattr(agent_loop, "react_node", react)
    try:
        answer = await host(parent, start(goal="支付宝账户核对", resources=["guide.md", "guide.md", ".env", "../escape.csv"]))
        assert "自动通知" in answer and await asyncio.to_thread(ready.wait, 4)
        cid = calls[0]
        report = await host(parent, dict(action="status", query="支付宝 扫码"))
        assert cid in report and "正在确认扫码状态" in report and "business" in report
    finally:
        release.set()
        for child in list(sub.subagent_registry.running_runs()):
            await sub.subagent_registry.wait(child, 5)
    meta = manager._load_metadata(cid)
    assert {x["path"]: x["kind"] for x in meta["subagent_resources"]} == {
        "guide.md": "reference", "ledger.csv": "file", "bill.pdf": "deliverable"}
    for term in ("ledger.CSV", "bill.pdf", "guide.md"):
        assert cid in await host(parent, dict(action="status", query=term))
    for i, step in enumerate(["刷新二维码", "确认登录状态", "查看账单", "保持登录"]):
        assert "自动通知" in await host(parent, dict(action="resume", resume=cid, prompt=step), f"step-{i}")
        await sub.subagent_registry.wait(cid, 5)
        meta = manager._load_metadata(cid)
        assert meta["subagent_work"] == step and meta["subagent_goal"] == "支付宝账户核对"
        assert "导出完成" in meta["subagent_result_summary"]
    assert len(calls) == 5 and set(calls) == {cid}
    assert len(manager.list_subagents_flat(parent, metadata_only=True)) == 2
    assert not directory.summary("token=confidential")
    assert len(directory.merge_resources([], [{"kind": "file", "path": str(i)} for i in range(45)])) == 12


def test_saved_task_calls_and_notifications_are_scoped_without_rewriting_history(project):
    manager, parent, first, actor, _ = project
    tag = directory.actor_scope(parent)
    alert = SystemMessage("[后台子代理更新]\nprivate", subagent_scope=tag)
    data = agent_harness._message_to_dict(alert)
    assert agent_harness._dict_to_message(data).subagent_scope == tag
    rows = [
        {"type": "assistant", "metadata": {"subagent_scope": tag}, "tool_calls": [
            {"name": "task", "id": "t", "args": {"resume": first}}]},
        {"type": "tool", "tool_call_id": "t", "content": "Subagent 状态（private）"},
        {"type": "assistant", "content": "private response"}, data,
        {"type": "user", "content": "public"}, {"type": "assistant", "content": "answer"},
    ]
    assert list(directory.visible_history(rows, parent)) == rows
    assert list(directory.visible_history(rows, parent, {**actor, "sender": "other"})) == rows[-2:]
    assert list(directory.visible_history(rows, parent)) == rows
    assert not list(directory.visible_history([{"type": "system", "content": "[子代理目录]\nlegacy"}], parent))


def test_compaction_summary_and_native_checkpoint_never_cross_actor(project):
    from runtime_v2 import RuntimeHistoryOps, RuntimeModelProjection

    manager, parent, _, actor, _ = project
    ops = RuntimeHistoryOps(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    scope = directory.actor_scope(parent)
    ops.commit_context_summary(parent, "private task result", subagent_scope=scope)
    ops.commit_responses_compaction(parent, {"issuer": "offline", "subagent_scope": scope})
    assert agent_loop._load_runtime_v2_run_bootstrap(parent)["context_summary"] == "private task result"
    assert agent_loop._llm_request_context(parent).responses_compaction == {"issuer": "offline"}
    permissions.set_turn_actor(parent, **{**actor, "sender": "different"})
    try:
        assert agent_loop._load_runtime_v2_run_bootstrap(parent)["context_summary"] == ""
        assert agent_loop._load_runtime_v2_context_summary(parent) == ""
        assert not agent_loop._llm_request_context(parent).responses_compaction
        raw = RuntimeModelProjection(manager.sessions_dir, path_resolver=manager._resolve_session_path)
        assert raw.read_run_bootstrap(parent)["context_summary"] == "private task result"
    finally:
        permissions.set_turn_actor(parent, **actor)
    assert agent_loop._load_runtime_v2_context_summary(parent) == "private task result"


def test_filtered_finish_and_compaction_preserve_other_actors_task_rows(project):
    from runtime_v2 import RuntimeHistoryOps, RuntimeModelProjection

    manager, parent, child, actor, _ = project
    ops = RuntimeHistoryOps(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    projection = RuntimeModelProjection(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    tag = directory.actor_scope(parent)
    private = [
        {"type": "assistant", "metadata": {"subagent_scope": tag}, "tool_calls": [
            {"name": "task", "id": "t", "args": {"resume": child}}], "content": ""},
        {"type": "tool", "tool_call_id": "t", "content": "private result"},
        {"type": "system", "metadata": {"subagent_scope": tag}, "content": "[后台子代理更新]\nprivate"},
        {"type": "assistant", "content": "private answer"},
    ]
    latest = [{"type": "user", "content": "latest"}, {"type": "assistant", "content": "answer"}]
    original = [{"type": "user", "content": "earlier"}, *private, *latest]
    ops.replace_model_history(parent, original)
    ops.commit_context_summary(parent, "private summary", subagent_scope=tag)
    permissions.set_turn_actor(parent, **{**actor, "sender": "different"})
    try:
        state = {"session_id": parent, "key_context": ""}
        view = list(directory.visible_history(projection.read_message_dicts(parent), parent, state=state))
        assert view == [original[0], *latest] and "private" not in str(state)
        messages = [agent_harness._dict_to_message(m) for m in view]
        before = ops.event_log.next_seq(parent)
        agent_loop._runtime_v2_replace_model_history(state, messages, "finish")
        assert ops.event_log.next_seq(parent) == before
        assert projection.read_message_dicts(parent) == original
        messages[-1].content = "edited answer"
        agent_loop._runtime_v2_replace_model_history(state, messages, "finish")
        assert projection.read_message_dicts(parent) == [*original[:-1], {"type": "assistant", "content": "edited answer"}]
        agent_loop._runtime_v2_replace_model_history(state, messages[1:], "auto_context_policy")
        saved = projection.read_message_dicts(parent)
        assert saved[:len(private)] == private
        assert list(directory.visible_history(saved, parent)) == saved[len(private):]
        assert agent_loop._load_runtime_v2_context_summary(parent) == ""
    finally:
        permissions.set_turn_actor(parent, **actor)
    assert agent_loop._load_runtime_v2_context_summary(parent) == "private summary"
    assert list(directory.visible_history(saved, parent)) == saved


def test_unbound_legacy_tasks_only_visible_to_default_local_owner(project):
    _, parent, child, _, _ = project
    local = {"level": "owner"}
    rows = [{"type": "system", "content": "[子代理目录]\nlegacy"}]
    assert list(directory.visible_history(rows, parent, local)) == rows
    assert not sub._subagent_access_error(local, child, {})
    for key in ("subject", "channel", "sender", "account"):
        identified = {**local, key: "different"}
        assert not list(directory.visible_history(rows, parent, identified))
        assert sub._subagent_access_error(identified, child, {})


def test_identical_finals_are_deduplicated_only_within_their_own_turn(project):
    from runtime_v2 import RuntimeHistoryOps, RuntimeModelProjection

    manager, parent, _, _, _ = project
    ops = RuntimeHistoryOps(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    projection = RuntimeModelProjection(manager.sessions_dir, path_resolver=manager._resolve_session_path)
    for turn in ("first", "second"):
        ops.commit_user_turn(parent, turn, run_id=turn)
        for _ in range(2):
            ops.append_model_message(parent, "assistant", "完成", metadata={"is_assistant_response": True}, run_id=turn)
        messages = [agent_harness._dict_to_message(row) for row in projection.read_message_dicts(parent)]
        finalized, needs_final = agent_harness.apply_final_dedup_to_messages(messages, "完成")
        assert not needs_final
        ops.commit_assistant_final(parent, "完成", operation_id="final-" + turn, run_id=turn)
        assert [agent_harness._message_to_dict(m) for m in finalized] == projection.read_message_dicts(parent)
    assert [row["content"] for row in projection.read_message_dicts(parent)] == ["first", "完成", "second", "完成"]


def test_legacy_filtered_save_keeps_pending_history_for_original_actor(project, monkeypatch):
    from agent_messages import UserMessage

    manager, parent, _, actor, _ = project
    monkeypatch.setenv("RUNTIME_VERSION", "1")
    original = [{"type": "system", "metadata": {"subagent_scope": directory.actor_scope(parent)},
                 "content": "[后台子代理更新]\nprivate result"}]
    manager.update_session(parent, original, original, "")
    permissions.set_turn_actor(parent, **{**actor, "sender": "different"})
    try:
        state = {"session_id": parent}
        for key, load in (("work_messages", manager._load_work_messages), ("llm_history", manager._load_llm_history)):
            assert not list(directory.visible_history(load(parent), parent, state=state))
            state[key] = [UserMessage("next")]
        agent_loop._persist_session_messages(state)
        agent_loop._persist_session_messages(state)
    finally:
        permissions.set_turn_actor(parent, **actor)
    for load in (manager._load_work_messages, manager._load_llm_history):
        assert load(parent) == [*original, {"type": "user", "content": "next"}]
