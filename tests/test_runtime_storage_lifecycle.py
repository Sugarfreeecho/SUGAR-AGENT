"""Recovery and resource checks, all data confined to the fixture."""
import json

import pytest


@pytest.fixture
def metrics(tmp_path, monkeypatch):
    import execution_metrics as m
    monkeypatch.setattr(m, "_root", tmp_path)
    monkeypatch.setattr(m, "_path_resolver", None)
    for name in ("_sessions", "_flush_deadlines"):
        monkeypatch.setattr(m, name, {})
    for name in ("_heartbeat_controls", "_flush_failed_sessions", "_flush_active_sessions",
                 "_dirty_sessions", "_deferred_release"):
        monkeypatch.setattr(m, name, set())
    monkeypatch.setattr(m, "_FLUSH_DELAY_SEC", 3600)
    return m


def test_read_only_metrics_snapshots_do_not_rewrite_clean_history(metrics, monkeypatch):
    metrics.record_request("s", "r", 1, tokens=1)
    metrics.flush("s")
    writes = []
    monkeypatch.setattr(metrics, "_write_now", lambda *args: writes.append(args))
    for _ in range(3):
        assert metrics.snapshot("s")["runs"][0]["requests"][0]["tokens"] == 1
    assert not writes


def test_metrics_failed_commit_keeps_last_disk_and_retries_latest(metrics, monkeypatch, tmp_path):
    metrics.record_request("s", "r", 1, tokens=1)
    metrics.flush("s")
    path = metrics._path("s")
    before = path.read_bytes()
    replace = metrics.os.replace

    def full(source, destination):
        if destination == path:
            raise OSError("disk full")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(metrics.os, "replace", full)
        metrics.record_request("s", "r", 1, tokens=2)
        metrics.finish_run("s", "r", "done")
        assert path.read_bytes() == before
        assert "s" in metrics._flush_failed_sessions
        assert "s" in metrics._sessions
        assert not list(path.parent.glob("*.tmp"))
    metrics.flush()
    assert "s" not in metrics._flush_failed_sessions
    assert json.loads(path.read_bytes())["runs"][0]["requests"][0]["tokens"] == 2


def test_finished_metrics_reload_and_late_update_with_50_independent_sessions(metrics):
    for i in range(50):
        metrics.record_request(str(i), "r", 1, tokens=i)
    metrics.flush()
    assert len(metrics._sessions) == 50
    metrics.record_request("2", "next", 1, tokens=200)
    for i in range(50):
        metrics.finish_run(str(i), "r", "done")
    assert set(metrics._sessions) == {"2"}
    assert len(metrics.list_sessions()["sessions"]) == 50
    assert len(metrics.snapshot_all()["sessions"]) == 50
    metrics.record_usage("3", "r", 1, {"prompt_tokens": 31})
    metrics.flush("3")
    r = metrics.snapshot("3")["runs"][0]["requests"][0]
    assert (r["tokens"], r["usage"]["prompt_tokens"]) == (3, 31)
    assert set(metrics._sessions) == {"2"}


@pytest.mark.parametrize("async_enabled", ["true", "false"])
def test_checkpoint_after_batch_skips_past_interval(tmp_path, monkeypatch, async_enabled):
    from runtime_v2 import SnapshotStore
    monkeypatch.setenv("RUNTIME_V2_ASYNC_SNAPSHOT_CHECKPOINTS", async_enabled)
    monkeypatch.setenv("RUNTIME_V2_SNAPSHOT_CHECKPOINT_EVENTS", "32")
    store = SnapshotStore(tmp_path)
    store.write("s", {"last_seq": 31})
    assert store.write_checkpointed("s", {"last_seq": 34})
    assert store.wait_for_checkpoint("s")
    assert json.loads(store.path("s").read_bytes())["last_seq"] == 34
    assert not store.write_checkpointed("s", {"last_seq": 35})
    assert store.write_checkpointed("s", {"last_seq": 99})
    assert store.wait_for_checkpoint("s")
    assert json.loads(store.path("s").read_bytes())["last_seq"] == 99

def test_queued_timer_cannot_unpin_newer_metrics_while_older_flush_is_writing(metrics, monkeypatch):
    write = metrics._write_now
    metrics.record_request("s", "r", 1, tokens=1)

    def concurrent_change(sid, snapshot):
        write(sid, snapshot)
        metrics.record_request("s", "r", 1, tokens=2)
        # A worker popped the new deadline and is waiting for the I/O lock.
        with metrics._lock:
            metrics._flush_deadlines.pop(sid, None)
            metrics._flush_failed_sessions.discard(sid)
            metrics._flush_active_sessions.add(sid)

    with monkeypatch.context() as patch:
        patch.setattr(metrics, "_write_now", concurrent_change)
        metrics.finish_run("s", "r", "done")
    metrics._flush_timer_fired("s")
    row = json.loads(metrics._path("s").read_bytes())["runs"][0]["requests"][0]
    assert row["tokens"] == 2


def test_dashboard_merges_concurrent_finish_after_scan(metrics, monkeypatch):
    metrics.record_request("s", "r", 1, tokens=1)

    def finish_after_scan(_root):
        metrics.finish_run("s", "r", "done")
        return {}

    monkeypatch.setattr(metrics, "_scan_persisted_metrics", finish_after_scan)
    assert metrics.list_sessions()["sessions"][0]["status"] == "done"
    assert not metrics._sessions


@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="APFS clone")
def test_metrics_block_updates_preserve_legacy_format_and_older_inode(metrics, monkeypatch):
    monkeypatch.setenv("SUGARAGENT_METRICS_CLONE", "1")
    raw = {"session_id": "s", "version": 1, "runs": [
        {"run_id": str(i), "requests": [{"tokens": "中文" * 2000}]} for i in range(100)
    ]}
    metrics._write_now("s", raw)
    path = metrics._path("s")
    before = path.read_bytes()
    with path.open("rb") as old:
        raw["runs"][-1]["requests"][0]["tokens"] = "updated"
        changed = metrics._write_now("s", raw)
        assert 0 < changed < 65536
        assert old.read() == before
    assert json.loads(path.read_bytes()) == raw
    assert path.stat().st_mode & 0o777 == 0o600
    raw["runs"][0]["requests"][0]["tokens"] += " early"
    raw["runs"][90]["requests"][0]["tokens"] = "different"
    metrics._write_now("s", raw)
    assert json.loads(path.read_bytes()) == raw
    monkeypatch.setenv("SUGARAGENT_METRICS_CLONE", "0")
    raw["runs"] = raw["runs"][:1]
    metrics._write_now("s", raw)
    assert json.loads(path.read_bytes()) == raw
    assert not list(path.parent.glob("*.tmp"))
