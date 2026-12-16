import json
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_valid_metadata_does_not_probe_every_possible_history_file(monkeypatch, tmp_path):
    from agent_harness import SessionManager

    def unexpected_probe(*_args):
        pytest.fail('normal indexed metadata must not scan history files to rule out an empty deletion remnant')

    manager = SessionManager.__new__(SessionManager)
    with monkeypatch.context() as scoped:
        scoped.setattr(manager, '_has_session_payload_files', unexpected_probe)
        assert manager._is_metadata_only_delete_remnant(tmp_path, {'name': 'valid'}) is False
        assert manager._is_metadata_only_delete_remnant(tmp_path, {'created_at': '2026-10-22'}) is False
    assert manager._is_metadata_only_delete_remnant(tmp_path, {}) is True
    (tmp_path/'events.jsonl').write_text('', encoding='utf8')
    assert manager._is_metadata_only_delete_remnant(tmp_path, {}) is False


def test_repair_reuses_unchanged_activity_scan_and_invalidates_on_log_changes(monkeypatch, tmp_path):
    import agent_harness
    monkeypatch.setattr(agent_harness.SessionManager, '_runtime_v2_primary', lambda _: True)
    sid = str(uuid.uuid4())
    directory = tmp_path/'sessions'/sid
    directory.mkdir(parents=True)
    (directory/'metadata.json').write_text(json.dumps({'name': 'valid', 'created_at': '2025-01-01T00:00:00Z'}), encoding='utf8')
    log = directory/'events.jsonl'
    log.write_text(json.dumps({'seq': 1, 'type': 'message_user', 'timestamp': '2026-01-01T00:00:00Z'})+'\n', encoding='utf8')
    manager = agent_harness.SessionManager(directory.parent, tmp_path/'sessions.json')
    original = agent_harness._session_log_activity_timestamp
    scans = []

    def scan(*args):
        scans.append(True)
        return original(*args)

    monkeypatch.setattr(agent_harness, '_session_log_activity_timestamp', scan)
    manager.refresh_sessions_index_from_disk()
    assert scans == [], 'an unchanged event log must not be decoded again on every refresh'
    log.write_text(json.dumps({'seq': 2, 'type': 'message_user', 'timestamp': '2027-01-01T00:00:00Z'})+'\n', encoding='utf8')
    manager.refresh_sessions_index_from_disk()
    assert scans == [True]
    assert manager.index[0]['updated_at'].startswith('2027-01-01')


def test_activity_scan_read_failure_is_not_cached(monkeypatch, tmp_path):
    import agent_harness
    monkeypatch.setattr(agent_harness.SessionManager, '_runtime_v2_primary', lambda _: True)
    directory = tmp_path/'sessions'/str(uuid.uuid4())
    directory.mkdir(parents=True)
    (directory/'metadata.json').write_text(json.dumps({'name': 'valid', 'created_at': '2025-01-01T00:00:00Z'}), encoding='utf8')
    (directory/'events.jsonl').write_text('{}\n', encoding='utf8')
    scans = []

    def failed_scan(_path, fallback):
        scans.append(True)
        return fallback

    monkeypatch.setattr(agent_harness, '_session_log_activity_timestamp', failed_scan)
    manager = agent_harness.SessionManager(directory.parent, tmp_path/'sessions.json')
    manager.refresh_sessions_index_from_disk()
    assert len(scans) == 2, 'a transient read failure must be rechecked on the next refresh'
    assert manager._index_activity_cache == {}


def test_control_append_behind_oversized_line_keeps_stored_activity(monkeypatch, tmp_path):
    """尾部追加控制事件时，不能因为超长快照行读不完就退回 mtime。"""
    import agent_harness
    monkeypatch.setattr(agent_harness.SessionManager, '_runtime_v2_primary', lambda _: True)
    sid = str(uuid.uuid4())
    directory = tmp_path/'sessions'/sid
    directory.mkdir(parents=True)
    (directory/'metadata.json').write_text(json.dumps({'name': 'valid', 'created_at': '2025-01-01T00:00:00Z'}), encoding='utf8')
    log = directory/'events.jsonl'
    # 1) 真实的对话活动：2025-06-01
    head = json.dumps({'seq': 1, 'type': 'message_user', 'timestamp': '2025-06-01T00:00:00Z'})
    # 2) Runtime V2 的整份快照压成单行，体积超过 4MB 回溯预算
    giant = json.dumps({'seq': 2, 'type': 'runtime_snapshot_compacted',
                        'timestamp': '2025-06-02T00:00:00Z', 'payload': {'blob': 'x' * (5 * 1024 * 1024)}})
    # 3) 之后只有控制类事件（执行面板同步），不应算作对话活动
    control = '\n'.join(json.dumps({'seq': 3 + i, 'type': 'extension_state_changed',
                                    'timestamp': '2026-09-09T00:00:00Z'}) for i in range(3))
    log.write_text(f'{head}\n{giant}\n{control}\n', encoding='utf8')

    fallback = datetime.now().timestamp()
    value, cacheable = agent_harness._session_log_activity_timestamp(log, fallback)
    assert value is None, '预算在超长行内耗尽时必须报告“未知”，不能把 mtime 当活动'
    assert cacheable is True

    manager = agent_harness.SessionManager(directory.parent, tmp_path/'sessions.json')
    manager.refresh_sessions_index_from_disk()
    assert manager.index[0]['updated_at'].startswith('2025-01-01'), '没有真实对话活动时应保留已存时间'
    assert manager._index_activity_cache[sid][1] is None, '“未知”结果按签名缓存，避免每次刷新重扫 4MB'


