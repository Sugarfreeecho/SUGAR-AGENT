"""Exercise the real title scheduler and V2 resolver without starting a model."""
import os
import queue
import uuid
from unittest.mock import Mock

import pytest


@pytest.fixture
def title_session(tmp_path, monkeypatch):
    import agent_loop as loop
    from agent_harness import SessionManager
    from runtime_v2 import SessionEventLog

    manager = SessionManager(tmp_path / "sessions", tmp_path / "index.json")
    sid = str(uuid.uuid4())
    manager._save_metadata(sid, {"name": "Stable title"})
    monkeypatch.setenv("RUNTIME_VERSION", "2")
    monkeypatch.setattr(loop, "session_manager", manager)
    monkeypatch.setattr(loop, "_session_workflow_is_active_for_title", lambda _: False)
    monkeypatch.setattr(loop, "_ensure_session_title_workers_started", lambda: None)
    monkeypatch.setattr(loop, "_TITLE_GENERATION_PENDING", set())
    monkeypatch.setattr(loop, "_TITLE_GENERATION_QUEUE", queue.Queue())
    state = {"session_id": sid, "dialogue": [loop.UserMessage(content="compressed")],
             "user_input": "follow-up", "final_response": "in flight"}
    return loop, manager, SessionEventLog(manager.sessions_dir), sid, state


@pytest.mark.parametrize("indexed", [False, True])
def test_named_session_only_checks_the_appended_suffix(title_session, monkeypatch, indexed):
    from runtime_v2 import RuntimeUiProjection, SessionEventLog

    loop, manager, log, sid, state = title_session
    log.append(sid, "user_turn_committed", {"content": "original"})
    log.append(sid, "message_assistant_final", {"content": "old result"})
    offset = log.event_path(sid).stat().st_size
    if indexed:
        RuntimeUiProjection(manager.sessions_dir).read_user_turns_light(sid)
    reads = []
    original = SessionEventLog.iter_from_offset

    def counted(self, session_id, start, **kwargs):
        reads.append(start)
        return original(self, session_id, start, **kwargs)

    monkeypatch.setattr(SessionEventLog, "iter_from_offset", counted)
    monkeypatch.setattr(RuntimeUiProjection, "read_ui_events", lambda *_: pytest.fail("full UI read"))
    assert loop.schedule_session_title_generation(state) is False
    assert loop.schedule_session_title_generation(state) is False
    log.append(sid, "assistant_final_committed", {"content": "latest"})
    assert loop.schedule_session_title_generation(state) is False
    assert reads == ([offset] if indexed else [0, offset])
    assert loop._TITLE_GENERATION_QUEUE.empty()


@pytest.mark.parametrize("name", [
    "新会话", "New Chat", "<think>leak", "/a/b/c", "first", "first\r\nrequest", "first" + "a" * 95,
])
def test_placeholders_keep_unabridged_persisted_inputs_and_deduplicate(title_session, name):
    loop, manager, log, sid, state = title_session
    manager._save_metadata(sid, {"name": name})
    request = ("first" + "a" * 120 if len(name) == 100 else "first\r\nrequest")
    log.append(sid, "message_user", {"content": "earlier steer", "ui_type": "user_steer"})
    log.append(sid, "legacy_ui_event", {"type": "human", "content": "  " + request})
    log.append(sid, "message_user", {"content": "later"})
    log.append(sid, "message_assistant_final", {"content": "answer", "ui_content": "visible"})
    log.append(sid, "message_assistant_final", {"content": " "})
    assert loop.schedule_session_title_generation(state) is True
    assert loop.schedule_session_title_generation(state) is False
    assert loop._TITLE_GENERATION_QUEUE.get_nowait() == (sid, request, "visible")
    assert loop._TITLE_GENERATION_QUEUE.empty()


@pytest.mark.parametrize(("kind", "payload"), [
    ("message_rewritten", {"target_seq": 1, "content": "Stable title edited"}),
    ("message_deleted", {"target_seq": 1}),
    ("visible_range_changed", {"from_seq": 2}),
    ("legacy_truncate_observed", {"before_index": 0}),
    ("runtime_snapshot_compacted", {"ui_events": [{"type": "human", "content": "Stable title edited"}]}),
])
def test_edits_revalidate_the_first_visible_user(title_session, kind, payload):
    loop, manager, log, sid, state = title_session
    log.append(sid, "message_user", {"content": "original"})
    log.append(sid, "message_user", {"content": "Stable title edited"})
    assert not loop.schedule_session_title_generation(state)
    log.append(sid, kind, payload)
    log.append(sid, "message_user", {"content": "Stable title edited"})
    log.append(sid, "assistant_final_committed", {"content": "latest"})
    assert loop.schedule_session_title_generation(state)
    assert loop._TITLE_GENERATION_QUEUE.get_nowait() == (sid, "Stable title edited", "latest")
    manager._save_metadata(sid, {"name": "renamed manually"})
    log.append(sid, "message_assistant_final", {"content": "another answer"})
    assert manager.session_title_user_prefix(sid) == "Stable title edited"


