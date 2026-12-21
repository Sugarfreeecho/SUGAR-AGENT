import json
import uuid
from pathlib import Path


class _SessionManager:
    def __init__(self, root: Path):
        self.sessions_dir = root

    @staticmethod
    def _normalize_session_id(value: str) -> str:
        return str(uuid.UUID(str(value)))

    def _resolve_session_path(self, session_id: str) -> Path:
        sid = self._normalize_session_id(session_id)
        path = (self.sessions_dir / sid).resolve()
        path.relative_to(self.sessions_dir.resolve())
        return path


def _write_event(manager, session_id, seq, content):
    session_dir = manager._resolve_session_path(session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    event = {
        "schema_version": 1,
        "seq": seq,
        "timestamp": "2026-09-20T00:00:00Z",
        "type": "assistant_final_committed",
        "session_id": session_id,
        "payload": {"content": content},
    }
    (session_dir / "events.jsonl").write_text(
        json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def test_archive_excerpt_preserves_dialogue_and_references_omitted_fields(tmp_path):
    from agent_messages import AssistantMessage, ToolMessage, UserMessage
    from history_context import active_excerpt, archive_messages

    manager = _SessionManager(tmp_path)
    session_id = str(uuid.uuid4())
    assistant = AssistantMessage(
        content="assistant final",
        tool_calls=[{"name": "read_file", "args": {"path": "x"}, "id": "call-1"}],
        additional_kwargs={"reasoning_content": "private reasoning"},
    )
    archive = archive_messages(
        manager,
        session_id,
        [
            UserMessage(content="user question"),
            assistant,
            ToolMessage(content="large private tool result", tool_call_id="call-1"),
        ],
        reason="test",
    )

    excerpt = active_excerpt(archive, max_chars=8_000)

    assert "用户: user question" in excerpt
    assert "助手: assistant final" in excerpt
    assert "private reasoning" not in excerpt
    assert "large private tool result" not in excerpt
    assert "[推理已归档 ref=history:" in excerpt
    assert "[工具调用已归档 ref=history:" in excerpt
    assert "[工具结果已归档 ref=history:" in excerpt
    assert Path(archive["path"]).is_file()


def test_archive_excerpt_replaces_only_oversized_visible_body(tmp_path):
    from agent_messages import AssistantMessage, UserMessage
    from history_context import active_excerpt, archive_messages

    manager = _SessionManager(tmp_path)
    session_id = str(uuid.uuid4())
    archive = archive_messages(
        manager,
        session_id,
        [UserMessage(content="u" * 4_000), AssistantMessage(content="short answer")],
        reason="test",
    )

    excerpt = active_excerpt(archive, max_chars=500)

    assert "[用户正文过长，已归档 ref=history:" in excerpt
    assert "助手: short answer" in excerpt


def test_history_context_search_and_read_current_and_global(tmp_path):
    from agent_messages import UserMessage
    from history_context import archive_messages, history_context

    manager = _SessionManager(tmp_path)
    current_id = str(uuid.uuid4())
    other_id = str(uuid.uuid4())
    _write_event(manager, current_id, 1, "current event needle")
    _write_event(manager, other_id, 2, "global-only evidence")
    archive = archive_messages(
        manager,
        current_id,
        [UserMessage(content="archived special phrase")],
        reason="test",
    )

    current = history_context(
        manager, current_id, action="search", scope="current", query="special phrase"
    )
    assert len(current["results"]) == 1
    assert current["results"][0]["content"] == "用户：archived special phrase"
    assert set(current["results"][0]) == {"ref", "content"}
    item_ref = current["results"][0]["ref"]
    item = history_context(
        manager, current_id, action="read", scope="current", ref=item_ref
    )
    assert item == {"content": "用户：archived special phrase"}

    whole_archive = history_context(
        manager, current_id, action="read", scope="current", ref=archive["ref"]
    )
    assert whole_archive == {"content": "用户：archived special phrase"}

    assert history_context(
        manager, current_id, action="search", scope="current", query="global-only"
    )["results"] == []
    global_result = history_context(
        manager, current_id, action="search", scope="global", query="global-only"
    )
    assert len(global_result["results"]) == 1
    assert global_result["results"][0]["session_id"] == other_id
    assert global_result["results"][0]["content"] == "助手：global-only evidence"
    assert "source_file" not in global_result["results"][0]

    sourced = history_context(
        manager,
        current_id,
        action="search",
        scope="current",
        query="current event",
        include_source=True,
    )
    assert sourced["results"][0]["content"] == "助手：current event needle"
    assert sourced["results"][0]["source_file"].endswith("events.jsonl")


def test_history_context_hides_storage_metadata_and_irrelevant_matches(tmp_path):
    from history_context import history_context

    manager = _SessionManager(tmp_path)
    session_id = str(uuid.uuid4())
    session_dir = manager._resolve_session_path(session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    events = [
        {
            "schema_version": 1,
            "seq": 7,
            "timestamp": "2026-09-20T00:00:00Z",
            "type": "assistant_final_committed",
            "session_id": session_id,
            "run_id": "irrelevant-run-id",
            "payload": {"content": "clean answer", "internal_counter": 999},
        },
        {
            "schema_version": 1,
            "seq": 8,
            "timestamp": "2026-09-20T00:00:01Z",
            "type": "run_heartbeat",
            "session_id": session_id,
            "payload": {"internal_counter": "metadata-only-needle"},
        },
        {
            "schema_version": 1,
            "seq": 9,
            "timestamp": "2026-09-20T00:00:02Z",
            "type": "assistant_final_committed",
            "session_id": session_id,
            "payload": {"content": "clean answer"},
        },
    ]
    (session_dir / "events.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8",
    )

    result = history_context(
        manager, session_id, action="search", scope="current", query="clean answer"
    )
    assert len(result["results"]) == 1
    assert result["results"][0]["content"] == "助手：clean answer"
    assert "timestamp" not in json.dumps(result, ensure_ascii=False)
    assert "schema_version" not in json.dumps(result, ensure_ascii=False)
    assert history_context(
        manager,
        session_id,
        action="search",
        scope="current",
        query="metadata-only-needle",
    )["results"] == []
    no_hit_with_source = history_context(
        manager,
        session_id,
        action="search",
        scope="current",
        query="metadata-only-needle",
        include_source=True,
    )
    assert no_hit_with_source["results"] == []
    assert no_hit_with_source["source_files"] == [str(session_dir / "events.jsonl")]

    read = history_context(
        manager,
        session_id,
        action="read",
        scope="current",
        ref=result["results"][0]["ref"],
    )
    assert read == {"content": "助手：clean answer"}


def test_history_context_is_registered_as_read_only_host_tool():
    import builtin_host_tools  # noqa: F401
    from agent_tools import OPENAI_TOOL_DEFINITIONS
    from host_tool_registry import host_tool_invokers

    names = [item["function"]["name"] for item in OPENAI_TOOL_DEFINITIONS]
    assert "history_context" in names
    assert host_tool_invokers.has("history_context")
    policy = host_tool_invokers.policy("history_context")
    assert policy.effect == "read"
    assert policy.parallel_safe is True


def test_history_context_searches_compacted_snapshot_rows(tmp_path):
    from history_context import history_context

    manager = _SessionManager(tmp_path)
    session_id = str(uuid.uuid4())
    session_dir = manager._resolve_session_path(session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    events = [
        {
            "schema_version": 1,
            "seq": 1,
            "type": "message_user",
            "session_id": session_id,
            "payload": {"content": "live row"},
        },
        {
            "schema_version": 1,
            "seq": 2,
            "type": "runtime_snapshot_compacted",
            "session_id": session_id,
            "payload": {
                "snapshot": {},
                "ui_events": [
                    {"type": "user", "content": "snapshot needle question"},
                    {"type": "final", "content": "snapshot needle answer"},
                    {"type": "tool_call", "tool": "read_file", "args": {"path": "x"}},
                ],
            },
        },
    ]
    (session_dir / "events.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8",
    )

    result = history_context(
        manager, session_id, action="search", scope="current", query="snapshot needle"
    )

    assert [item["content"] for item in result["results"]] == [
        "用户：snapshot needle question",
        "助手：snapshot needle answer",
    ]
    ref = result["results"][0]["ref"]
    assert ref == f"history:{session_id}:event:2:ui:0"
    read = history_context(manager, session_id, action="read", scope="current", ref=ref)
    assert read == {"content": "用户：snapshot needle question"}

    tool = history_context(
        manager, session_id, action="search", scope="current", query="read_file"
    )
    assert tool["results"][0]["content"].startswith("工具结果（工具=read_file）：")


def test_file_prefilter_sees_terms_across_chunk_boundaries(tmp_path, monkeypatch):
    import history_context

    monkeypatch.setattr(history_context, "_SCAN_CHUNK", 8)
    path = tmp_path / "events.jsonl"
    path.write_bytes(b'{"a":1}\n1234567890needle\n')

    assert history_context._file_may_contain(path, ["needle"]) is True
    assert history_context._file_may_contain(path, ["needle", "absent"]) is False


def test_global_search_uses_the_cross_session_index(tmp_path):
    import history_global_index
    from history_context import _render_event_row, history_context

    manager = _SessionManager(tmp_path)
    session_ids = []
    for index in range(9):
        session_id = str(uuid.uuid4())
        _write_event(manager, session_id, 1, f"session {index} needle")
        session_ids.append(session_id)
        path = manager._resolve_session_path(session_id) / "events.jsonl"
        history_global_index._build(tmp_path, path, _render_event_row)

    result = history_context(
        manager, session_ids[0], action="search", scope="global", query="needle", limit=5
    )

    assert len(result["results"]) == 5
    assert all("session_id" in item for item in result["results"])


def test_current_scope_reads_compacted_rows_from_the_global_index(tmp_path):
    import history_global_index
    from history_context import _render_event_row, _ui_row_text, history_context

    manager = _SessionManager(tmp_path)
    session_id = str(uuid.uuid4())
    session_dir = manager._resolve_session_path(session_id)
    session_dir.mkdir(parents=True)
    (session_dir / "events.jsonl").write_text(
        json.dumps({
            "seq": 1,
            "type": "runtime_snapshot_compacted",
            "payload": {"ui_events": [{"type": "user", "content": "indexed snapshot needle"}]},
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    history_global_index._build(
        tmp_path, session_dir / "events.jsonl", _render_event_row, _ui_row_text
    )

    result = history_context(
        manager, session_id, action="search", scope="current", query="snapshot needle"
    )

    assert len(result["results"]) == 1
    assert result["results"][0]["ref"].endswith(":ui:0")


def test_archives_are_indexed_and_readable_through_the_same_index(tmp_path):
    import history_global_index
    from history_context import _archive_renderer, history_context

    manager = _SessionManager(tmp_path)
    session_id = str(uuid.uuid4())
    session_dir = manager._resolve_session_path(session_id)
    archive_dir = session_dir / "history_context_archives"
    archive_dir.mkdir(parents=True)
    archive_id = "20260101T000000000000Z-abc"
    archive = archive_dir / f"{archive_id}.jsonl"
    archive.write_text(
        json.dumps(
            {"kind": "message", "item_id": "m000001", "role": "user", "content": "archived needle"},
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    history_global_index._build(tmp_path, archive, _archive_renderer(archive), None)

    result = history_context(
        manager, session_id, action="search", scope="current", query="archived needle"
    )

    assert len(result["results"]) == 1
    ref = result["results"][0]["ref"]
    assert ref == f"history:{session_id}:archive:{archive_id}:item:m000001"
    read = history_context(manager, session_id, action="read", scope="current", ref=ref)
    assert read == {"content": "用户：archived needle"}


def test_global_search_with_indexed_archives_and_newest_first_visibility(tmp_path, monkeypatch):
    import os
    import history_global_index as hgi
    import session_visibility as sv

    root = tmp_path / "sessions"
    sids = [f"22222222-2222-4222-8222-{i:012d}" for i in range(10)]
    for i, sid in enumerate(sids):
        sdir = root / sid
        sdir.mkdir(parents=True, exist_ok=True)
        if i == 0:
            lines = "\n".join(
                json.dumps(
                    {"seq": k + 1, "type": "user_turn_committed", "payload": {"content": f"old_{k} global_needle"}},
                    ensure_ascii=False,
                )
                for k in range(50)
            ) + "\n"
            (sdir / "events.jsonl").write_text(lines, encoding="utf-8")
            os.utime(sdir / "events.jsonl", (1000, 1000))
        elif i == 9:
            (sdir / "events.jsonl").write_text(
                json.dumps(
                    {"seq": 1, "type": "user_turn_committed", "payload": {"content": "newest_hit global_needle"}},
                    ensure_ascii=False,
                ) + "\n",
                encoding="utf-8",
            )
            os.utime(sdir / "events.jsonl", (1900000000, 1900000000))
        else:
            (sdir / "events.jsonl").write_text(
                json.dumps(
                    {"seq": 1, "type": "user_turn_committed", "payload": {"content": f"filler {i}"}},
                    ensure_ascii=False,
                ) + "\n",
                encoding="utf-8",
            )
            os.utime(sdir / "events.jsonl", (2000 + i, 2000 + i))

    arch_dir = root / sids[0] / "history_context_archives"
    arch_dir.mkdir(parents=True, exist_ok=True)
    arch_file = arch_dir / "20261111T000000000000Z-deadbeef.jsonl"
    arch_file.write_text(
        json.dumps({"kind": "meta", "version": 1}) + "\n"
        + json.dumps(
            {"kind": "message", "item_id": "m000001", "role": "user", "content": "archive_only_needle"},
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )

    import history_context as hc
    from history_context import history_context

    for sid in sids:
        hgi._build(root, root / sid / "events.jsonl", hc._render_event_row, hc._ui_row_text)
    hgi._build(root, arch_file, hc._archive_renderer(arch_file), None)

    manager = _SessionManager(root)
    monkeypatch.setattr(sv, "visible_session_ids", lambda sm, cur, all_sids, level=None: set(all_sids))

    # 1. Indexed archive hits must not crash global search and must still be returned.
    arch_res = history_context(manager, sids[1], action="search", scope="global", query="archive_only_needle")
    assert len(arch_res["results"]) == 1
    assert "archive:20261111T000000000000Z-deadbeef:item:m000001" in arch_res["results"][0]["ref"]

    # 2. Newest session must appear first even when an older session has 50 matching rows.
    order_res = history_context(manager, sids[9], action="search", scope="global", query="global_needle", limit=5)
    assert order_res["results"]
    assert order_res["results"][0]["session_id"] == sids[9]

    # 3. Invisible sessions occupying older rows must not starve visible sessions.
    monkeypatch.setattr(
        sv,
        "visible_session_ids",
        lambda sm, cur, all_sids, level=None: {s for s in all_sids if s != sids[0]},
    )
    vis_res = history_context(manager, sids[9], action="search", scope="global", query="global_needle", limit=5)
    assert [r["session_id"] for r in vis_res["results"]] == [sids[9]]


def test_raw_scan_handles_non_ascii_uppercase_and_snapshot_non_dict_ui_indices(tmp_path):
    from history_context import history_context

    sid = "33333333-3333-4333-8333-333333333333"
    sdir = tmp_path / "sessions" / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "events.jsonl").write_text(
        json.dumps(
            {
                "seq": 7,
                "type": "runtime_snapshot_compacted",
                "payload": {
                    "ui_events": [
                        "non-dict-placeholder",
                        {"type": "user", "content": "ПРИВЕТ ÜBER secret"},
                    ]
                },
            },
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    manager = _SessionManager(tmp_path / "sessions")

    res = history_context(manager, sid, action="search", scope="current", query="привет über")
    assert len(res["results"]) == 1
    # Original index in ui_events is 1 (not 0), matching _read_ref.
    assert res["results"][0]["ref"] == f"history:{sid}:event:7:ui:1"
    read = history_context(manager, sid, action="read", scope="current", ref=res["results"][0]["ref"])
    assert "ПРИВЕТ ÜBER secret" in read["content"]


def test_history_context_tags_truncated_and_deleted_events_on_search_and_read(tmp_path):
    import history_global_index as hgi
    from history_context import (
        DELETED_TAG,
        _render_event_row,
        _ui_row_text,
        history_context,
    )
    from runtime_v2 import RuntimeHistoryOps

    sid = str(uuid.uuid4())
    ops = RuntimeHistoryOps(tmp_path)
    u1 = ops.commit_user_turn(sid, "keep_alpha shared_token", operation_id="u1")
    a1 = ops.commit_assistant_final(sid, "keep_beta", operation_id="a1")
    u2 = ops.commit_user_turn(sid, "removed_gamma shared_token", operation_id="u2")
    a2 = ops.commit_assistant_final(sid, "removed_delta", operation_id="a2")
    ops.truncate_visible_history_before_seq(
        sid, target_seq=u2.seq, keep_to_seq=a1.seq, reason="runtime_v2_truncate",
    )
    u2_new = ops.commit_user_turn(sid, "rewritten_epsilon shared_token", operation_id="u2-new")
    # Also test standalone message_deleted on one post-truncate turn.
    u3 = ops.commit_user_turn(sid, "single_deleted_zeta", operation_id="u3")
    ops.delete_message(sid, u3.seq, reason="single_delete")

    manager = _SessionManager(tmp_path)

    def verify_queries():
        # 1) Active kept turn -> no deleted tag/flag.
        kept = history_context(manager, sid, action="search", scope="current", query="keep_alpha")
        assert len(kept["results"]) == 1
        assert kept["results"][0]["content"] == "用户：keep_alpha shared_token"
        assert "deleted" not in kept["results"][0]
        read_kept = history_context(manager, sid, action="read", scope="current", ref=kept["results"][0]["ref"])
        assert read_kept == {"content": "用户：keep_alpha shared_token"}

        # 2) Truncated turn -> tagged [已删除] and deleted=True on both search and read.
        removed = history_context(manager, sid, action="search", scope="current", query="removed_gamma")
        assert len(removed["results"]) == 1
        assert removed["results"][0]["content"].startswith(f"{DELETED_TAG} 用户：removed_gamma")
        assert removed["results"][0]["deleted"] is True
        read_removed = history_context(manager, sid, action="read", scope="current", ref=removed["results"][0]["ref"])
        assert read_removed["deleted"] is True
        assert read_removed["content"].startswith(f"{DELETED_TAG} 用户：removed_gamma")

        # 3) Truncated assistant reply -> also tagged [已删除].
        removed_a = history_context(manager, sid, action="search", scope="current", query="removed_delta")
        assert len(removed_a["results"]) == 1
        assert removed_a["results"][0]["deleted"] is True
        assert removed_a["results"][0]["content"] == f"{DELETED_TAG} 助手：removed_delta"

        # 4) Rewritten turn written AFTER truncate -> active (NOT tagged).
        rewritten = history_context(manager, sid, action="search", scope="current", query="rewritten_epsilon")
        assert len(rewritten["results"]) == 1
        assert "deleted" not in rewritten["results"][0]
        assert rewritten["results"][0]["content"] == "用户：rewritten_epsilon shared_token"

        # 5) Standalone message_deleted -> tagged [已删除].
        single = history_context(manager, sid, action="search", scope="current", query="single_deleted_zeta")
        assert len(single["results"]) == 1
        assert single["results"][0]["deleted"] is True
        assert single["results"][0]["content"] == f"{DELETED_TAG} 用户：single_deleted_zeta"

    # Verify on raw scan path.
    verify_queries()

    # Verify identical behavior via global SQLite index path.
    hgi._build(tmp_path, tmp_path / sid / "events.jsonl", _render_event_row, _ui_row_text)
    verify_queries()

    # Verify identical text in a deleted turn never hides a later active turn with the same text.
    ops.truncate_visible_history_before_seq(
        sid, target_seq=u2_new.seq, keep_to_seq=a1.seq, reason="runtime_v2_truncate",
    )
    ops.commit_user_turn(sid, "rewritten_epsilon shared_token", operation_id="u2-again")
    both = history_context(manager, sid, action="search", scope="current", query="rewritten_epsilon")
    assert len(both["results"]) == 2
    assert any(r.get("deleted") is True and r["content"].startswith(DELETED_TAG) for r in both["results"])
    assert any("deleted" not in r and not r["content"].startswith(DELETED_TAG) for r in both["results"])


def test_history_context_tags_deleted_compacted_ui_rows_and_archives(tmp_path):
    import history_global_index as hgi
    from agent_messages import UserMessage
    from history_context import (
        DELETED_TAG,
        _archive_renderer,
        _render_event_row,
        _ui_row_text,
        archive_messages,
        history_context,
    )
    from runtime_v2 import RuntimeHistoryOps, RuntimeV2LogCompactionService

    sid = str(uuid.uuid4())
    manager = _SessionManager(tmp_path)
    ops = RuntimeHistoryOps(tmp_path)
    u1 = ops.commit_user_turn(sid, "compacted_keep_one", operation_id="u1")
    a1 = ops.commit_assistant_final(sid, "compacted_keep_ans", operation_id="a1")
    u2 = ops.commit_user_turn(sid, "compacted_drop_two", operation_id="u2")
    ops.commit_assistant_final(sid, "compacted_drop_ans", operation_id="a2")
    for i in range(20):
        ops._append_and_snapshot(sid, "status", {"content": f"pad-{i}-" + "x" * 200})

    compact_res = RuntimeV2LogCompactionService(tmp_path).compact(sid, keep_backup=False)
    assert compact_res["compacted"] is True

    # Add an archive referenced by a post-compaction event, then truncate back to a1.
    arch = archive_messages(manager, sid, [UserMessage(content="archived_truncated_secret")], reason="test")
    ops.commit_user_turn(sid, f"summary referencing {arch['ref']}", operation_id="u3")
    ops.truncate_visible_history_before_seq(
        sid, target_seq=u2.seq, keep_to_seq=a1.seq, reason="runtime_v2_truncate",
    )

    def check():
        kept = history_context(manager, sid, action="search", scope="current", query="compacted_keep_one")
        assert len(kept["results"]) == 1
        assert "deleted" not in kept["results"][0]
        assert not kept["results"][0]["content"].startswith(DELETED_TAG)

        dropped = history_context(manager, sid, action="search", scope="current", query="compacted_drop_two")
        assert len(dropped["results"]) == 1
        assert dropped["results"][0]["deleted"] is True
        assert dropped["results"][0]["content"].startswith(f"{DELETED_TAG} 用户：compacted_drop_two")
        read_dropped = history_context(manager, sid, action="read", scope="current", ref=dropped["results"][0]["ref"])
        assert read_dropped["deleted"] is True
        assert read_dropped["content"].startswith(f"{DELETED_TAG} 用户：compacted_drop_two")

        dropped_arch = history_context(manager, sid, action="search", scope="current", query="archived_truncated_secret")
        assert len(dropped_arch["results"]) == 1
        assert dropped_arch["results"][0]["deleted"] is True
        assert dropped_arch["results"][0]["content"].startswith(f"{DELETED_TAG} 用户：archived_truncated_secret")
        read_arch = history_context(manager, sid, action="read", scope="current", ref=dropped_arch["results"][0]["ref"])
        assert read_arch["deleted"] is True
        assert read_arch["content"].startswith(f"{DELETED_TAG} 用户：archived_truncated_secret")

    check()
    hgi._build(tmp_path, tmp_path / sid / "events.jsonl", _render_event_row, _ui_row_text)
    hgi._build(tmp_path, Path(arch["path"]), _archive_renderer(Path(arch["path"])), None)
    check()