def test_activity_cache_discards_mtime_fallback_conclusions(tmp_path):
    """旧缓存里“活动时间 == 文件 mtime”的条目必须丢弃并重算。"""
    import agent_harness
    sessions = tmp_path/'sessions'
    sessions.mkdir()
    manager = agent_harness.SessionManager(sessions, tmp_path/'sessions.json')
    kept = str(uuid.uuid4())
    dropped = str(uuid.uuid4())
    kept_sig = [1, 2, 3, 1_700_000_000_000_000_000, 4]
    dropped_sig = [1, 2, 3, 1_800_000_000_123_456_789, 4]
    (tmp_path/'sessions_activity_cache.json').write_text(json.dumps({
        'version': 1,
        'sessions': {
            kept: [*kept_sig, 1_600_000_000.0],
            dropped: [*dropped_sig, dropped_sig[3] / 1e9],
        },
    }), encoding='utf8')

    rows = manager._load_activity_cache()
    assert kept in rows, '与 mtime 不同的结论是真实扫描结果，必须保留'
    assert dropped not in rows, 'mtime 兜底结论必须失效，否则修正后的口径永远不生效'


def test_refresh_button_waits_for_index_rebuild():
    result = subprocess.run(
        ["node", "--test", str(ROOT / "tests/js/session_refresh_runtime.cjs")],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("index_state", ["stale", "missing", "corrupt"])
def test_refresh_repairs_index_file_and_invalidates_warm_sidebar_cache(monkeypatch, tmp_path, index_state):
    import agent_harness
    import webui
    from starlette.testclient import TestClient

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    index_file = tmp_path / "sessions.json"
    manager = agent_harness.SessionManager(sessions_dir, index_file)
    ghost_id, disk_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()
    manager.index = [{"id": ghost_id, "name": "stale entry", "created_at": now, "updated_at": now}]
    manager._save_index()
    monkeypatch.setattr(webui, "session_manager", manager)
    monkeypatch.setattr(webui, "_is_configured", lambda: True)
    client = TestClient(webui.fastapi_app)
    webui._invalidate_sessions_state_cache()
    before = client.get("/sessions/state").json()
    assert [row["id"] for row in before["sessions"]] == [ghost_id]
    # A directory copied after startup is absent from both the index and cache.
    session = sessions_dir / disk_id
    session.mkdir()
    metadata = json.dumps({"name": "copied session", "created_at": now, "updated_at": now})
    (session / "metadata.json").write_text(metadata, encoding="utf-8")
    (session / "events.jsonl").write_text("", encoding="utf-8")
    if index_state == "missing":
        index_file.unlink()
    elif index_state == "corrupt":
        index_file.write_text("{broken", encoding="utf-8")

    response = client.post("/sessions/index/repair")
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] is True
    assert result["session_count"] == 1
    assert result["state_revision"] > before["state_revision"]
    assert [row["id"] for row in manager.index] == [disk_id]
    persisted = json.loads(index_file.read_text(encoding="utf-8"))
    assert [row["id"] for row in persisted["sessions"]] == [disk_id]
    after = client.get("/sessions/state").json()
    assert [row["id"] for row in after["sessions"]] == [disk_id]
    assert after["state_revision"] >= result["state_revision"]
    assert (session / "metadata.json").read_text(encoding="utf-8") == metadata
    assert (session / "events.jsonl").read_bytes() == b""


def test_index_repair_error_is_reported_as_json(monkeypatch):
    import webui
    from starlette.testclient import TestClient

    def fail():
        raise PermissionError("Index is read-only")

    monkeypatch.setattr(webui.session_manager, "refresh_sessions_index_from_disk", fail)
    monkeypatch.setattr(webui, "_is_configured", lambda: True)
    response = TestClient(webui.fastapi_app).post("/sessions/index/repair")
    assert response.status_code == 500
    assert response.json()["ok"] is False
    assert "重建会话索引失败" in response.json()["error"]


