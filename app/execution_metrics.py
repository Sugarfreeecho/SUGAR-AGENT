from __future__ import annotations

import atexit
import copy
import json
import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional


_lock = threading.RLock()
_root: Optional[Path] = None
_path_resolver: Optional[Callable[[str], str | Path]] = None
_sessions: Dict[str, dict] = {}
_dashboard_readers = 0
_deferred_release: set[str] = set()
# Scheduling (including the worker consuming a deadline) must never clear dirtiness.
_dirty_sessions: set[str] = set()
_last_started_order_ns = 0
_MAX_RUNS = max(1, int(os.getenv("EXECUTION_DASHBOARD_MAX_RUNS", "100")))
_heartbeat_controls: set[tuple[str, str]] = set()
_heartbeat_thread: Optional[threading.Thread] = None
_heartbeat_wakeup = threading.Event()
_flush_deadlines: Dict[str, float] = {}
_flush_active_sessions: set[str] = set()
_flush_worker: Optional[threading.Thread] = None
_flush_wakeup = threading.Event()
_flush_io_locks: Dict[str, threading.Lock] = {}
_flush_failed_sessions: set[str] = set()
_FLUSH_DELAY_SEC = max(
    0.05,
    min(1.0, float(os.getenv("EXECUTION_METRICS_FLUSH_DELAY_MS", "200")) / 1000.0),
)
_SLOW_OPERATION_MS = 100
_timing_logger = logging.getLogger("agent_harness")
_HEARTBEAT_INTERVAL_SEC = max(
    2.0,
    float(os.getenv("AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS", "15")),
)


class _RequestMetrics(dict):
    """Owned request data; published roots are copied before the next mutation."""

    __slots__ = ("_published",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._published = False


def _capture_snapshot(data: dict) -> dict:
    """Freeze request roots under _lock without copying completed histories.

    Writers must obtain request data through _request, which detaches a
    published root before changing any nested value. Snapshot lists and run
    headers are private; readers may serialize these roots outside _lock.
    There is no persistent second copy or cache of completed requests.
    """
    captured = {key: copy.deepcopy(value) for key, value in data.items() if key != "runs"}
    runs = captured["runs"] = []
    for run in data.get("runs", []):
        frozen_run = {key: copy.deepcopy(value) for key, value in run.items() if key != "requests"}
        requests = frozen_run["requests"] = []
        live_requests = run.get("requests", [])
        for index, request in enumerate(live_requests):
            if not isinstance(request, _RequestMetrics):
                request = live_requests[index] = _RequestMetrics(request)
            request._published = True
            requests.append(request)
        runs.append(frozen_run)
    return captured


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _next_started_order_ns() -> int:
    """Return a wall-clock-based, process-monotonic run ordering key."""
    global _last_started_order_ns
    value = time.time_ns()
    _last_started_order_ns = max(value, _last_started_order_ns + 1)
    return _last_started_order_ns


def _run_sort_key(run: dict) -> tuple[str, int]:
    try:
        order = int(run.get("started_order_ns") or 0)
    except (TypeError, ValueError):
        order = 0
    return str(run.get("started_at") or ""), order


def configure(
    root: Path,
    *,
    path_resolver: Optional[Callable[[str], str | Path]] = None,
) -> None:
    global _root, _path_resolver
    _root = Path(root)
    _path_resolver = path_resolver
    with _lock:
        _heartbeat_controls.clear()
        _heartbeat_wakeup.set()
    _ensure_flush_worker()
    try:
        import runtime_observability

        runtime_observability.configure(_root, path_resolver=path_resolver)
    except Exception:
        pass


def _path(session_id: str) -> Optional[Path]:
    if _path_resolver is not None and session_id:
        try:
            return Path(_path_resolver(session_id)) / "execution_metrics.json"
        except Exception:
            pass
    return (_root / session_id / "execution_metrics.json") if _root is not None and session_id else None


def _load(session_id: str, *, cache: bool = True) -> dict:
    cached = _sessions.get(session_id)
    if cached is not None:
        return cached
    data = {"version": 1, "session_id": session_id, "runs": []}
    path = _path(session_id)
    if path and path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("runs"), list):
                data = loaded
        except Exception:
            pass
    if cache:
        _sessions[session_id] = data
    return data


