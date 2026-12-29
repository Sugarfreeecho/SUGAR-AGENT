import asyncio
import copy
import uuid
from types import SimpleNamespace

import pytest


def test_incremental_updates_preserve_all_earlier_views():
    from runtime_v2 import RuntimeEvent, RuntimeProjector

    projector = RuntimeProjector()
    events = []
    previous = []
    snapshot = projector.empty_snapshot()

    def apply(kind, run="r", **payload):
        nonlocal snapshot
        previous.append((snapshot, copy.deepcopy(snapshot)))
        event = RuntimeEvent(len(events) + 1, kind, "s", run_id=run, payload=payload)
        events.append(event)
        snapshot = projector.project_incremental(snapshot, event)
        assert snapshot == projector.project(events)
        return snapshot

    apply("run_started")
    apply("user_turn_committed", role="user", content="first")
    apply("model_assistant", role="assistant", content="working")
    apply("message_assistant_final", content="done")
    apply("hook_started", hook_id="start")
    apply("interaction_requested", interaction_id="q", questions=[{"a": [1]}])
    apply("approval_requested", approval_id="a", args={"nested": [1]})
    apply("subagent_started", agent_id="child")
    apply("plugin_state_changed", plugin_id="p", state={"installed": True})
    apply("extension_state_changed", plugin_id="p", namespace="plan", revision=1, value={"items": [1]})
    initial = apply("extension_state_changed", plugin_id="other", namespace="keep", revision=1, value={})
    tick = apply("context_tokens", estimated=17)
    for key in ("messages", "visible_messages", "raw_model_messages", "model_messages",
                "hooks", "interactions", "approvals", "pending_interactions", "pending_approvals",
                "runs", "extensions", "plugins", "subagents"):
        assert tick[key] is initial[key]
    apply("execution_recorded", execution_id="ex", status="running")
    apply("model_messages_appended", messages=[{"role": "assistant", "content": "later"}])
    apply("message_assistant_delta", delta="first ")
    apply("message_assistant_delta", delta="chunk")
    changed = apply("extension_state_changed", plugin_id="p", namespace="plan", revision=2,
                    patch=[{"op": "add", "path": "/items/-", "value": 2}])
    assert changed["extensions"]["p"]["plan"]["value"]["items"] == [1, 2]
    assert changed["extensions"]["other"] is initial["extensions"]["other"]
    apply("extension_event", plugin_id="p", event_name="info", data={"key": [1]})
    apply("hook_finished", hook_id="start")
    apply("interaction_resolved", interaction_id="q", answers={"a": 1})
    apply("approval_resolved", approval_id="a", decision="allow")
    apply("plugin_reloaded", plugin_id="p", state={"installed": False})
    apply("subagent_finished", agent_id="child")
    apply("run_heartbeat")
    apply("runtime_resumed")
    apply("run_started", run="r2")
    apply("user_turn_committed", run="r2", content="next", role="user", queued_followup=True)
    apply("assistant_final_committed", run="r2", content="answer", role="assistant")
    apply("run_finished", run="r2")
    for view, expected in previous:
        assert view == expected


def test_resume_uses_one_consistent_view_for_messages_and_summary(tmp_path, monkeypatch):
    import agent_harness
    import agent_subagent
    from runtime_v2 import RuntimeHistoryOps, SnapshotStore

    monkeypatch.setenv("RUNTIME_VERSION", "2")
    manager = agent_harness.SessionManager(tmp_path / "sessions", tmp_path / "index.json")
    sid = str(uuid.uuid4())
    manager._save_metadata(sid, {"name": "session"})
    ops = RuntimeHistoryOps(manager.sessions_dir)
    ops.commit_user_turn(sid, "model question", ui_content="visible question")
    ops.commit_context_summary(sid, "summary")
    monkeypatch.setattr(agent_subagent, "session_manager", manager)
    read = SnapshotStore.read_consistent_view
    reads = []

    def counted(store, session_id, *args, **kwargs):
        reads.append(session_id)
        return read(store, session_id, *args, **kwargs)

    monkeypatch.setattr(SnapshotStore, "read_consistent_view", counted)
    monkeypatch.setattr(SnapshotStore, "read", lambda *_: pytest.fail("copied snapshot"))
    monkeypatch.setattr(SnapshotStore, "read_consistent", lambda *_: pytest.fail("copied snapshot"))
    _, dialogue, _, messages, context, _ = manager.get_or_create_session(sid)
    assert (dialogue[0]["content"], messages[0]["content"], context) == (
        "visible question", "model question", "summary",
    )
    assert reads == [sid]
    _, history, summary = agent_subagent._load_subagent_run_histories(sid)
    assert (history[0].content, summary) == ("model question", "summary")
    assert reads == [sid, sid]


def test_plugin_receives_only_a_detached_copy_of_its_own_state(tmp_path, monkeypatch):
    import agent_extensions
    import agent_harness
    from runtime_v2 import SessionExtensionStateStore, SnapshotStore

    sid = str(uuid.uuid4())
    manager = agent_harness.SessionManager(tmp_path / "sessions", tmp_path / "index.json")
    manager._save_metadata(sid, {"name": "session"})
    store = SessionExtensionStateStore(manager.sessions_dir)
    for owner in ("owned", "private"):
        store.set_latest(sid, owner, "state", {"items": [owner]})
    copies = []

    def invoke(*args, context):
        state = context["session_state"]
        assert set(state) == {"state"}
        items = state["state"]["value"]["items"]
        assert items == ["owned"]
        items.append("changed")
        return "ok"

    registry = SimpleNamespace(tool_contract=lambda *_: {"plugin_id": "owned"}, invoke=invoke)
    monkeypatch.setattr(agent_harness, "session_manager", manager)
    monkeypatch.setattr(agent_extensions, "load_plugins", lambda **_: SimpleNamespace(plugins=[]))
    monkeypatch.setattr(agent_extensions, "get_plugin_runtime_registry", lambda: registry)
    monkeypatch.setattr(SnapshotStore, "read_consistent", lambda *_: copies.append(True))
    assert asyncio.run(agent_extensions.invoke_plugin_tool("example", {}, session_id=sid)) == "ok"
    assert copies == []
    assert store.get(sid, "owned", "state")["value"] == {"items": ["owned"]}
