"""HTTP contracts used by runtime diagnostics, migration tools and metrics clients."""
from collections import deque
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient


@pytest.fixture
def client(monkeypatch, tmp_path):
    import local_access
    import webui

    rows = [{"id": "s", "name": "Chat"}, {"id": "old", "archived": True}]
    manager = SimpleNamespace(
        index=rows,
        list_sessions=lambda include_archived: rows if include_archived else rows[:1],
        repository=SimpleNamespace(sessions_dir=tmp_path),
        _resolve_session_path=lambda sid: tmp_path / sid,
    )
    monkeypatch.setattr(webui, "session_manager", manager)
    monkeypatch.setattr(webui, "_is_configured", lambda: True)
    monkeypatch.setattr(local_access, "_CACHE", {"token": "test-local"})
    # Avoid starting the application's background services.
    http = TestClient(webui.fastapi_app, client=("127.0.0.1", 50000),
                      headers={local_access.TOKEN_HEADER: "test-local"})
    yield http
    http.close()


def test_debug_state_and_runs_use_one_snapshot_per_session(client, monkeypatch):
    import webui

    reads = []

    def snapshot(sid):
        reads.append(sid)
        return {"last_seq": 8, "active_runs": [{"run_id": "r"}] if sid == "s" else []}

    monkeypatch.setattr(webui, "_runtime_v2_snapshot", snapshot)
    monkeypatch.setattr(webui, "_has_local_run_activity", lambda sid: True)
    state = client.get("/runtime-v2/state").json()
    assert reads == ["s", "old"]
    assert state["session_count"] == 2
    assert state["sessions"][0]["snapshot_seq"] == 8
    assert state["active_runs"] == [{"run_id": "r", "session_id": "s"}]
    reads.clear()
    runs = client.get("/runtime-v2/runs?include_archived=false").json()
    assert reads == ["s"]
    assert runs == {key: state[key] for key in ("runtime_version", "active_run_count", "active_runs")}


def test_runtime_event_pages_support_reconnect_and_backward_pagination(client, tmp_path):
    from runtime_v2.event_log import SessionEventLog

    log = SessionEventLog(tmp_path)
    log.append_batch("s", [{"type": "user_message", "payload": {"content": str(i)}} for i in range(5)])
    page = client.get("/runtime-v2/events?session_id=s&after_seq=1&limit=2").json()
    assert [event["seq"] for event in page["events"]] == [2, 3]
    assert page["latest_seq"] == 3 and page["count"] == 2
    older = client.get("/runtime-v2/sessions/s/events?before_seq=5&limit=2").json()
    assert [event["seq"] for event in older["events"]] == [3, 4]
    assert older["before_seq"] == 5 and older["limit"] == 2
    assert client.get("/runtime-v2/events?session_id=s&after_seq=5").json()["latest_seq"] == 0
    assert client.get("/runtime-v2/events?session_id=bad..id").status_code == 400
    assert client.get("/runtime-v2/sessions/s/events?limit=1001").status_code == 422


def test_sync_queue_deduplicates_and_cancel_preserves_running_jobs(client, monkeypatch):
    import webui

    monkeypatch.setattr(webui, "_RUNTIME_SYNC_QUEUE", deque())
    monkeypatch.setattr(webui, "_RUNTIME_SYNC_STATUS", {"busy": {"state": "running"}})
    monkeypatch.setattr(webui, "_ensure_runtime_sync_worker_locked", lambda **kwargs: None)
    assert client.post("/sessions/s/runtime/sync/enqueue").json()["queued"]
    batch = client.post("/sessions/runtime/sync-all/enqueue?check_needed=false").json()
    assert batch["session_count"] == 2 and batch["results"][0]["deduped"]
    assert client.get("/sessions/runtime/sync/status").json()["queue"] == ["s", "old"]
    assert client.post("/sessions/runtime/sync/cancel").json() == {"ok": True, "cleared": 2}
    status = client.get("/sessions/runtime/sync/status").json()
    assert status["queue_length"] == 0
    assert status["statuses"]["old"]["state"] == "cancelled"
    assert status["statuses"]["busy"]["state"] == "running"


def test_metrics_index_is_lightweight_and_cached_separately(client, monkeypatch):
    import webui

    calls = []

    def list_sessions(names):
        calls.append(names)
        return {"sessions": [{"session_id": "s", "session_name": names["s"]}]}

    monkeypatch.setattr(webui.execution_metrics, "list_sessions", list_sessions)
    monkeypatch.setattr(webui, "_execution_metrics_sessions_cache", b"")
    monkeypatch.setattr(webui, "_execution_metrics_sessions_cached_at", 0.0)
    monkeypatch.setattr(webui, "_EXECUTION_METRICS_PAYLOAD_TTL_SEC", 60)
    for _ in range(2):
        response = client.get("/api/execution-metrics/sessions")
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"ok": True, "data": {"sessions": [{"session_id": "s", "session_name": "Chat"}]}}
    assert len(calls) == 1


def test_dynamic_session_responses_bypass_http_cache(client, monkeypatch):
    import webui

    async def state(include_archived):
        return {"archived": include_archived}

    monkeypatch.setattr(webui, "_sessions_state_payload_async", state)
    response = client.get("/sessions/state?ui_request_id=timing", headers={"X-Request-ID": "timing"})
    assert response.status_code == 200 and response.json() == {"archived": False}
    assert response.headers["x-request-id"] == "timing"
    assert "no-store" in response.headers["cache-control"]
    for path in ("/sessions/state?include_archived=invalid", "/sessions/s/missing-route",
                 "/runtime-v2/sessions/s/events?limit=-1"):
        error = client.get(path)
        assert error.status_code in (404, 422)
        assert "no-store" in error.headers["cache-control"]
    assert {"no-transform", "no-store"} <= set(webui._SSE_HEADERS["Cache-Control"].split(", "))
    assert webui._SSE_HEADERS["X-Accel-Buffering"] == "no"