def _iter_object_with_chunked_array(value: Any, field: str, encode_item):
    """Keep C encoding bounded to one request instead of a whole long session."""
    def encode(item):
        return json.dumps(item, ensure_ascii=False, separators=(",", ":"))

    if not isinstance(value, dict) or not isinstance(value.get(field), list):
        yield encode(value)
        return
    header = {key: item for key, item in value.items() if key != field}
    yield encode(header)[:-1]
    yield ("," if header else "") + encode(field) + ":["
    for index, item in enumerate(value[field]):
        if index:
            yield ","
        yield from encode_item(item)
    yield "]}"


def _iter_request_json(value: Any):
    yield json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _iter_run_json(value: Any):
    yield from _iter_object_with_chunked_array(value, "requests", _iter_request_json)


def _replace_changed_blocks(fh, chunks) -> int:
    """Keep the original JSON bytes and write only changed clone ranges."""
    block_size = 64 * 1024
    pending = bytearray()
    offset = written = 0

    def publish(block):
        nonlocal offset, written
        if fh.read(len(block)) != block:
            fh.seek(offset)
            written += fh.write(block)
        offset += len(block)

    for chunk in chunks:
        pending.extend(chunk.encode("utf-8"))
        end = len(pending) // block_size * block_size
        if end:
            for pos in range(0, end, block_size):
                publish(pending[pos:pos + block_size])
            del pending[:end]
    if pending:
        publish(pending)
    fh.truncate(offset)
    return written


def _write_now(session_id: str, data: dict) -> int:
    path = _path(session_id)
    if path is None:
        raise OSError("metrics path unavailable")
    path.parent.mkdir(parents=True, exist_ok=True)
    # A writer owns only its private temporary file, even across processes.
    if os.getenv("SUGARAGENT_METRICS_CLONE") == "1" and os.sys.platform == "darwin":
        from clone_file import clone_file
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info and info.st_size >= 256 * 1024 and info.st_mode & 0o777 == 0o600:
            # No format/reader change. Compare the complete serialized stream:
            # late updates can also change any earlier run.
            with tempfile.TemporaryDirectory(dir=path.parent, prefix=".metrics-") as staging:
                clone = Path(staging) / "private.tmp"
                if clone_file(path, clone):
                    with clone.open("r+b") as fh:
                        written = _replace_changed_blocks(
                            fh, _iter_object_with_chunked_array(data, "runs", _iter_run_json))
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(clone, path)
                    return written
    fh = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".metrics-", suffix=".tmp", delete=False)
    tmp = Path(fh.name)
    try:
        with fh:
            # Keep C encoding bounded to one request on the background thread.
            fh.writelines(_iter_object_with_chunked_array(data, "runs", _iter_run_json))
            fh.flush()
            os.fsync(fh.fileno())
            written = fh.tell()
        os.replace(tmp, path)
        return written
    finally:
        tmp.unlink(missing_ok=True)


def _release_finished_locked(sid: str) -> None:
    """Only called after publishing. Never evict active or newly dirty data."""
    data = _sessions.get(sid)
    if (not data or not data.get("runs") or sid in _dirty_sessions or sid in _flush_deadlines
            or sid in _flush_failed_sessions or any(key[0] == sid for key in _heartbeat_controls)
            or not all(run.get("finished_at") for run in data["runs"])):
        return
    if _dashboard_readers:
        _deferred_release.add(sid)
    else:
        _sessions.pop(sid, None)


@contextmanager
def _pin_dashboard():
    # A concurrent finish can publish after rglob visited the session. Pin the
    # in-memory overlay until the scan and capture are both complete.
    global _dashboard_readers
    with _lock:
        _dashboard_readers += 1
    try:
        yield
    finally:
        with _lock:
            _dashboard_readers -= 1
            if not _dashboard_readers:
                while _deferred_release:
                    _release_finished_locked(_deferred_release.pop())


def _flush_io_lock(session_id: str) -> threading.Lock:
    with _lock:
        return _flush_io_locks.setdefault(session_id, threading.Lock())


