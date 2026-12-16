import json

from history_global_index import _build, gc, indexed_paths, search


def _render(event):
    content = (event.get("payload") or {}).get("content") or ""
    return str(event.get("seq") or 0), str(content)


def _write(path, rows, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def test_build_and_search_by_trigram(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [
        {"seq": 1, "type": "assistant_final_committed", "payload": {"content": "alpha needle"}},
        {"seq": 2, "type": "assistant_final_committed", "payload": {"content": "beta"}},
    ])
    _build(root, path, _render)

    rows = search(root, ["alpha"], limit=10)

    assert rows is not None
    assert rows[0][0] == str(path)
    assert rows[0][3] == "1"
    assert str(path) in indexed_paths(root)


def test_append_keeps_earlier_rows_and_adds_new_ones(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [{"seq": 1, "type": "assistant_final_committed", "payload": {"content": "first needle"}}])
    _build(root, path, _render)
    _write(path, [{"seq": 2, "type": "assistant_final_committed", "payload": {"content": "second needle"}}], mode="a")
    _build(root, path, _render)

    assert search(root, ["first"], limit=10)[0][3] == "1"
    assert search(root, ["second"], limit=10)[0][3] == "2"


def test_compacted_snapshot_files_are_left_to_the_raw_scan(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [
        {"seq": 1, "type": "runtime_snapshot_compacted", "payload": {"ui_events": [
            {"type": "user", "content": "retained question"},
        ]}},
    ])
    _build(root, path, _render)

    assert indexed_paths(root) == set()
    assert search(root, ["retained"], limit=10) in (None, [])


def test_snapshot_rows_are_indexed_when_a_ui_renderer_is_given(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [
        {"seq": 4, "type": "runtime_snapshot_compacted", "payload": {"ui_events": [
            {"type": "user", "content": "retained question"},
            {"type": "final", "content": "retained answer"},
        ]}},
    ])
    _build(root, path, _render, lambda row: str(row.get("content") or ""))

    rows = search(root, ["retained answer"], limit=10)

    assert rows is not None
    assert rows[0][3] == "4:1"
    assert str(path) in indexed_paths(root)


def test_two_character_terms_scan_the_folded_column(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [{"seq": 1, "type": "assistant_final_committed", "payload": {"content": "ab"}}])
    _build(root, path, _render)

    rows = search(root, ["ab"], limit=10)

    assert rows is not None
    assert rows[0][3] == "1"


def test_gc_forgets_deleted_sources(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [{"seq": 1, "type": "assistant_final_committed", "payload": {"content": "gone soon"}}])
    _build(root, path, _render)
    path.unlink()

    assert gc(root) == 1
    assert indexed_paths(root) == set()


def test_tail_rewrite_forces_a_full_rebuild(tmp_path):
    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [{"seq": 1, "type": "assistant_final_committed", "payload": {"content": "old tail needle"}}])
    _build(root, path, _render)

    # Rewrite the whole file and grow it: only a boundary check can spot this.
    _write(path, [
        {"seq": 1, "type": "assistant_final_committed", "payload": {"content": "new head"}},
        {"seq": 2, "type": "assistant_final_committed", "payload": {"content": "new tail needle"}},
    ])
    _build(root, path, _render)

    assert search(root, ["old"], limit=5) == []
    assert search(root, ["new tail"], limit=5)[0][3] == "2"


def test_corrupt_database_is_rebuilt_automatically(tmp_path):
    from history_global_index import db_path

    root = tmp_path / "sessions"
    path = root / "s1" / "events.jsonl"
    _write(path, [{"seq": 1, "type": "assistant_final_committed", "payload": {"content": "recover needle"}}])
    root.mkdir(parents=True, exist_ok=True)
    db_path(root).write_bytes(b"not a valid sqlite database")

    # Read path cleans up corrupt file and falls back cleanly.
    assert search(root, ["recover"], limit=5) is None
    # Write path recreates a healthy index automatically.
    _build(root, path, _render)
    rows = search(root, ["recover"], limit=5)
    assert rows and rows[0][3] == "1"


def test_search_orders_by_mtime_and_filters_allowed_paths_and_archives(tmp_path):
    import os

    root = tmp_path / "sessions"
    old_path = root / "s_old" / "events.jsonl"
    new_path = root / "s_new" / "events.jsonl"
    arch_path = root / "s_old" / "history_context_archives" / "20261111T000000Z-abc.jsonl"
    _write(old_path, [{"seq": i + 1, "type": "user_turn_committed", "payload": {"content": f"shared term {i}"}} for i in range(10)])
    _write(new_path, [{"seq": 1, "type": "user_turn_committed", "payload": {"content": "shared term newest"}}])
    _write(arch_path, [{"kind": "message", "item_id": "m000001", "role": "user", "content": "shared term archive"}])
    os.utime(old_path, (1000, 1000))
    os.utime(new_path, (2000000000, 2000000000))

    _build(root, old_path, _render)
    _build(root, new_path, _render)
    _build(root, arch_path, lambda row: (f"archive:a1:item:{row.get('item_id')}", row.get("content", "")))

    rows = search(
        root,
        ["shared"],
        limit=2,
        allowed_paths=[str(new_path), str(old_path)],
        exclude_archives=True,
        order_by_mtime=True,
    )
    assert rows is not None
    assert rows[0][0] == str(new_path.resolve())
    assert all(not r[3].startswith("archive:") for r in rows)


def test_warm_supports_multiple_roots_independently(tmp_path):
    import time
    from history_global_index import _queue, path_is_indexed, warm

    r1 = tmp_path / "root1"
    r2 = tmp_path / "root2"
    p1 = r1 / "s1" / "events.jsonl"
    p2 = r2 / "s2" / "events.jsonl"
    _write(p1, [{"seq": 1, "type": "user_turn_committed", "payload": {"content": "root one alpha"}}])
    _write(p2, [{"seq": 1, "type": "user_turn_committed", "payload": {"content": "root two beta"}}])

    warm(r1, [(p1, _render, None)])
    warm(r2, [(p2, _render, None)])
    _queue.join()
    # Give worker a brief moment after task_done to flush commit.
    for _ in range(20):
        if path_is_indexed(r1, p1) and path_is_indexed(r2, p2):
            break
        time.sleep(0.05)

    assert path_is_indexed(r1, p1)
    assert path_is_indexed(r2, p2)
    assert search(r1, ["alpha"], limit=5)[0][0] == str(p1.resolve())
    assert search(r2, ["beta"], limit=5)[0][0] == str(p2.resolve())
    assert search(r1, ["beta"], limit=5) == []
