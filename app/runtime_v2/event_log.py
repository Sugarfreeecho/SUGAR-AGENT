from __future__ import annotations

import ctypes
from bisect import bisect_right
import errno
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from collections import deque, OrderedDict
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional
from agent_local_timing import local_step, local_timed
from event_archive import open_events, open_text

from .event_schema import RuntimeEvent
from .attachment_migration import event_from_record, migrate_payload
from .versions import SEQ_OFFSET_INDEX_VERSION
from .read_probe import open_probe_reader, probe_owner
from .write_probe import open_append_writer

_owned_transactions = ContextVar("runtime_owned_transactions", default=None)
REACT_RECOVERY_MARKER = "react_recovery.pending"


_SEQ_OFFSET_STRIDE = 32
_SEQ_HEADER = re.compile(rb'^\s*\{\s*(?:"schema_version"\s*:\s*\d+\s*,\s*)?"seq"\s*:\s*(\d+)\s*,')


logger = logging.getLogger(__name__)
_windows_unbiased_query = None
_windows_unbiased_query_ready = False
_windows_unbiased_query_guard = threading.Lock()


def _active_uptime_seconds() -> float:
    """Return an acquisition clock that excludes Windows system sleep."""
    global _windows_unbiased_query, _windows_unbiased_query_ready
    if os.name == "nt":
        try:
            if not _windows_unbiased_query_ready:
                with _windows_unbiased_query_guard:
                    if not _windows_unbiased_query_ready:
                        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                        query = kernel32.QueryUnbiasedInterruptTime
                        query.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]
                        query.restype = ctypes.c_bool
                        _windows_unbiased_query = query
                        _windows_unbiased_query_ready = True
            value = ctypes.c_ulonglong()
            query = _windows_unbiased_query
            if callable(query) and query(ctypes.byref(value)):
                return float(value.value) / 10_000_000.0
        except Exception:
            _windows_unbiased_query_ready = True
    return time.monotonic()


class RuntimeEventLogCorruptionError(RuntimeError):
    """Raised when the append-only fact source contains an unreadable row."""

    def __init__(
        self,
        session_id: str,
        path: Path,
        *,
        line_number: Optional[int] = None,
        byte_offset: Optional[int] = None,
        detail: str = "invalid runtime event",
    ) -> None:
        location = f"line {line_number}" if line_number is not None else f"byte {byte_offset or 0}"
        super().__init__(
            f"Runtime V2 event log is corrupt for session {session_id!r} at {location}: {detail}. "
            "Run the explicit Runtime V2 repair service before continuing."
        )
        self.session_id = session_id
        self.path = path
        self.line_number = line_number
        self.byte_offset = byte_offset
        self.detail = detail


class RuntimeEventLogBusyError(TimeoutError):
    """Raised when a session transaction cannot acquire its lock in time."""

    def __init__(self, session_id: str, stage: str, timeout_seconds: float) -> None:
        super().__init__(
            f"Runtime V2 session {session_id!r} remained busy while waiting for "
            f"{stage} for {timeout_seconds:.3f}s"
        )
        self.session_id = session_id
        self.stage = stage
        self.timeout_seconds = timeout_seconds