def _flush_session(session_id: str, *, fired_timer: bool = False) -> None:
    """Freeze roots under the metrics lock; serialize and write outside it.

    The per-session I/O lock keeps a slow older flush from overwriting a newer
    snapshot. A mutation made during the write schedules the following flush.
    """
    started = time.perf_counter()
    io_lock = _flush_io_lock(session_id)
    with io_lock:
        io_acquired = time.perf_counter()
        with _lock:
            acquired = time.perf_counter()
            if session_id not in _dirty_sessions and session_id not in _flush_failed_sessions:
                return
            data = _sessions.get(session_id)
            snapshot_data = _capture_snapshot(data) if data is not None else None
            _flush_deadlines.pop(session_id, None)
            retry = session_id in _flush_failed_sessions
            _flush_failed_sessions.discard(session_id)
            _dirty_sessions.discard(session_id)
        copied = time.perf_counter()
        if snapshot_data is not None:
            try:
                _write_now(session_id, snapshot_data)
            except Exception as error:
                with _lock:
                    _dirty_sessions.add(session_id)
                    _flush_failed_sessions.add(session_id)
                if not retry:
                    _timing_logger.warning("execution_metrics_write_failed error=%s", type(error).__name__)
                return
            with _lock:
                if data is _sessions.get(session_id):
                    _release_finished_locked(session_id)
        finished = time.perf_counter()
    io_wait_ms = int((io_acquired - started) * 1000)
    lock_wait_ms = int((acquired - io_acquired) * 1000)
    lock_held_ms = int((copied - acquired) * 1000)
    io_write_ms = int((finished - copied) * 1000)
    if max(io_wait_ms, lock_wait_ms, lock_held_ms, io_write_ms) >= _SLOW_OPERATION_MS:
        _timing_logger.info(
            "execution_metrics_timing op=%s session=%s io_wait_ms=%d lock_wait_ms=%d lock_held_ms=%d io_write_ms=%d",
            "timer_flush" if fired_timer else "sync_flush",
            session_id, io_wait_ms, lock_wait_ms, lock_held_ms, io_write_ms,
        )


def _flush_timer_fired(session_id: str) -> None:
    _flush_session(session_id, fired_timer=True)


def _flush_pump() -> None:
    """Coalesce diagnostics with one process worker, never a new thread per update."""
    while True:
        with _lock:
            now = time.monotonic()
            due = [sid for sid, deadline in _flush_deadlines.items() if deadline <= now]
            for sid in due:
                _flush_deadlines.pop(sid, None)
                _flush_active_sessions.add(sid)
            delay = max(0.0, min(_flush_deadlines.values()) - now) if _flush_deadlines else None
        if due:
            for sid in due:
                try:
                    _flush_session(sid, fired_timer=True)
                except Exception:
                    with _lock:
                        _flush_failed_sessions.add(sid)
                finally:
                    with _lock:
                        _flush_active_sessions.discard(sid)
            continue
        _flush_wakeup.wait(delay)
        _flush_wakeup.clear()


