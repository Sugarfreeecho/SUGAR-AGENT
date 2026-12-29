"""Cache pressure must never turn a pending projection into a stale read."""
import gc
import json
import os
import threading
import weakref
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

import pytest

from runtime_v2 import RuntimeHistoryOps, RuntimeMirror, SessionEventLog, SnapshotStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_memory_cache", OrderedDict())
    monkeypatch.setenv("RUNTIME_V2_ASYNC_SNAPSHOT_CHECKPOINTS", "true")
    monkeypatch.setenv("RUNTIME_V2_SNAPSHOT_INLINE_GRACE_MS", "0")
    monkeypatch.setenv("RUNTIME_V2_SNAPSHOT_CHECKPOINT_EVENTS", "32")
    return SnapshotStore(tmp_path)


def test_clean_lru_uses_bytes_and_cold_update_survives_immediate_eviction(store, monkeypatch):
    for sid in ("a", "b"):
        store.write(sid, {"last_seq": 1, "payload": sid * 100})
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", store.path("a").stat().st_size * 2)
    a = store.read_for_update("a")
    store.write("c", {"last_seq": 1, "payload": "c" * 100})
    assert list(store._memory_cache) == [store._cache_key(store.path(sid)) for sid in ("a", "c")]
    assert store.read_for_update("a") is a
    assert store.read("b")["payload"] == "b" * 100
    small = list(store._memory_cache)
    big = {"last_seq": 5, "values": ["x" * 512]}
    store.write("big", big)
    assert list(store._memory_cache) == small
    assert store.read_for_update("big") == big
    assert list(store._memory_cache) == small


@pytest.mark.parametrize("new_seq", [2, 3])
def test_finishing_an_old_checkpoint_does_not_unpin_a_new_publication(store, monkeypatch, new_seq):
    monkeypatch.setattr(SnapshotStore, "_CACHE_ENTRIES", 1)
    store.write("s", {"last_seq": 1})
    entered, release = threading.Event(), threading.Event()
    write = store._write_file

    def blocked(path, snapshot):
        if snapshot.get("data") == "older":
            entered.set()
            assert release.wait(3)
        write(path, snapshot)

    monkeypatch.setattr(store, "_write_file", blocked)
    older = {"last_seq": 2, "data": "older"}
    latest = {"last_seq": new_seq, "data": "newer"}
    store._schedule_checkpoint("s", older)
    try:
        assert entered.wait(2)
        assert not store.write_checkpointed("s", latest)
        store.write("pressure", {"last_seq": 1})
        assert store.read_for_update("s") is latest
    finally:
        release.set()
        assert store.wait_for_checkpoint("s")
    assert json.loads(store.path("s").read_text()) == older
    store.write("pressure", {"last_seq": 2})
    assert store.read_for_update("s") is latest
    store.write("s", latest)
    store.write("pressure", {"last_seq": 3})
    assert store._cache_key(store.path("s")) not in store._memory_cache
    assert store.read("s") == latest