class SessionEventLog:
    """Append-only per-session JSONL event log.

    The log is the V2 fact source. Metadata, snapshots, and indexes should be
    treated as rebuildable projections.
    """

    _global_locks: Dict[str, threading.RLock] = {}
    _global_locks_guard = threading.Lock()
    _seq_cache: Dict[str, tuple[int, int, int, int, int]] = {}
    _seq_cache_guard = threading.Lock()
    # Exact bytes from successful writes only. This bounded process-local tail
    # can bridge adjacent owned commits; it is never an integrity verdict for
    # externally written facts or a replacement for independent recovery reads.
    _owned_appends = OrderedDict()
    _owned_appends_guard = threading.Lock()
    _OWNED_APPEND_PATHS = 64
    _OWNED_APPEND_BYTES = 256 * 1024
    _OWNED_APPEND_ROWS = 32

    def __init__(self, root: os.PathLike[str] | str, path_resolver: Optional[Callable[[str], os.PathLike[str] | str]] = None):
        self.root = Path(root)
        self._path_resolver = path_resolver

    def session_dir(self, session_id: str) -> Path:
        safe_id = self._validate_session_id(session_id)
        if self._path_resolver is not None:
            directory = self._path_resolver(safe_id)
            return directory if isinstance(directory, Path) else Path(directory)
        return self.root / safe_id

    def event_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "events.jsonl"

    def seq_offset_index_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / "snapshots" / "seq_offset_index.json"

    def append(self, session_id: str, event_type: str, payload: Optional[dict] = None, run_id: Optional[str] = None) -> RuntimeEvent:
        with self.session_transaction(session_id):
            return self._append_unlocked(session_id, event_type, payload=payload, run_id=run_id)

    def append_batch(self, session_id: str, rows: Iterable[dict]) -> List[RuntimeEvent]:
        """Append a related group while owning the same session/file lock."""
        with self.session_transaction(session_id):
            return self._append_many_unlocked(session_id, rows)

    def _append_many_unlocked(self, session_id: str, rows: Iterable[dict]) -> List[RuntimeEvent]:
        """Write a batch with one seq lookup and one file open.

        The caller must own ``session_transaction``. This is the hot path for
        branch materialization, where opening the log once is materially faster
        than thousands of individual appends.
        """
        clean = [row for row in rows if isinstance(row, dict) and str(row.get("type") or "").strip()]
        if not clean:
            return []
        path = self.event_path(session_id)
        next_seq = self.next_seq(session_id, _event_path=path)
        events: List[RuntimeEvent] = []
        for offset, row in enumerate(clean):
            events.append(RuntimeEvent(
                seq=next_seq + offset,
                type=str(row.get("type") or "").strip(),
                session_id=session_id,
                run_id=str(row.get("run_id") or "").strip() or None,
                payload=migrate_payload(row.get("type"), dict(row.get("payload") or {})) if isinstance(row.get("payload"), dict) else {},
            ))
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded = [
            json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
            for event in events
        ]
        start_offset = path.stat().st_size if path.exists() else 0
        with open_append_writer(path) as fh:
            writer_before = os.fstat(fh.fileno())
            fh.writelines(encoded)
            fh.flush()
            receipt = {"before": writer_before, "after": os.fstat(fh.fileno()),
                       "encoded": ("".join(encoded).encode("utf-8")
                                   if sum(map(len, encoded)) <= self._OWNED_APPEND_BYTES else None)}
        self._update_seq_cache(session_id, events[-1].seq, _event_path=path,
                               _source_stat=receipt["after"])
        self._update_seq_offset_index_after_append(session_id, events, encoded, start_offset)
        self._checkpoint_recovery_on_finish(session_id, events)
        self._remember_owned_append(path, receipt)
        return events

    @local_timed("fact_append")
    def _append_unlocked(self, session_id: str, event_type: str, payload: Optional[dict] = None, run_id: Optional[str] = None, *, append_receipt=None) -> RuntimeEvent:
        if append_receipt is not None:
            append_receipt.clear()
        path = self.event_path(session_id)
        seq = self.next_seq(session_id, _event_path=path)
        event = RuntimeEvent(
            seq=seq,
            type=event_type,
            session_id=session_id,
            run_id=run_id,
            payload=migrate_payload(event_type, payload or {}),
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        start_offset = path.stat().st_size if path.exists() else 0
        encoded = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
        with open_append_writer(path) as fh:
            writer_before = os.fstat(fh.fileno())
            fh.write(encoded)
            fh.flush()
            receipt = {"before": writer_before, "after": os.fstat(fh.fileno()),
                       "encoded": encoded.encode("utf-8")}
            if append_receipt is not None:
                # An internal receipt is published only after the ordinary fact
                # write/flush succeeded. It never enters the event payload.
                append_receipt.update(receipt)
        self._update_seq_cache(session_id, event.seq, _event_path=path,
                               _source_stat=receipt["after"])
        self._update_seq_offset_index_after_append(session_id, [event], [encoded], start_offset)
        self._checkpoint_recovery_on_finish(session_id, [event])
        self._remember_owned_append(path, receipt)
        return event

    @staticmethod
    def _append_stat(stat):
        return int(stat.st_dev), int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns)

    @classmethod
    def _remember_owned_append(cls, path, receipt):
        key = os.path.normcase(os.path.abspath(path))
        before, after, encoded = receipt["before"], receipt["after"], receipt["encoded"]
        row = (before, after, encoded)
        with cls._owned_appends_guard:
            rows, size = cls._owned_appends.pop(key, (deque(), 0))
            if (not isinstance(encoded, bytes) or len(encoded) > cls._OWNED_APPEND_BYTES or not before.st_ino
                    or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
                    or after.st_size != before.st_size + len(encoded)):
                return
            if rows and cls._append_stat(rows[-1][1]) != cls._append_stat(before):
                rows, size = deque(), 0
            rows.append(row)
            size += len(encoded)
            while len(rows) > cls._OWNED_APPEND_ROWS or size > cls._OWNED_APPEND_BYTES:
                size -= len(rows.popleft()[2])
            cls._owned_appends[key] = (rows, size)
            while len(cls._owned_appends) > cls._OWNED_APPEND_PATHS:
                cls._owned_appends.popitem(last=False)

    def recent_owned_append(self, session_id, source, current_stat):
        """Return an exact contiguous writer receipt, or require a disk read.

        Both the old boundary and the current named file must match the writer
        handles' identity, size and mtime. Missing/evicted writes, another
        process, repair, truncation and replacement all take the normal path.
        Returned bytes are immutable and were captured after successful flush.
        """
        if not isinstance(source, dict):
            return None
        identity = source.get("identity")
        size, mtime = source.get("size"), source.get("mtime_ns")
        if not (isinstance(identity, list) and len(identity) == 2 and identity[1]
                and type(size) is int and type(mtime) is int):
            return None
        key = os.path.normcase(os.path.abspath(self.event_path(session_id)))
        with self._owned_appends_guard:
            cached = self._owned_appends.get(key)
            rows = tuple(cached[0]) if cached else ()
        if not rows or self._append_stat(rows[-1][1]) != self._append_stat(current_stat):
            return None
        expected = (*identity, size, mtime)
        for index, row in enumerate(rows):
            if self._append_stat(row[0]) == expected:
                return {"before": row[0], "after": rows[-1][1],
                        "encoded": b"".join(item[2] for item in rows[index:])}
        return None

    def append_event(self, event: RuntimeEvent) -> RuntimeEvent:
        from dataclasses import replace
        event = replace(event, payload=migrate_payload(event.type, event.payload))
        with self.session_transaction(event.session_id):
            path = self.event_path(event.session_id)
            expected = self.next_seq(event.session_id, _event_path=path)
            if event.seq != expected:
                event = RuntimeEvent(
                    seq=expected,
                    type=event.type,
                    session_id=event.session_id,
                    timestamp=event.timestamp,
                    run_id=event.run_id,
                    payload=event.payload,
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            start_offset = path.stat().st_size if path.exists() else 0
            encoded = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(encoded)
                fh.flush()
                writer_after = os.fstat(fh.fileno())
            self._update_seq_cache(event.session_id, event.seq, _event_path=path,
                                   _source_stat=writer_after)
            self._update_seq_offset_index_after_append(
                event.session_id, [event], [encoded], start_offset
            )
            self._checkpoint_recovery_on_finish(event.session_id, [event])
            return event

    def _checkpoint_recovery_on_finish(self, session_id: str, events: Iterable[RuntimeEvent]) -> None:
        terminal = None
        checkpoint = False
        for event in events:
            if event.type in {"run_finished", "run_failed", "run_interrupted"}:
                terminal = event
            elif event.type in {"assistant_final_committed", "message_assistant_final"}:
                checkpoint = True
        if terminal is None and not checkpoint:
            return
        if terminal is not None:
            # A graceful restart releases the writer fence. Keep a discovery
            # hint under the same fact lock until a later terminal replaces it.
            # Admission always rechecks the authoritative run and user intent.
            try:
                from session_lifecycle import AUTO_RESUME_INTERRUPT_REASONS
                marker = self.session_dir(session_id) / REACT_RECOVERY_MARKER
                if (terminal.type == "run_interrupted"
                        and str((terminal.payload or {}).get("reason") or "").strip() in AUTO_RESUME_INTERRUPT_REASONS):
                    marker.touch()
                else:
                    marker.unlink(missing_ok=True)
            except OSError:
                logger.warning("recovery marker update failed session=%s", session_id, exc_info=True)
        try:
            from .execution_journal import ExecutionJournal
            ExecutionJournal.checkpoint_cached(self, session_id, events)
        except Exception:
            # A rebuildable derivative must never turn a durable append into
            # a reported failure or cause a retry of an executed tool.
            logger.warning("execution_recovery_schedule_failed session=%s", session_id, exc_info=True)

    def read_all(self, session_id: str) -> List[RuntimeEvent]:
        return list(self.iter_events(session_id))

    def read_after_seq(self, session_id: str, after_seq: int, *, end_offset: Optional[int] = None) -> List[RuntimeEvent]:
        return list(self.iter_after_seq(session_id, after_seq, end_offset=end_offset, _buffer_suffix=True))

    def iter_after_seq(self, session_id: str, after_seq: int, *, end_offset: Optional[int] = None,
                       read_metadata: Optional[dict] = None, _buffer_suffix: bool = False) -> Iterable[RuntimeEvent]:
        after = int(after_seq)
        entries = self._read_or_build_seq_offset_index(session_id)
        offset = self._offset_at_or_before_seq(entries, after + 1)
        for event in self._iter_events_from_offset(session_id, offset, end_offset=end_offset,
                                                   read_metadata=read_metadata, buffer_suffix=_buffer_suffix):
            if event.seq > after:
                yield event

    def read_by_seqs(self, session_id: str, sequences: Iterable[int]) -> List[RuntimeEvent]:
        """Read indexed visible facts without decoding intervening stream updates.

        Each requested fact starts at its nearest sparse anchor. Adjacent facts
        share a seek; unrelated token/execution payloads are never materialized.
        The caller's published sequence list also bounds a concurrent append.
        """
        wanted = sorted({int(seq) for seq in sequences if int(seq) > 0})
        path = self.event_path(session_id)
        if not wanted or not path.exists():
            return []
        entries = self._read_or_build_seq_offset_index(session_id)
        anchors = [int(entry[0]) for entry in entries]
        grouped: dict[int, list[int]] = {}
        for seq in wanted:
            pos = bisect_right(anchors, seq) - 1
            offset = int(entries[pos][1]) if pos >= 0 else 0
            grouped.setdefault(offset, []).append(seq)
        result = []
        with open_events(path) as fh:
            for offset, targets in grouped.items():
                remaining = set(targets)
                fh.seek(offset)
                while remaining:
                    row_offset = fh.tell()
                    raw = fh.readline()
                    if not raw:
                        break
                    if not raw.strip():
                        continue
                    try:
                        header = _SEQ_HEADER.match(raw)
                        record = None
                        if header:
                            seq = int(header.group(1))
                        else:
                            record = json.loads(raw.decode("utf-8"))
                            seq = int(record["seq"])
                        if seq > targets[-1]:
                            break
                        if seq in remaining:
                            result.append(event_from_record(record if record is not None
                                                            else json.loads(raw.decode("utf-8"))))
                            remaining.remove(seq)
                    except Exception as exc:
                        raise RuntimeEventLogCorruptionError(
                            session_id, path, byte_offset=row_offset, detail=str(exc)
                        ) from exc
        return result

    def read_latest(self, session_id: str, limit: int) -> List[RuntimeEvent]:
        limit = max(0, int(limit))
        if limit <= 0:
            return []
        entries = self._read_or_build_seq_offset_index(session_id)
        entry_back = max(1, (limit + _SEQ_OFFSET_STRIDE - 1) // _SEQ_OFFSET_STRIDE + 1)
        offset = int(entries[-entry_back][1]) if len(entries) >= entry_back else 0
        rows = deque(maxlen=limit)
        for ev in self._iter_events_from_offset(session_id, offset):
            rows.append(ev)
        return list(rows)

    def read_tail_window(
        self,
        session_id: str,
        *,
        max_bytes: int = 1024 * 1024,
        max_events: int = 5000,
    ) -> tuple[List[RuntimeEvent], bool]:
        """Read a suffix of the JSONL log without scanning from the beginning.

        Returns ``(events, reached_start)`` with events in chronological order.
        A partial first line is discarded when reading a suffix. Any malformed
        complete or trailing row is surfaced as corruption instead of silently
        deleting facts from the projection.
        """
        max_bytes = max(4096, int(max_bytes))
        max_events = max(1, int(max_events))
        path = self.event_path(session_id)
        if not path.exists():
            return [], True
        size = path.stat().st_size
        if size <= 0:
            return [], True
        read_size = min(size, max_bytes)
        reached_start = read_size >= size
        with open_events(path) as fh:
            fh.seek(size - read_size)
            data = fh.read(read_size)
        if not reached_start:
            first_newline = data.find(b"\n")
            if first_newline >= 0:
                data = data[first_newline + 1:]
            else:
                data = b""
        rows: deque[RuntimeEvent] = deque(maxlen=max_events)
        base_offset = size - read_size
        relative_offset = 0
        for raw_line in data.splitlines(keepends=True):
            line = raw_line.strip()
            if not line:
                relative_offset += len(raw_line)
                continue
            try:
                rows.append(event_from_record(json.loads(line.decode("utf-8"))))
            except Exception as exc:
                raise RuntimeEventLogCorruptionError(
                    session_id,
                    path,
                    byte_offset=base_offset + relative_offset,
                    detail=str(exc),
                ) from exc
            relative_offset += len(raw_line)
        return list(rows), reached_start

    def read_before_seq(self, session_id: str, before_seq: int, limit: int) -> List[RuntimeEvent]:
        before = int(before_seq)
        limit = max(0, int(limit))
        if limit <= 0:
            return []
        entries = self._read_or_build_seq_offset_index(session_id)
        eligible = [entry for entry in entries if int(entry[0]) < before]
        entry_back = max(1, (limit + _SEQ_OFFSET_STRIDE - 1) // _SEQ_OFFSET_STRIDE + 1)
        offset = int(eligible[-entry_back][1]) if len(eligible) >= entry_back else 0
        rows = deque(maxlen=limit)
        for ev in self._iter_events_from_offset(session_id, offset):
            if ev.seq < before:
                rows.append(ev)
            else:
                break
        return list(rows)

    def iter_events(self, session_id: str, *, end_offset: Optional[int] = None,
                    read_metadata: Optional[dict] = None,
                    _skip_attachment_types: frozenset[str] = frozenset()) -> Iterable[RuntimeEvent]:
        yield from self._iter_events_from_offset(session_id, 0, end_offset=end_offset,
                                                read_metadata=read_metadata,
                                                _skip_attachment_types=_skip_attachment_types)

    def iter_from_offset(self, session_id: str, offset: int, *, end_offset: Optional[int] = None,
                         read_metadata: Optional[dict] = None, buffer_suffix: bool = False) -> Iterable[RuntimeEvent]:
        """Replay a previously validated complete-fact byte boundary."""
        yield from self._iter_events_from_offset(session_id, offset, end_offset=end_offset,
                                                 read_metadata=read_metadata, buffer_suffix=buffer_suffix)

    def _iter_events_from_offset(self, session_id: str, offset: int, *, end_offset: Optional[int] = None,
                                 read_metadata: Optional[dict] = None, buffer_suffix: bool = False,
                                 _skip_attachment_types: frozenset[str] = frozenset()) -> Iterable[RuntimeEvent]:
        path = self.event_path(session_id)
        if not path.exists():
            return
        with self._event_read_stream(path, max(0, int(offset)), end_offset, buffer_suffix) as (fh, base, opened_stat):
            # Track consumed bytes rather than asking BufferedReader.tell() on
            # every row. On Windows tell() reaches the raw file position and
            # yields the GIL, turning tens of thousands of short reads into
            # long scheduling waits while startup workers are busy.
            position = max(0, int(offset))
            if read_metadata is not None:
                read_metadata["identity"] = [int(opened_stat.st_dev), int(opened_stat.st_ino)]
            line_number = 0
            while True:
                remaining = None if end_offset is None else int(end_offset) - position
                if remaining is not None and remaining <= 0:
                    break
                raw_line = fh.readline() if remaining is None else fh.readline(remaining)
                if not raw_line:
                    break
                position += len(raw_line)
                # The snapshot may have observed a writer's partial last line.
                # Leave that fact for the next read instead of decoding half JSON.
                if end_offset is not None and not raw_line.endswith(b"\n"):
                    break
                line_number += 1
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line.decode("utf-8"))
                    # A UI-only reader can omit image compatibility scans on
                    # facts it never renders. Every envelope is still decoded
                    # and schema-validated; ordinary/model readers migrate all.
                    skip_images = (
                        _skip_attachment_types and isinstance(record, dict)
                        and record.get("type") in _skip_attachment_types
                    )
                    event = RuntimeEvent.from_dict(record) if skip_images else event_from_record(record)
                    if read_metadata is not None:
                        read_metadata.update(byte_offset=position, last_runtime_seq=int(event.seq))
                    yield event
                except Exception as exc:
                    raise RuntimeEventLogCorruptionError(
                        session_id,
                        path,
                        line_number=line_number,
                        detail=str(exc),
                    ) from exc

    @staticmethod
    @contextmanager
    def _event_read_stream(path, offset, end_offset, buffer_suffix):
        # Materialized suffix reads can release the shared handle before any
        # event is yielded. Ordinary streaming iterators retain private handles.
        limit = 256 * 1024
        if buffer_suffix and os.name == "nt":
            size = path.stat().st_size
            stop = size if end_offset is None else min(size, int(end_offset))
            if 0 <= stop - offset <= limit:
                data = None
                with open_probe_reader(path) as source:
                    stat = os.fstat(source.fileno())
                    stop = stat.st_size if end_offset is None else min(stat.st_size, int(end_offset))
                    if 0 <= stop - offset <= limit:
                        source.seek(offset)
                        data = source.read(stop - offset)
                if data is not None:
                    with io.BytesIO(data) as stream:
                        yield stream, offset, stat
                    return
        # Rebuilds stream large fact logs; a bounded larger buffer reduces
        # file reads/GIL handoffs without materializing the whole history.
        with open_events(path, buffering=256 * 1024) as stream:
            stream.seek(offset)
            yield stream, 0, os.fstat(stream.fileno())

    @staticmethod
    def _offset_at_or_before_seq(entries: List[List[int]], target_seq: int) -> int:
        offset = 0
        target = int(target_seq)
        for seq, candidate in entries:
            if int(seq) > target:
                break
            offset = int(candidate)
        return offset

    def _read_or_build_seq_offset_index(self, session_id: str) -> List[List[int]]:
        path = self.seq_offset_index_path(session_id)
        event_path = self.event_path(session_id)
        if not event_path.exists():
            return []
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            entries = data.get("entries") if isinstance(data, dict) else None
            if (
                int(data.get("index_version") or 0) == SEQ_OFFSET_INDEX_VERSION
                and isinstance(entries, list)
                and self._seq_offset_entries_valid(event_path, entries)
            ):
                return [[int(row[0]), int(row[1])] for row in entries]
        except Exception:
            pass
        return self._build_seq_offset_index(session_id)

    @staticmethod
    def _seq_offset_entries_valid(event_path: Path, entries: List[object]) -> bool:
        if not entries:
            return event_path.stat().st_size == 0
        last_seq = -1
        last_offset = -1
        try:
            for raw in entries:
                if not isinstance(raw, list) or len(raw) != 2:
                    return False
                seq, offset = int(raw[0]), int(raw[1])
                if seq <= last_seq or offset <= last_offset:
                    return False
                last_seq, last_offset = seq, offset
            if last_offset >= event_path.stat().st_size:
                return False
            with open_probe_reader(event_path) as fh:
                fh.seek(last_offset)
                row = event_from_record(json.loads(fh.readline().decode("utf-8")))
            return int(row.seq) == last_seq
        except Exception:
            return False

    def _build_seq_offset_index(self, session_id: str) -> List[List[int]]:
        event_path = self.event_path(session_id)
        if not event_path.exists():
            return []
        entries: List[List[int]] = []
        offset = 0
        with open_events(event_path) as fh:
            for ordinal, raw_line in enumerate(fh):
                line = raw_line.strip()
                if line:
                    try:
                        event = event_from_record(json.loads(line.decode("utf-8")))
                    except Exception as exc:
                        raise RuntimeEventLogCorruptionError(
                            session_id,
                            event_path,
                            line_number=ordinal + 1,
                            detail=str(exc),
                        ) from exc
                    if ordinal % _SEQ_OFFSET_STRIDE == 0:
                        entries.append([int(event.seq), int(offset)])
                offset += len(raw_line)
        self._write_seq_offset_index(session_id, entries)
        return entries

    def _write_seq_offset_index(self, session_id: str, entries: List[List[int]]) -> None:
        path = self.seq_offset_index_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep atomic-write temporaries shorter than the public filename: valid
        # nested Windows session paths must not fail only when building a cache.
        tmp = path.with_name(f".i-{uuid.uuid4().hex[:12]}")
        try:
            with tmp.open("x", encoding="utf-8") as fh:
                json.dump(
                    {
                        "index_version": SEQ_OFFSET_INDEX_VERSION,
                        "stride": _SEQ_OFFSET_STRIDE,
                        "entries": entries,
                    },
                    fh,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def _update_seq_offset_index_after_append(
        self,
        session_id: str,
        events: List[RuntimeEvent],
        encoded: List[str],
        start_offset: int,
    ) -> None:
        """Best-effort maintenance for a rebuildable sparse index.

        Index failure must never turn a successfully appended fact into an
        apparent failed transaction; readers will rebuild it lazily.
        """
        # Existing offsets remain valid after an append. Only a new sparse
        # anchor can change this index; avoid reading and fsyncing identical
        # contents for the other 31 events in each stride.
        if not any((int(event.seq) - 1) % _SEQ_OFFSET_STRIDE == 0 for event in events):
            return
        path = self.seq_offset_index_path(session_id)
        if not path.exists():
            return
        started = time.perf_counter()
        entry_count = 0
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
            if int(data.get("index_version") or 0) != SEQ_OFFSET_INDEX_VERSION:
                path.unlink(missing_ok=True)
                return
            entries = [list(row) for row in data.get("entries") or []]
            entry_count = len(entries)
            offset = int(start_offset)
            for event, row in zip(events, encoded):
                if (int(event.seq) - 1) % _SEQ_OFFSET_STRIDE == 0:
                    if not entries or int(entries[-1][0]) < int(event.seq):
                        entries.append([int(event.seq), offset])
                offset += len(row.encode("utf-8"))
            if len(entries) > entry_count:
                self._write_seq_offset_index(session_id, entries)
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except Exception:
                pass
        finally:
            elapsed_ms = int(max(0.0, (time.perf_counter() - started) * 1000.0))
            if elapsed_ms >= 50:
                logger.info(
                    "runtime_v2_seq_index_timing session=%s ms=%d entries=%d",
                    session_id, elapsed_ms, entry_count,
                )

    def next_seq(self, session_id: str, *, _event_path: Optional[Path] = None) -> int:
        path = self.event_path(session_id) if _event_path is None else _event_path
        cached = self._cached_last_seq(session_id, _event_path=path)
        if cached is not None:
            return cached + 1
        try:
            before = path.stat()
        except FileNotFoundError:
            return 1
        last = self._read_last_seq_from_tail(path)
        # A nontransactional reader may race a writer. Do not attach an older
        # observed cursor to metadata obtained after that writer's append.
        self._update_seq_cache(session_id, last, _event_path=path, _source_stat=before)
        return last + 1

    @staticmethod
    def _read_last_seq_from_tail(path: Path, chunk_size: int = 64 * 1024) -> int:
        """Return the newest valid sequence without scanning a long JSONL file."""
        try:
            with open_events(path) as fh:
                fh.seek(0, os.SEEK_END)
                pos = fh.tell()
                pending = b""
                while pos > 0:
                    take = min(max(1024, int(chunk_size)), pos)
                    pos -= take
                    fh.seek(pos)
                    pending = fh.read(take) + pending
                    lines = pending.splitlines()
                    if pos > 0 and lines:
                        pending = lines.pop(0)
                    else:
                        pending = b""
                    for raw in reversed(lines):
                        if not raw.strip():
                            continue
                        try:
                            data = json.loads(raw.decode("utf-8"))
                            return max(0, int(data.get("seq") or 0))
                        except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
                            continue
                if pending.strip():
                    try:
                        data = json.loads(pending.decode("utf-8"))
                        return max(0, int(data.get("seq") or 0))
                    except (UnicodeDecodeError, ValueError, TypeError, json.JSONDecodeError):
                        pass
        except OSError:
            pass
        return 0

    def repair(self, session_id: str) -> Dict[str, int]:
        """Drop malformed lines without changing published sequence IDs.

        Sequence gaps are valid. Renumbering would invalidate history-operation
        targets, branch anchors and SSE cursors. Duplicate/non-monotonic IDs are
        reported for explicit migration instead of being guessed here.
        """
        with self.session_transaction(session_id):
            path = self.event_path(session_id)
            if not path.exists():
                return {"kept": 0, "dropped": 0, "duplicates": 0, "non_monotonic": 0}
            kept: List[RuntimeEvent] = []
            dropped = 0
            with open_text(path) as fh:
                for line in fh:
                    try:
                        ev = event_from_record(json.loads(line))
                    except Exception:
                        dropped += 1
                        continue
                    kept.append(ev)
            seqs = [int(ev.seq) for ev in kept]
            duplicates = len(seqs) - len(set(seqs))
            non_monotonic = sum(1 for i in range(1, len(seqs)) if seqs[i] <= seqs[i - 1])
            tmp = path.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8", newline="\n") as fh:
                for ev in kept:
                    fh.write(json.dumps(ev.to_dict(), ensure_ascii=False, separators=(",", ":")))
                    fh.write("\n")
            tmp.replace(path)
            self._update_seq_cache(session_id, max(seqs, default=0))
            try:
                self.seq_offset_index_path(session_id).unlink(missing_ok=True)
            except Exception:
                pass
            return {
                "kept": len(kept),
                "dropped": dropped,
                "duplicates": duplicates,
                "non_monotonic": non_monotonic,
            }

    def _cache_scope_for(self, session_id: str) -> str:
        return os.path.normcase(os.path.abspath(str(self.event_path(session_id))))

    def _cached_last_seq(self, session_id: str, *, _event_path: Optional[Path] = None) -> Optional[int]:
        path = self.event_path(session_id) if _event_path is None else _event_path
        try:
            stat = path.stat()
        except OSError:
            return None
        if not stat.st_ino:
            return None
        scope = os.path.normcase(os.path.abspath(str(path)))
        with self._seq_cache_guard:
            cached = self._seq_cache.get(scope)
        if not cached or len(cached) != 5:
            return None
        mtime_ns, size, last, device, inode = cached
        if (mtime_ns, size, device, inode) == (stat.st_mtime_ns, stat.st_size, stat.st_dev, stat.st_ino):
            return int(last)
        return None

    def _update_seq_cache(self, session_id: str, last_seq: int, *,
                          _event_path: Optional[Path] = None, _source_stat=None) -> None:
        path = self.event_path(session_id) if _event_path is None else _event_path
        scope = os.path.normcase(os.path.abspath(str(path)))
        try:
            stat = path.stat()
        except OSError:
            with self._seq_cache_guard:
                self._seq_cache.pop(scope, None)
            return
        with self._seq_cache_guard:
            if (not stat.st_ino or (_source_stat is not None
                                   and self._append_stat(stat) != self._append_stat(_source_stat))):
                self._seq_cache.pop(scope, None)
            else:
                self._seq_cache[scope] = (int(stat.st_mtime_ns), int(stat.st_size), int(last_seq),
                                         int(stat.st_dev), int(stat.st_ino))

    def _lock_for(self, session_id: str) -> threading.RLock:
        safe_id = self._validate_session_id(session_id)
        scope = os.path.normcase(os.path.abspath(str(self.session_dir(safe_id))))
        with self._global_locks_guard:
            lock = self._global_locks.get(scope)
            if lock is None:
                lock = threading.RLock()
                self._global_locks[scope] = lock
            return lock

    @contextmanager
    def session_transaction(
        self,
        session_id: str,
        timeout_seconds: Optional[float] = None,
    ):
        """Serialize a session commit in this process and across workers.

        Lock acquisition is bounded so a wedged worker cannot suspend the ReAct
        loop indefinitely when an online caller supplies a timeout. Maintenance,
        migration, and repair callers remain unbounded by default.
        """
        # Include the process-lock lookup and file-lock path in the same
        # guarded, owner-local scope. The resolver rechecks the index and
        # directory identities after any wait. Aliased roots never cache.
        owner = getattr(self._path_resolver, "__self__", None)
        scope = getattr(owner, "_session_path_resolution_scope", None)
        with scope() if callable(scope) else nullcontext():
            with self._locked_transaction(session_id, timeout_seconds):
                yield

    @contextmanager
    def _locked_transaction(self, session_id: str, timeout_seconds: Optional[float]):
        safe_id = self._validate_session_id(session_id)
        with local_step("transaction_lock_lookup", min_ms=5):
            lock = self._lock_for(safe_id)
        timeout = self._transaction_timeout_seconds(timeout_seconds)
        started = _active_uptime_seconds()
        deadline = None if timeout is None else started + timeout
        with local_step("transaction_thread_lock", min_ms=5):
            acquired = self._acquire_thread_lock(
                lock,
                session_id=safe_id,
                deadline=deadline,
                started=started,
            )
        thread_lock_ms = int(max(0.0, (_active_uptime_seconds() - started) * 1000.0))
        if not acquired:
            logger.warning(
                "runtime_v2_transaction_timeout session=%s stage=in_process_lock timeout_seconds=%.3f",
                safe_id,
                timeout or 0.0,
            )
            raise RuntimeEventLogBusyError(safe_id, "in-process session lock", timeout or 0.0)
        try:
            file_lock_started = _active_uptime_seconds()
            with local_step("transaction_directory", min_ms=5):
                session_dir = self.session_dir(safe_id)
                session_dir.mkdir(parents=True, exist_ok=True)
                lock_path = session_dir / ".events.lock"
                directory_stat = session_dir.stat()
            identity = (os.path.normcase(os.path.abspath(lock_path)),
                        directory_stat.st_dev, directory_stat.st_ino)
            owned = _owned_transactions.get() or {}
            owner_id = probe_owner()
            active = owned.get(identity)
            if active and active[0] == owner_id and active[1][0]:
                # Same logical task and thread already own the OS file lock.
                # A copied context in another thread/task must acquire its own.
                yield
                return
            with ExitStack() as files:
                with local_step("transaction_file_open", min_ms=5):
                    fh = files.enter_context(lock_path.open("a+b"))
                with local_step("transaction_os_lock", min_ms=5):
                    self._lock_file(
                        fh,
                        session_id=safe_id,
                        deadline=deadline,
                        timeout_seconds=timeout,
                        started=started,
                    )
                file_open_and_lock_ms = int(max(0.0, (_active_uptime_seconds() - file_lock_started) * 1000.0))
                if max(thread_lock_ms, file_open_and_lock_ms) >= 50:
                    logger.info(
                        "runtime_v2_lock_acquire_timing session=%s thread_lock_ms=%d file_open_and_lock_ms=%d",
                        safe_id, thread_lock_ms, file_open_and_lock_ms,
                    )
                try:
                    lease = [True]
                    token = _owned_transactions.set({**owned, identity: (owner_id, lease)})
                    try:
                        yield
                    finally:
                        lease[0] = False
                        _owned_transactions.reset(token)
                finally:
                    self._unlock_file(fh)
        finally:
            lock.release()

    @staticmethod
    def _lock_file(
        fh,
        *,
        session_id: str = "",
        deadline: Optional[float] = None,
        timeout_seconds: Optional[float] = None,
        started: Optional[float] = None,
    ) -> None:
        if deadline is None:
            if os.name == "nt":
                import msvcrt
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                return
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            return

        if os.name == "nt":
            import msvcrt
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                now = _active_uptime_seconds()
                SessionEventLog._log_slow_lock_wait(
                    session_id,
                    "cross-worker file lock",
                    started if started is not None else now,
                    now,
                )
                remaining = deadline - now
                if remaining <= 0:
                    timeout = max(0.0, float(timeout_seconds or 0.0))
                    logger.warning(
                        "runtime_v2_transaction_timeout session=%s stage=file_lock timeout_seconds=%.3f",
                        session_id,
                        timeout,
                    )
                    raise RuntimeEventLogBusyError(session_id, "cross-worker file lock", timeout) from exc
                time.sleep(min(0.05, remaining))

    @staticmethod
    def _acquire_thread_lock(
        lock: threading.RLock,
        *,
        session_id: str,
        deadline: Optional[float],
        started: float,
    ) -> bool:
        if deadline is None:
            lock.acquire()
            return True
        while True:
            now = _active_uptime_seconds()
            remaining = deadline - now
            if remaining <= 0:
                return False
            if lock.acquire(timeout=min(0.25, remaining)):
                return True
            SessionEventLog._log_slow_lock_wait(
                session_id,
                "in-process session lock",
                started,
                _active_uptime_seconds(),
            )

    @staticmethod
    def _log_slow_lock_wait(session_id: str, stage: str, started: float, now: float) -> None:
        waited = max(0.0, now - started)
        try:
            warning_seconds = max(
                0.0,
                float(os.getenv("RUNTIME_V2_SLOW_LOCK_WARNING_SECONDS", "2")),
            )
        except (TypeError, ValueError):
            warning_seconds = 2.0
        if warning_seconds and waited >= warning_seconds:
            # Log on coarse warning intervals rather than every polling tick.
            previous_bucket = int(max(0.0, waited - 0.25) / warning_seconds)
            current_bucket = int(waited / warning_seconds)
            if current_bucket > previous_bucket:
                logger.warning(
                    "runtime_v2_slow_lock_wait session=%s stage=%s waited_seconds=%.3f",
                    session_id,
                    stage,
                    waited,
                )

    @staticmethod
    def _unlock_file(fh) -> None:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            return
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _validate_session_id(session_id: str) -> str:
        safe_id = str(session_id or "").strip()
        if not safe_id:
            raise ValueError("session_id is required")
        if any(part in safe_id for part in ("/", "\\", "..")):
            raise ValueError("session_id contains invalid path characters")
        return safe_id

    @staticmethod
    def _transaction_timeout_seconds(value: Optional[float]) -> Optional[float]:
        if value is None:
            return None
        try:
            timeout = float(value)
        except (TypeError, ValueError):
            return None
        if timeout <= 0:
            return None
        return timeout