def test_cold_start_activity_cache_hit_skips_redundant_disk_write(monkeypatch, tmp_path):
    """A cold SessionManager whose disk activity cache is already up to date must not rewrite it."""
    import agent_harness

    monkeypatch.setattr(agent_harness.SessionManager, "_runtime_v2_primary", lambda _: True)
    sid = str(uuid.uuid4())
    directory = tmp_path / "sessions" / sid
    directory.mkdir(parents=True)
    (directory / "metadata.json").write_text(
        json.dumps({"name": "valid", "created_at": "2025-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    (directory / "events.jsonl").write_text(
        json.dumps({"seq": 1, "type": "message_user", "timestamp": "2026-01-01T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    index_file = tmp_path / "sessions.json"
    # First manager builds and persists the cache.
    agent_harness.SessionManager(directory.parent, index_file)
    cache_file = tmp_path / "sessions_activity_cache.json"
    assert cache_file.is_file()

    # Second (cold) manager should hit the disk cache and avoid writing it again.
    writes = []
    real_save = agent_harness.SessionManager._save_activity_cache_unlocked

    def spy_save(self, cache):
        writes.append(True)
        return real_save(self, cache)

    monkeypatch.setattr(agent_harness.SessionManager, "_save_activity_cache_unlocked", spy_save)
    agent_harness.SessionManager(directory.parent, index_file)
    assert writes == [], "cold start with 100% cache hit must not rewrite sessions_activity_cache.json"


def test_activity_cache_rejects_bool_and_non_finite_values(tmp_path):
    import agent_harness

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    manager = agent_harness.SessionManager(sessions, tmp_path / "sessions.json")
    valid_id = str(uuid.uuid4())
    bool_sig_id = str(uuid.uuid4())
    bool_val_id = str(uuid.uuid4())
    nan_val_id = str(uuid.uuid4())
    (tmp_path / "sessions_activity_cache.json").write_text(
        '{"version":1,"sessions":{'
        f'"{valid_id}":[1,2,3,1700000000000000000,4,1600000000.0],'
        f'"{bool_sig_id}":[true,2,3,1700000000000000000,4,1600000000.0],'
        f'"{bool_val_id}":[1,2,3,1700000000000000000,4,false],'
        f'"{nan_val_id}":[1,2,3,1700000000000000000,4,NaN]'
        "}}",
        encoding="utf-8",
    )
    rows = manager._load_activity_cache()
    assert list(rows.keys()) == [valid_id]


def test_concurrent_refresh_leaves_no_tmp_files(monkeypatch, tmp_path):
    import concurrent.futures
    import agent_harness

    monkeypatch.setattr(agent_harness.SessionManager, "_runtime_v2_primary", lambda _: True)
    sid = str(uuid.uuid4())
    directory = tmp_path / "sessions" / sid
    directory.mkdir(parents=True)
    (directory / "metadata.json").write_text(
        json.dumps({"name": "concurrent", "created_at": "2025-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    (directory / "events.jsonl").write_text(
        json.dumps({"seq": 1, "type": "message_user", "timestamp": "2026-02-01T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    manager = agent_harness.SessionManager(directory.parent, tmp_path / "sessions.json")

    def worker(idx: int) -> None:
        manager._save_activity_cache({sid: ((1, 2, 3, 4 + idx, 5), 1700000000.0 + idx)})

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(18)))

    assert list(tmp_path.glob("sessions_activity_cache.json.*.tmp")) == []
    assert (tmp_path / "sessions_activity_cache.json").is_file()


def test_run_startup_step_logs_slow_errors_and_accepts_custom_awaitables(caplog):
    import asyncio
    import logging
    import webui

    class _CustomAwaitable:
        def __await__(self):
            async def _inner():
                return "ok-awaitable"

            return _inner().__await__()

    test_logger = logging.getLogger("test.startup_step")
    with caplog.at_level(logging.INFO, logger="test.startup_step"):
        res = asyncio.run(
            webui.run_startup_step(
                "custom_ok", _CustomAwaitable(), step_logger=test_logger, threshold_ms=0.0
            )
        )
        assert res == "ok-awaitable"

        async def _boom():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(
                webui.run_startup_step(
                    "slow_fail", _boom, step_logger=test_logger, threshold_ms=0.0
                )
            )

    messages = [record.getMessage() for record in caplog.records]
    assert any(m.startswith("startup_step custom_ok ms=") for m in messages)
    assert any(m.startswith("startup_step slow_fail ms=") and "status=error" in m for m in messages)

