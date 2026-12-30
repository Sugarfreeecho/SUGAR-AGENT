"""Monotonic local request spans, carried across worker and hedge threads."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading
import time
from typing import Optional


_current: ContextVar[Optional["RequestPreparationTrace"]] = ContextVar("request_preparation_trace", default=None)
_send_path: ContextVar[Optional["RequestSendPath"]] = ContextVar("request_send_path", default=None)
_UNSET = object()

# Keep the retry decision separate from optional diagnostic collection. Each
# first-token contender owns its physical HTTP write progress.
_write_progress: ContextVar[Optional["RequestWriteProgress"]] = ContextVar(
    "request_write_progress", default=None,
)
LARGE_HEDGE_BODY_BYTES = 2 * 1024 * 1024
WRITE_PROGRESS_POLL_SEC = 0.25


class RequestWriteProgress:
    """Avoid racing another large upload against a write still in progress."""
    def __init__(self):
        self._lock = threading.Lock()
        self._writing = False
        self._finished_at: Optional[float] = None

    def begin(self, size: int) -> None:
        if size >= LARGE_HEDGE_BODY_BYTES:
            with self._lock:
                self._writing = True

    def finish(self) -> None:
        with self._lock:
            if self._writing:
                self._writing = False
                self._finished_at = time.monotonic()

    def hedge_delay(self, timeout: float) -> float:
        with self._lock:
            if self._writing:
                # Re-check after the trace advances, without spinning or
                # requiring a cross-thread wakeup from an HTTP callback.
                return WRITE_PROGRESS_POLL_SEC
            if self._finished_at is None:
                return 0.0
            return max(0.0, self._finished_at + timeout - time.monotonic())


def current_request_write_progress() -> Optional[RequestWriteProgress]:
    return _write_progress.get()


@contextmanager
def request_write_scope(progress: RequestWriteProgress):
    token = _write_progress.set(progress)
    try:
        yield
    finally:
        _write_progress.reset(token)


class RequestSendPath:
    """Bounded ordered points for one worker/first-token path, without payloads.

    A path may try multiple providers. Repeated points remain ordered instead
    of combining the earliest endpoints from different physical attempts.
    """
    def __init__(self, role: str):
        self.role = str(role)
        self._points = []
        self._dropped = 0
        self._lock = threading.Lock()

    def mark(self, name: str) -> None:
        point = {"name": name, "at": time.perf_counter(), "thread": threading.get_ident()}
        with self._lock:
            if len(self._points) < 96:
                self._points.append(point)
            else:
                self._dropped += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {"role": self.role, "points": sorted((dict(p) for p in self._points), key=lambda p:p["at"]),
                    "dropped_points": self._dropped}


class RequestPreparationTrace:
    """Record first endpoints per logical request without writing on the send path."""

    def __init__(self, session_id: str, run_id: str, react_iter: int, *,
                 previous_tool_iter: Optional[int] = None, anchors: Optional[dict] = None):
        self.session_id = session_id
        self.run_id = run_id
        self.react_iter = int(react_iter)
        self.previous_tool_iter = previous_tool_iter
        self._anchors = {str(key): float(value) for key, value in (anchors or {}).items() if value is not None}
        self._lock = threading.Lock()
        self._send_paths = []
        self._dropped_send_paths = 0
        self._header_wall_ms = None

    def new_send_path(self, role: str) -> Optional[RequestSendPath]:
        with self._lock:
            if len(self._send_paths) >= 16:
                self._dropped_send_paths += 1
                return None
            path = RequestSendPath(role)
            self._send_paths.append(path)
            return path

    def mark(self, name: str, at: Optional[float] = None) -> None:
        value = time.perf_counter() if at is None else float(at)
        with self._lock:
            previous = self._anchors.get(name)
            if previous is None or value < previous:
                self._anchors[name] = value

    def mark_first_headers(self, connection: dict, at: float) -> None:
        # A hedge may win on an existing socket while another worker is
        # connecting. Only publish connection phases from the winning send.
        with self._lock:
            if at >= self._anchors.get("http_headers_started", float("inf")):
                return
            for key in ("http_attempt_started", "connect_tcp_started", "connect_tcp_complete",
                        "start_tls_started", "start_tls_complete"):
                self._anchors.pop(key, None)
                if key in connection:
                    self._anchors[key] = connection[key]
            self._anchors["http_headers_started"] = at
            self._header_wall_ms = round((time.time() - (time.perf_counter() - at)) * 1000)

    def snapshot(self) -> dict:
        with self._lock:
            anchors = dict(self._anchors)
            header_wall_ms = self._header_wall_ms
            send_paths = list(self._send_paths)
            dropped_send_paths = self._dropped_send_paths
        result = {
            "session_id": self.session_id, "run_id": self.run_id,
            "react_iter": self.react_iter, "previous_tool_iter": self.previous_tool_iter,
            "clock": "perf_counter", "anchors": anchors,
            "tool_return_boundary": "execute_one_core_return_before_workspace_audit",
            "http_send_observed": "http_send_entered" in anchors,
        }
        if header_wall_ms is not None:
            result["http_headers_unix_ms"] = header_wall_ms
        spans = {
            "entry_to_status_ms": ("astream_entry", "start_status_emit"),
            "status_to_http_send_ms": ("start_status_emit", "http_send_entered"),
            "status_to_headers_ms": ("start_status_emit", "http_headers_started"),
            # httpcore exposes neither DNS nor pool acquisition separately.
            "pre_connect_ms": ("http_attempt_started", "connect_tcp_started"),
            "dns_tcp_ms": ("connect_tcp_started", "connect_tcp_complete"),
            "tls_ms": ("start_tls_started", "start_tls_complete"),
            "post_tls_to_headers_ms": ("start_tls_complete", "http_headers_started"),
            "attempt_to_headers_ms": ("http_attempt_started", "http_headers_started"),
            "tool_return_to_http_send_ms": ("tool_returned", "http_send_entered"),
            "tool_return_to_headers_ms": ("tool_returned", "http_headers_started"),
            "tool_return_to_body_ms": ("tool_returned", "http_body_started"),
            "local_ready_to_http_send_ms": ("local_ready", "http_send_entered"),
            "tool_return_to_commit_ms": ("tool_returned", "tool_result_committed"),
            "preparation_to_http_send_ms": ("preparation_started", "http_send_entered"),
            "worker_queue_ms": ("worker_scheduled", "worker_entered"),
            "worker_schedule_to_dispatch_ms": ("worker_scheduled", "worker_dispatch_entered"),
            "worker_dispatch_to_submit_ms": ("worker_dispatch_entered", "worker_submitted"),
            "worker_executor_queue_ms": ("worker_submitted", "worker_entered"),
            "worker_to_http_send_ms": ("worker_entered", "http_send_entered"),
            "request_conversion_ms": ("request_conversion_started", "request_conversion_completed"),
            "wire_json_encode_ms": ("wire_json_encode_started", "wire_json_encode_completed"),
            "http_send_to_headers_ms": ("http_send_entered", "http_headers_started"),
        }
        for key, (start, end) in spans.items():
            if start in anchors and end in anchors and anchors[end] >= anchors[start]:
                result[key] = round((anchors[end] - anchors[start]) * 1000.0, 3)
        if send_paths or dropped_send_paths:
            result["send_paths"] = [path.snapshot() for path in send_paths]
            result["dropped_send_paths"] = dropped_send_paths
        return result


def current_request_trace() -> Optional[RequestPreparationTrace]:
    return _current.get()


def new_send_path(role: str) -> Optional[RequestSendPath]:
    trace = current_request_trace()
    return trace.new_send_path(role) if trace is not None else None


def mark_send_path(name: str) -> None:
    path = _send_path.get()
    if path is not None:
        path.mark(name)


@contextmanager
def send_path_scope(role: str, *, path=_UNSET):
    path = new_send_path(role) if path is _UNSET else path
    token = _send_path.set(path)
    try:
        mark_send_path("path_entered")
        yield path
    finally:
        mark_send_path("path_exited")
        _send_path.reset(token)


@contextmanager
def send_path_stage(name: str):
    mark_send_path(name + "_started")
    try:
        yield
    except BaseException:
        mark_send_path(name + "_failed")
        raise
    else:
        mark_send_path(name + "_completed")


def new_request_trace(state: dict, react_iter: int, preparation_started: float, *,
                      previous_trace: Optional[RequestPreparationTrace] = None) -> RequestPreparationTrace:
    previous_tool_iter = state.get("_last_tool_returned_iter")
    tool_returned = (state.get("_last_tool_returned_perf")
                     if previous_tool_iter == int(react_iter) - 1 else None)
    session_id = state["session_id"]
    run_id = str(state.get("_runtime_v2_run_id") or "")
    previous_iter = previous_tool_iter if tool_returned is not None else None
    # The outer ReAct retry repeats the same logical iteration. Keep the first
    # actual send, just as the stream/non-stream fallback and hedges already do.
    # The caller owns one local reference; no locks/trace objects enter State.
    if (previous_trace is not None and previous_trace.session_id == session_id
            and previous_trace.run_id == run_id and previous_trace.react_iter == int(react_iter)
            and previous_trace.previous_tool_iter == previous_iter
            and previous_trace.snapshot()["anchors"].get("tool_returned") == tool_returned):
        return previous_trace
    return RequestPreparationTrace(
        session_id, run_id, int(react_iter),
        previous_tool_iter=previous_iter,
        anchors={
            "astream_entry": state.get("_astream_entry_perf") if int(react_iter) == 1 else None,
            "start_status_emit": state.get("_start_status_perf") if int(react_iter) == 1 else None,
            "preparation_started": preparation_started,
            "worker_scheduled": time.perf_counter(),
            "tool_returned": tool_returned,
            "tool_result_committed": state.get("_last_tool_result_committed_perf") if tool_returned is not None else None,
            "local_ready": max(float(tool_returned), float(state.get("_last_model_worker_done_perf") or 0))
            if tool_returned is not None else None,
        },
    )


@contextmanager
def request_timing_scope(trace: RequestPreparationTrace):
    token = _current.set(trace)
    try:
        yield trace
    finally:
        _current.reset(token)