def test_failed_publication_stays_pinned_until_cancel(store, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    original = store._write_file

    def fail(*_args):
        raise OSError("test write failure")

    monkeypatch.setattr(store, "_write_file", fail)
    store.write_checkpointed("s", {"last_seq": 1, "payload": "unwritten"})
    assert store.wait_for_checkpoint("s")
    assert store.checkpoint_status("s")["last_error"]
    monkeypatch.setattr(store, "_write_file", original)
    store.write("other", {"last_seq": 1})
    assert store.read("s")["payload"] == "unwritten"
    assert store.cancel_checkpoint("s")
    assert not store.write_checkpointed("s", {"last_seq": 2})
    assert store.read("s") == {}


def test_pressure_checkpoints_terminal_and_supports_branch_and_recovery(store, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    mirror = RuntimeMirror(store.root)
    mirror.mirror_run_started("s", "run")
    assert store.wait_for_checkpoint("s")
    mirror.append("s", "message_user", {"content": "original"}, run_id="run", raise_on_error=True)
    assert store.read_for_update("s")["active_runs"]
    assert json.loads(store.path("s").read_text())["last_seq"] == 1
    mirror.mirror_run_finished("s", "run")
    assert store.wait_for_checkpoint("s")
    assert not store._memory_cache
    assert json.loads(store.path("s").read_text())["last_seq"] == 3
    log = SessionEventLog(store.root)
    log.append("s", "message_assistant_final", {"content": "recovered"})
    assert store.read_consistent_view("s")["last_seq"] == 4
    RuntimeHistoryOps(store.root).create_branch("fork", "s", 4)
    assert [row["payload"]["content"] for row in store.read_consistent("fork")["visible_messages"]] == [
        "original", "recovered",
    ]
    assert store.read_for_update("s")["last_seq"] == 4


def test_evicted_concurrent_replacement_cannot_republish_old_data(store, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    store.write("s", {"last_seq": 3, "text": "one"})
    stamp = store.path("s").stat().st_mtime_ns
    read = json.load
    entered, release = threading.Event(), threading.Event()

    def delayed(*args, **kwargs):
        data = read(*args, **kwargs)
        entered.set()
        assert release.wait(3)
        return data

    monkeypatch.setattr(json, "load", delayed)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(store.read_for_update, "s")
        try:
            assert entered.wait(2)
            store.write("s", {"last_seq": 3, "text": "two"})
            os.utime(store.path("s"), ns=(stamp, stamp))
        finally:
            release.set()
        assert future.result(timeout=3)["text"] == "two"


def test_idle_checkpoint_worker_releases_last_job(store, monkeypatch):
    class Snapshot(dict):
        pass

    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    snapshot = Snapshot(last_seq=1, value="example")
    reference = weakref.ref(snapshot)
    assert store.write_checkpointed("s", snapshot)
    assert store.wait_for_checkpoint("s")
    del snapshot
    gc.collect()
    assert reference() is None


def test_evicted_snapshot_and_stale_worker_recognize_replaced_event_log(store, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    log = SessionEventLog(store.root)
    log.append("s", "message_user", {"content": "old text"})
    before = store.read_consistent_view("s")
    path = log.event_path("s")
    stamp = path.stat().st_mtime_ns
    replaced = path.with_suffix(".new")
    replaced.write_bytes(path.read_bytes().replace(b"old text", b"new text"))
    os.utime(replaced, ns=(stamp, stamp))
    replaced.replace(path)
    current = store.read_consistent_view("s")
    assert current["visible_messages"][0]["payload"]["content"] == "new text"
    assert store.wait_for_checkpoint("s")
    store._write_background_checkpoint("s", before)
    assert store.read("s")["visible_messages"][0]["payload"]["content"] == "new text"


def test_cancel_during_cold_load_blocks_late_publication_and_rebuild(store, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    SessionEventLog(store.root).append("s", "message_user", {"content": "old text"})
    before = store.read_consistent_view("s")
    load = json.load

    def cancel_after_read(*args, **kwargs):
        data = load(*args, **kwargs)
        assert store.cancel_checkpoint("s")
        return data

    with monkeypatch.context() as patch:
        patch.setattr(json, "load", cancel_after_read)
        assert store.read_for_update("s") == {}
    store.path("s").unlink()
    assert store.read_consistent_view("s") == {}
    store.write("s", before)
    assert not store.path("s").exists()


def test_concurrent_runs_under_pressure_keep_pending_views_and_recover(store, monkeypatch):
    monkeypatch.setattr(SnapshotStore, "_CACHE_FILE_BYTES", 1)
    sessions = [f"session-{i}" for i in range(8)]

    def start(sid):
        mirror = RuntimeMirror(store.root)
        assert mirror.mirror_run_started(sid, "r")
        assert store.wait_for_checkpoint(sid)
        mirror.append(sid, "message_user", {"content": sid}, run_id="r", raise_on_error=True)
        return store.read_for_update(sid)

    def finish(sid):
        assert RuntimeMirror(store.root).mirror_run_finished(sid, "r")
        assert store.wait_for_checkpoint(sid)

    with ThreadPoolExecutor(len(sessions)) as pool:
        views = list(pool.map(start, sessions))
        assert all(store.read_for_update(sid) is view for sid, view in zip(sessions, views))
        list(pool.map(finish, sessions))
    assert not store._memory_cache
    for sid, view in zip(sessions, views):
        assert view["last_seq"] == 2 and view["active_runs"]
        recovered = store.read_consistent_view(sid)
        assert recovered["last_seq"] == 3 and not recovered["active_runs"]
        assert recovered["visible_messages"][0]["payload"]["content"] == sid