def _ensure_flush_worker() -> bool:
    global _flush_worker
    with _lock:
        if _flush_worker is not None and _flush_worker.is_alive():
            return True
        thread = threading.Thread(target=_flush_pump, name="execution-metrics-flush", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            return False
        _flush_worker = thread
        return True


def _save(session_id: str, data: dict, *, force: bool = False) -> None:
    """Mark metrics dirty and coalesce whole-file rewrites."""
    _sessions[session_id] = data
    _deferred_release.discard(session_id)
    _dirty_sessions.add(session_id)
    if force:
        return
    if session_id in _flush_deadlines:
        return
    if _flush_worker is None or not _flush_worker.is_alive():
        return
    _flush_deadlines[session_id] = time.monotonic() + _FLUSH_DELAY_SEC
    _flush_wakeup.set()


def flush(session_id: Optional[str] = None) -> None:
    """Durably flush pending metrics, normally used at terminal boundaries."""
    if session_id is not None:
        _flush_session(str(session_id))
        return
    with _lock:
        pending = set(_dirty_sessions) | set(_flush_deadlines) | set(_flush_failed_sessions) | set(_flush_active_sessions)
    for sid in pending:
        _flush_session(sid)


atexit.register(flush)


def _run(data: dict, run_id: str, create: bool = True) -> Optional[dict]:
    for row in reversed(data.get("runs", [])):
        if str(row.get("run_id") or "") == run_id:
            return row
    if not create:
        return None
    row = {
        "run_id": run_id,
        "status": "running",
        "started_at": _now(),
        "started_order_ns": _next_started_order_ns(),
        "requests": [],
    }
    data.setdefault("runs", []).append(row)
    data["runs"] = data["runs"][-_MAX_RUNS:]
    return row


def _request(run: dict, react_iter: int, create: bool = True) -> Optional[dict]:
    requests = run.get("requests", [])
    for index, row in enumerate(requests):
        if int(row.get("react_iter") or 0) == int(react_iter):
            if isinstance(row, _RequestMetrics) and row._published:
                row = copy.deepcopy(row)
                row._published = False
                requests[index] = row
            return row
    if not create:
        return None
    row = _RequestMetrics({
        "react_iter": int(react_iter),
        "status": "preparing",
        "started_at": _now(),
        "context": {},
        "usage": {},
        "phases": {},
        "tools": [],
    })
    run.setdefault("requests", []).append(row)
    return row


def start_run(
    session_id: str,
    run_id: str,
    mode: str = "chat",
    user_preview: str = "",
) -> None:
    with _lock:
        data = _load(session_id)
        run = _run(data, run_id)
        if not run.get("started_order_ns"):
            run["started_order_ns"] = _next_started_order_ns()
        run.update({
            "status": "running",
            "mode": mode,
            "started_at": run.get("started_at") or _now(),
            "user_preview": str(user_preview or run.get("user_preview") or "").strip(),
        })
        _save(session_id, data)
    try:
        import runtime_observability

        runtime_observability.start_run(
            session_id,
            run_id,
            kind=mode,
        )
    except Exception:
        pass
    key = (str(session_id), str(run_id))
    with _lock:
        _heartbeat_controls.add(key)
    _ensure_heartbeat_thread()


def _heartbeat_pump() -> None:
    """Pulse every active run from one process-level native thread."""

    while True:
        _heartbeat_wakeup.wait(_HEARTBEAT_INTERVAL_SEC)
        _heartbeat_wakeup.clear()
        with _lock:
            active = list(_heartbeat_controls)
        for session_id, run_id in active:
            heartbeat_run(session_id, run_id, "running")


def _ensure_heartbeat_thread() -> bool:
    global _heartbeat_thread
    with _lock:
        if _heartbeat_thread is not None and _heartbeat_thread.is_alive():
            return True
        thread = threading.Thread(
            target=_heartbeat_pump,
            name="run-heartbeat-shared",
            daemon=True,
        )
        try:
            thread.start()
        except RuntimeError:
            # The watchdog also consults the precise asyncio task registry, so
            # loss of this diagnostic heartbeat must degrade gracefully.
            _heartbeat_thread = None
            return False
        _heartbeat_thread = thread
        return True


def finish_run(session_id: str, run_id: str, status: str, *, reason: str = "") -> None:
    with _lock:
        _heartbeat_controls.discard((str(session_id), str(run_id)))
        _heartbeat_wakeup.set()
    with _lock:
        data = _load(session_id)
        run = _run(data, run_id, create=False)
        if run is not None:
            run["status"] = status
            run["finished_at"] = _now()
            try:
                _started = datetime.fromisoformat(
                    str(run.get("started_at") or "").replace("Z", "+00:00")
                )
                _finished = datetime.fromisoformat(
                    str(run.get("finished_at") or "").replace("Z", "+00:00")
                )
                run["wall_ms"] = max(0, int(round((_finished - _started).total_seconds() * 1000)))
            except Exception:
                pass
            _save(session_id, data, force=True)
    flush(session_id)
    try:
        import runtime_observability

        runtime_observability.finish_run(session_id, run_id, status, reason=reason)
    except Exception:
        pass


def heartbeat_run(session_id: str, run_id: str, stage: str = "") -> None:
    try:
        import runtime_observability

        runtime_observability.heartbeat_run(session_id, run_id, stage=stage)
    except Exception:
        pass


def record_request(session_id: str, run_id: str, react_iter: int, **fields: Any) -> None:
    fields = copy.deepcopy(fields)
    started = time.perf_counter()
    with _lock:
        acquired = time.perf_counter()
        data = _load(session_id)
        req = _request(_run(data, run_id), react_iter)
        for key, value in fields.items():
            if value is not None:
                req[key] = value
        _save(session_id, data)
    finished = time.perf_counter()
    wait_ms = int((acquired - started) * 1000)
    held_ms = int((finished - acquired) * 1000)
    if max(wait_ms, held_ms) >= _SLOW_OPERATION_MS:
        _timing_logger.info(
            "execution_metrics_timing op=record_request session=%s react_iter=%d lock_wait_ms=%d lock_held_ms=%d",
            session_id, react_iter, wait_ms, held_ms,
        )


def record_run_fields(session_id: str, run_id: str, **fields: Any) -> None:
    """Attach run-level timing/accounting fields (startup, round gaps, etc.)."""
    fields = copy.deepcopy(fields)
    with _lock:
        data = _load(session_id)
        run = _run(data, run_id, create=False)
        if run is None:
            return
        for key, value in fields.items():
            if value is not None:
                run[key] = value
        _save(session_id, data)


def record_phase(session_id: str, run_id: str, react_iter: int, phase: str, values: Dict[str, Any], **meta: Any) -> None:
    values = copy.deepcopy(values)
    meta = copy.deepcopy(meta)
    started = time.perf_counter()
    with _lock:
        acquired = time.perf_counter()
        data = _load(session_id)
        req = _request(_run(data, run_id), react_iter)
        row = dict(req.setdefault("phases", {}).get(phase) or {})
        row.update({k: v for k, v in meta.items() if v is not None})
        merged_events = dict(row.get("events") or {}) if isinstance(row.get("events"), dict) else {}
        merged_events.update(dict(values or {}))
        row["events"] = merged_events
        if "total_ms" not in row:
            row["total_ms"] = sum(int(v or 0) for v in values.values() if isinstance(v, (int, float)))
        explicit_total = meta.get("total_ms")
        if explicit_total is not None:
            row["total_ms"] = int(explicit_total)
        req["phases"][phase] = row
        _save(session_id, data)
    finished = time.perf_counter()
    wait_ms = int((acquired - started) * 1000)
    held_ms = int((finished - acquired) * 1000)
    if max(wait_ms, held_ms) >= _SLOW_OPERATION_MS:
        _timing_logger.info(
            "execution_metrics_timing op=record_phase session=%s react_iter=%d phase=%s lock_wait_ms=%d lock_held_ms=%d",
            session_id, react_iter, phase, wait_ms, held_ms,
        )


def record_stream_event(session_id: str, run_id: str, react_iter: int, event: Dict[str, Any]) -> None:
    with _lock:
        data = _load(session_id)
        req = _request(_run(data, run_id), react_iter)
        phase = req.setdefault("phases", {}).setdefault("llm_stream", {"events": []})
        events = phase.setdefault("events", [])
        step = str(event.get("step") or "")
        existing = next((x for x in events if str(x.get("step") or "") == step), None)
        clean = {str(k): v for k, v in event.items() if isinstance(v, (str, int, float, bool)) or v is None}
        if existing is None:
            events.append(clean)
        else:
            existing.update(clean)
        at_ms = int(event.get("ms_since_api_start") or 0)
        phase["total_ms"] = max(int(phase.get("total_ms") or 0), at_ms)
        if step == "first_delta":
            req["status"] = "streaming"
            req["first_token_ms"] = at_ms
        elif step in {"stream_exhausted", "turn_ready"}:
            req["status"] = "completed"
            req["duration_ms"] = at_ms
        _save(session_id, data)


def record_usage(
    session_id: str,
    run_id: str,
    react_iter: int,
    usage: Dict[str, Any],
) -> Optional[dict]:
    with _lock:
        data = _load(session_id)
        req = _request(_run(data, run_id), react_iter)
        clean = {str(k): v for k, v in (usage or {}).items() if isinstance(v, (str, int, float, bool)) or v is None}
        # 同一轮里可能发不止一次请求（截断续写、失败重试、换模型重试）；
        # 直接覆盖会只剩最后一次，token 就算少了。数值累加，非数值取最新。
        previous = req.get("usage") if isinstance(req.get("usage"), dict) else {}
        merged = dict(previous)
        for key, value in clean.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                merged[key] = int(merged.get(key) or 0) + int(value)
            else:
                merged[key] = value
        req["usage"] = merged
        _save(session_id, data)
    try:
        import runtime_observability

        return runtime_observability.record_usage(
            session_id,
            run_id,
            usage,
        )
    except Exception:
        return None


def record_tool(
    session_id: str,
    run_id: str,
    react_iter: int,
    tool: str,
    duration_ms: int,
    failed: bool,
    *,
    file_changes: Optional[list[dict]] = None,
) -> None:
    started = time.perf_counter()
    with _lock:
        data = _load(session_id)
        req = _request(_run(data, run_id), react_iter)
        req.setdefault("tools", []).append({
            "tool": str(tool or "tool"),
            "duration_ms": max(0, int(duration_ms)),
            "failed": bool(failed),
        })
        _save(session_id, data)
    metrics_finished = time.perf_counter()
    try:
        import runtime_observability

        runtime_observability.heartbeat_run(session_id, run_id, stage=f"tool:{tool}")
        if file_changes:
            runtime_observability.record_file_changes(
                session_id,
                run_id,
                file_changes,
                tool=tool,
            )
    except Exception:
        pass
    elapsed_ms = (time.perf_counter() - started) * 1000
    if elapsed_ms >= _SLOW_OPERATION_MS:
        try:
            _timing_logger.info(
                "tool_metrics_timing session=%s react_iter=%d total_ms=%.3f "
                "execution_metrics_ms=%.3f observability_ms=%.3f",
                session_id, react_iter, elapsed_ms, (metrics_finished - started) * 1000,
                elapsed_ms - (metrics_finished - started) * 1000,
            )
        except Exception:
            pass


def snapshot(session_id: str) -> dict:
    # A snapshot is also a durable boundary, but disk I/O must not hold the
    # process-wide metrics lock used by active ReAct rounds.
    flush(str(session_id))
    with _lock:
        captured = _capture_snapshot(_load(session_id, cache=False))
    data = json.loads(json.dumps(captured, ensure_ascii=False))
    try:
        import runtime_observability

        data["observability"] = runtime_observability.snapshot(session_id)
    except Exception:
        pass
    return data


@_pin_dashboard()
def snapshot_all(session_names: Optional[Dict[str, str]] = None) -> dict:
    """Return persisted metrics for every session, including inactive ones."""
    names = session_names or {}
    with _lock:
        root = _root
    disk_rows = _scan_persisted_metrics(root)
    with _lock:
        cached_ids = list(_sessions)
    cached_rows = {}
    for sid in cached_ids:
        with _lock:
            data = _sessions.get(sid)
            captured = _capture_snapshot(data) if data is not None else None
        if captured is not None:
            cached_rows[sid] = copy.deepcopy(captured)
    disk_rows.update(cached_rows)
    sessions = []
    for sid, data in disk_rows.items():
        if not data.get("runs"):
            continue
        row = data
        row["session_name"] = str(names.get(sid) or sid)
        try:
            import runtime_observability

            row["observability"] = runtime_observability.snapshot(sid)
        except Exception:
            pass
        sessions.append(row)
    sessions.sort(key=lambda row: _run_sort_key((row.get("runs") or [{}])[-1]), reverse=True)
    return {"version": 1, "sessions": sessions}


def _scan_persisted_metrics(root: Optional[Path]) -> Dict[str, dict]:
    """Read inactive sessions without blocking active metrics writers."""
    rows: Dict[str, dict] = {}
    if root is None or not root.exists():
        return rows
    for path in root.rglob("execution_metrics.json"):
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            sid = str(loaded.get("session_id") or "")
            if sid and isinstance(loaded.get("runs"), list):
                rows[sid] = loaded
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return rows


@_pin_dashboard()
def list_sessions(session_names: Optional[Dict[str, str]] = None) -> dict:
    """Lightweight session index for the dashboard (no request/phase payload)."""
    names = session_names or {}
    with _lock:
        root = _root
    disk_rows = _scan_persisted_metrics(root)
    with _lock:
        disk_rows.update(_sessions)
        sessions = []
        for sid, data in disk_rows.items():
            runs = data.get("runs") or []
            if not runs:
                continue
            last = runs[-1]
            sessions.append({
                "session_id": sid,
                "session_name": str(names.get(sid) or sid),
                "run_count": len(runs),
                "last_started_at": str(last.get("started_at") or ""),
                "last_finished_at": str(last.get("finished_at") or ""),
                "status": str(last.get("status") or ""),
                "_last_started_order_ns": _run_sort_key(last)[1],
            })
    sessions.sort(
        key=lambda row: (row["last_started_at"], row["_last_started_order_ns"]),
        reverse=True,
    )
    for row in sessions:
        row.pop("_last_started_order_ns", None)
    return {"sessions": sessions}