def test_replaced_log_and_steer_only_history_do_not_reuse_stale_prefix(title_session):
    loop, manager, log, sid, state = title_session
    log.append(sid, "message_user", {"content": "original"})
    assert not loop.schedule_session_title_generation(state)
    path = log.event_path(sid)
    path.rename(path.with_suffix(".old"))
    log.append(sid, "message_user", {"ui_type": "user_steer", "content": "Stable title (steer)"})
    assert loop.schedule_session_title_generation(state)
    assert loop._TITLE_GENERATION_QUEUE.get_nowait() == (sid, "Stable title (steer)", "in flight")
    log.append(sid, "message_user", {"content": "ordinary user"})
    assert manager.session_title_user_prefix(sid) == "ordinary user"


def test_restored_row_index_avoids_replaying_older_turns(title_session, monkeypatch):
    from runtime_v2 import RuntimeUiProjection, SessionEventLog

    loop, manager, log, sid, state = title_session
    log.append(sid, "message_user", {"content": "original"})
    log.append(sid, "message_assistant_final", {"content": "reply"})
    projection = RuntimeUiProjection(manager.sessions_dir)
    projection.read_user_turns_light(sid)
    # A fresh process prewarmed the disk index through session summaries.
    monkeypatch.setattr(RuntimeUiProjection, "_title_prefixes", {})
    monkeypatch.setattr(RuntimeUiProjection, "_index_cache", {})
    projection.read_user_turns_light(sid)
    offset = log.event_path(sid).stat().st_size
    log.append(sid, "message_user", {"content": "another"})
    reads = []
    original = SessionEventLog.iter_from_offset

    def counted(self, session_id, start, **kwargs):
        reads.append(start)
        return original(self, session_id, start, **kwargs)

    monkeypatch.setattr(SessionEventLog, "iter_from_offset", counted)
    assert not loop.schedule_session_title_generation(state)
    assert reads == [offset]


def test_replacement_with_equal_timestamp_and_size_uses_current_title_inputs(title_session):
    loop, manager, log, sid, state = title_session
    log.append(sid, "message_user", {"content": "Previous row"})
    assert manager._load_ui_events_for_active_runtime(sid)[0]["content"] == "Previous row"
    assert not loop.schedule_session_title_generation(state)
    path = log.event_path(sid)
    stamp = path.stat().st_mtime_ns
    replacement = path.with_suffix(".new")
    replacement.write_bytes(path.read_bytes().replace(b"Previous row", b"Stable title"))
    os.utime(replacement, ns=(stamp, stamp))
    replacement.replace(path)
    assert loop.schedule_session_title_generation(state)
    assert loop._TITLE_GENERATION_QUEUE.get_nowait() == (sid, "Stable title", "in flight")


@pytest.mark.parametrize("unavailable", [None, OSError("unavailable")])
def test_legacy_or_unavailable_prefix_falls_back_to_full_inputs(title_session, monkeypatch, unavailable):
    loop, manager, log, sid, state = title_session
    log.append(sid, "message_user", {"content": "Stable title request"})
    monkeypatch.setattr(manager, "session_title_user_prefix", Mock(return_value=None, side_effect=unavailable))
    assert loop.schedule_session_title_generation(state)
    assert loop._TITLE_GENERATION_QUEUE.get_nowait() == (sid, "Stable title request", "in flight")


def test_no_ui_read_on_metadata_failure_or_active_workflow(title_session, monkeypatch):
    loop, manager, _, _, state = title_session
    monkeypatch.setattr(manager, "_load_metadata", Mock(side_effect=OSError("unavailable")))
    monkeypatch.setattr(manager, "session_title_user_prefix", lambda *_: pytest.fail("prefix read"))
    monkeypatch.setattr(loop, "_session_title_inputs", lambda *_: pytest.fail("history read"))
    assert not loop.schedule_session_title_generation(state)
    monkeypatch.setattr(loop, "_session_workflow_is_active_for_title", lambda _: True)
    assert not loop.schedule_session_title_generation(state)
    manager._load_metadata.assert_called_once()


def test_worker_rechecks_latest_inputs_and_respects_rename(title_session, monkeypatch):
    loop, manager, log, sid, state = title_session
    manager._save_metadata(sid, {"name": "New Session"})
    log.append(sid, "message_user", {"content": "first"})
    assert loop.schedule_session_title_generation(state)
    log.append(sid, "message_assistant_final", {"content": "now committed"})
    monkeypatch.setattr(manager, "get_session_summary", lambda _: {"id": sid})

    def generate(session, first, final):
        assert (session, first, final) == (sid, "first", "now committed")
        manager.set_session_name(sid, "manual rename")
        return "generated", None

    monkeypatch.setattr(loop, "_generate_session_title_with_diagnostics", generate)
    loop._run_session_title_generation(*loop._TITLE_GENERATION_QUEUE.get_nowait())
    assert manager._load_metadata(sid)["name"] == "manual rename"
