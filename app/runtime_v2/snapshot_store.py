from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, NamedTuple, Optional
from agent_local_timing import local_timed, local_step

from .event_log import (RuntimeEventLogBusyError, RuntimeEventLogCorruptionError,
                        SessionEventLog, _active_uptime_seconds)
from .versions import EVENT_SCHEMA_VERSION, PROJECTOR_VERSION


logger = logging.getLogger(__name__)


class _Publication(NamedTuple):
    signature: tuple[bool, int, int, int, int]
    snapshot: Dict[str, Any]
    persisted: bool


class SnapshotStore:
    """Rebuildable snapshot cache for faster refresh/debug reads."""

    # Serialized bytes are a proxy for retention, not an RSS limit. Walking
    # every Python object on each incremental publication defeats copy-on-write.
    _CACHE_FILE_BYTES = 64 * 1024 * 1024
    _CACHE_ENTRIES = 64
    _memory_cache: OrderedDict[str, _Publication] = OrderedDict()
    _memory_cache_lock = threading.Lock()
    _load_locks: Dict[str, threading.RLock] = {}
    _checkpoint_condition = threading.Condition(threading.Lock())
    _checkpoint_pending: Dict[str, tuple[Any, str, Dict[str, Any]]] = {}
    _checkpoint_active: set[str] = set()
    _checkpoint_cancelled: set[str] = set()
    _checkpoint_errors: Dict[str, str] = {}
    _checkpoint_workers_started = 0
    _disk_locks: Dict[str, threading.Lock] = {}
    _disk_locks_guard = threading.Lock()

    def __init__(self, root: str | Path, path_resolver: Optional[Callable[[str], str | Path]] = None):
        self.root = Path(root)
        self._path_resolver = path_resolver

    def path(self, session_id: str) -> Path:
        safe_id = self._safe_id(session_id)
        if self._path_resolver is not None:
            return Path(self._path_resolver(safe_id)) / "snapshots" / "latest.json"
        return self.root / safe_id / "snapshots" / "latest.json"

    def read(self, session_id: str) -> Dict[str, Any]:
        return copy.deepcopy(self._read_published(session_id))

    @classmethod
    def _publish_locked(cls, key: str, entry: _Publication, *, settled: bool = False) -> bool:
        """Trim persisted entries and signal pressure at a run boundary."""
        cache = cls._memory_cache
        cache[key] = entry
        cache.move_to_end(key)
        if not entry.persisted:
            if not settled:
                return False  # Ordinary append stays O(1).
            # Only ask for a checkpoint of the session that just settled.
            return (len(cache) > cls._CACHE_ENTRIES
                    or sum(item.signature[2] for item in cache.values()) > cls._CACHE_FILE_BYTES)
        # A dirty entry can be many events ahead of disk even with no queued
        # checkpoint. Only a successful write of that exact object unpins it.
        # Count only reclaimable bytes here. Pinned work must not disable the
        # read cache and force repeated JSON parsing on every other session.
        if entry.signature[2] > cls._CACHE_FILE_BYTES:
            # One outlier must not evict every other session before itself.
            del cache[key]
            return False
        clean = [k for k, item in cache.items() if item.persisted]
        size = sum(cache[k].signature[2] for k in clean)
        for index, old_key in enumerate(clean):
            if size <= cls._CACHE_FILE_BYTES and len(clean) - index <= cls._CACHE_ENTRIES:
                break
            size -= cache.pop(old_key).signature[2]
        return False

    def _read_published(self, session_id: str) -> Dict[str, Any]:
        """Return the immutable, process-published snapshot object.

        Runtime projector updates are copy-on-write, so internal readers that
        only project data out of a snapshot can avoid deep-copying several
        duplicated message arrays. Public callers continue to use ``read``.
        """
        path = self.path(session_id)
        key = self._cache_key(path)
        with self._memory_cache_lock:
            lock = self._load_locks.setdefault(key, threading.RLock())
        # Multiple panels and recovery may cold-read the same large snapshot.
        # Wait without holding the cache guard, then recheck the publication.
        # Writers never acquire this lock, so a read cannot delay fact commits.
        with lock:
            return self._load_published(session_id)

    def _load_published(self, session_id: str) -> Dict[str, Any]:
        path = self.path(session_id)
        key = self._cache_key(path)
        while True:
            signature = self._file_signature(path)
            with self._memory_cache_lock:
                cached = self._memory_cache.get(key)
                if cached and cached.signature == signature:
                    self._memory_cache.move_to_end(key)
                    return cached.snapshot
            if not signature[0]:
                return {}
            try:
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except Exception:
                return {}
            if not isinstance(data, dict):
                return {}
            # A slow read can outlive both an atomic replace and eviction of
            # the newer publication. Retry if the file changed under us.
            after = self._file_signature(path)
            with self._checkpoint_condition, self._memory_cache_lock:
                if key in self._checkpoint_cancelled:
                    return {}
                current = self._memory_cache.get(key)
                if current and current is not cached:
                    return current.snapshot
                if after != signature:
                    continue
                if (current and not current.persisted
                        and self._snapshot_seq(current.snapshot) >= self._snapshot_seq(data)):
                    self._publish_locked(key, current._replace(signature=signature))
                    return current.snapshot
                self._publish_locked(key, _Publication(signature, data, True))
                return data

    def read_for_update(self, session_id: str) -> Dict[str, Any]:
        """Return the published cache object for projector copy-on-write use."""
        path = self.path(session_id)
        signature = self._file_signature(path)
        key = self._cache_key(path)
        with self._memory_cache_lock:
            cached = self._memory_cache.get(key)
            if cached and cached.signature == signature:
                self._memory_cache.move_to_end(key)
                return cached.snapshot
        loaded = self._read_published(session_id)
        with self._memory_cache_lock:
            cached = self._memory_cache.get(key)
            return cached.snapshot if cached else loaded

    def write(self, session_id: str, snapshot: Dict[str, Any]) -> None:
        path = self.path(session_id)
        key = self._cache_key(path)
        self._discard_pending_checkpoint(key, at_or_before_seq=self._snapshot_seq(snapshot))
        with self._memory_cache_lock:
            prior = self._memory_cache.get(key)
        with self._disk_lock_for(key):
            with self._cross_process_checkpoint_lock(path, timeout_seconds=None):
                if self._checkpoint_is_cancelled(key):
                    return
                self._write_file(path, snapshot)
                self._publish_written(key, path, snapshot, prior=prior)

    def _publish_written(self, key, path, snapshot, *, prior=None) -> None:
        """Keep the disk lock through publication. An explicit repair can
        rewind its prior generation, never a concurrent deferred append.
        """
        signature = self._file_signature(path)
        with self._checkpoint_condition, self._memory_cache_lock:
            if key in self._checkpoint_cancelled:
                return
            current = self._memory_cache.get(key)
            if (current and not current.persisted and current is not prior
                    and current.snapshot is not snapshot
                    and self._snapshot_seq(current.snapshot) >= self._snapshot_seq(snapshot)):
                self._publish_locked(key, current._replace(signature=signature))
            else:
                self._publish_locked(key, _Publication(signature, snapshot, signature[0]))

    def _write_file(self, path: Path, snapshot: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Keep the temporary basename shorter than ``latest.json``.  Nested
        # subagent paths can already be close to the Win32 path-length limit;
        # including pid/thread/full UUID here made otherwise valid snapshots
        # fail before the atomic replace.  Three random bytes are sufficient for
        # per-directory collision resistance and ``x`` preserves exclusivity.
        tmp = path.with_name(f".s-{uuid.uuid4().hex[:6]}")
        try:
            from json_encoding import encode_plain_json

            encoded = encode_plain_json(snapshot)
            open_kwargs = {"mode": "xb"} if encoded is not None else {"mode": "x", "encoding": "utf-8"}
            with tmp.open(**open_kwargs) as fh:
                # Snapshots are machine-owned, rebuildable caches. Compact JSON
                # materially reduces hot-path serialization and atomic-replace I/O
                # for large sessions without changing their semantics.
                if encoded is not None:
                    fh.write(encoded)
                else:
                    json.dump(snapshot, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            # Windows can transiently reject replacement while another thread
            # or an indexer has the destination open without delete sharing.
            # The event log remains authoritative, so retry this narrow,
            # recoverable sharing race before surfacing the write failure.
            for attempt in range(7):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt >= 6:
                        raise
                    time.sleep(0.005 * (2 ** attempt))
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @local_timed("snapshot_publish")
    def write_checkpointed(self, session_id: str, snapshot: Dict[str, Any], *, settled: bool = False) -> bool:
        """Publish in memory and schedule rebuildable disk checkpoints.

        ``events.jsonl`` remains authoritative. Publish when a batch crosses
        a checkpoint interval, even when it skips an exact multiple. Queued
        and failed writes can still require longer replay after restart.
        """
        with local_step("snapshot_publish_path", min_ms=5):
            path = self.path(session_id)
            key = self._cache_key(path)
        with local_step("snapshot_file_signature", min_ms=5):
            signature = self._file_signature(path)
        with local_step("snapshot_memory_publish", min_ms=5):
            with self._checkpoint_condition, self._memory_cache_lock:
                if key in self._checkpoint_cancelled:
                    return False
                previous = self._memory_cache.get(key)
                previous_seq = self._snapshot_seq(previous.snapshot) if previous else None
                pressure = self._publish_locked(key, _Publication(signature, snapshot, False), settled=settled)
                checkpoint_in_flight = key in self._checkpoint_active or key in self._checkpoint_pending
        interval = max(1, int(os.getenv("RUNTIME_V2_SNAPSHOT_CHECKPOINT_EVENTS", "32")))
        last_seq = max(0, int(snapshot.get("last_seq") or 0))
        async_enabled = str(
            os.getenv("RUNTIME_V2_ASYNC_SNAPSHOT_CHECKPOINTS", "true")
        ).strip().lower() not in {"0", "false", "no", "off"}
        with local_step("snapshot_due_check", min_ms=5):
            checkpoint_due = (
                (not signature[0] and not checkpoint_in_flight)
                or last_seq <= 1
                or last_seq % interval == 0
                or (previous_seq is not None and previous_seq // interval < last_seq // interval)
                or pressure
            )
        if checkpoint_due and async_enabled:
            with local_step("snapshot_schedule", min_ms=5):
                self._schedule_checkpoint(session_id, snapshot)
            # Fast checkpoints normally finish within a few milliseconds. A
            # short grace avoids leaving open temp files behind when a request
            # immediately deletes a session, while a slow or wedged fsync is
            # still detached from the ReAct path after this bounded wait.
            try:
                grace_ms = max(
                    0.0,
                    float(os.getenv("RUNTIME_V2_SNAPSHOT_INLINE_GRACE_MS", "10")),
                )
            except (TypeError, ValueError):
                grace_ms = 10.0
            if grace_ms:
                with local_step("snapshot_inline_wait", min_ms=5):
                    self.wait_for_checkpoint(session_id, timeout_seconds=grace_ms / 1000.0)
            return True
        if checkpoint_due:
            self.write(session_id, snapshot)
            return True
        return False

    def wait_for_checkpoint(self, session_id: str, timeout_seconds: float = 5.0) -> bool:
        """Wait for this session's deferred checkpoint without waiting forever."""
        key = self._cache_key(self.path(session_id))
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        with self._checkpoint_condition:
            while key in self._checkpoint_active or key in self._checkpoint_pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._checkpoint_condition.wait(timeout=remaining)
        return True

    def _schedule_checkpoint(self, session_id: str, snapshot: Dict[str, Any]) -> None:
        path = self.path(session_id)
        key = self._cache_key(path)
        with self._checkpoint_condition:
            if key in self._checkpoint_cancelled:
                return
            pending = self._checkpoint_pending.get(key)
            if pending is None or self._snapshot_seq(snapshot) >= self._snapshot_seq(pending[2]):
                self._checkpoint_pending[key] = (self, str(session_id), snapshot)
            self._ensure_checkpoint_workers_locked()
            self._checkpoint_condition.notify_all()

    @classmethod
    def start_checkpoint_workers(cls) -> int:
        """Initialize bounded workers before requests, without creating files."""
        with cls._checkpoint_condition:
            cls._ensure_checkpoint_workers_locked()
            return cls._checkpoint_workers_started

    @classmethod
    def _ensure_checkpoint_workers_locked(cls) -> None:
        try:
            worker_limit = max(
                1,
                min(8, int(os.getenv("RUNTIME_V2_SNAPSHOT_WORKERS", "2"))),
            )
        except (TypeError, ValueError):
            worker_limit = 2
        while cls._checkpoint_workers_started < worker_limit:
            worker_index = cls._checkpoint_workers_started + 1
            worker = threading.Thread(
                target=cls._checkpoint_worker,
                name=f"runtime-v2-snapshot-{worker_index}",
                daemon=True,
            )
            cls._checkpoint_workers_started += 1
            try:
                worker.start()
            except Exception:
                cls._checkpoint_workers_started -= 1
                logger.warning(
                    "runtime_v2_snapshot_worker_start_failed worker=%s",
                    worker_index,
                    exc_info=True,
                )
                return

    @classmethod
    def _checkpoint_worker(cls) -> None:
        while True:
            with cls._checkpoint_condition:
                key = ""
                item = None
                while item is None:
                    for candidate in list(cls._checkpoint_pending):
                        if candidate in cls._checkpoint_active:
                            continue
                        key = candidate
                        item = cls._checkpoint_pending.pop(candidate)
                        cls._checkpoint_active.add(candidate)
                        break
                    if item is None:
                        cls._checkpoint_condition.wait()
            store, session_id, snapshot = item
            started = time.perf_counter()
            try:
                if not cls._checkpoint_is_cancelled(key):
                    store._write_background_checkpoint_with_retry(session_id, snapshot)
                    with cls._checkpoint_condition:
                        cls._checkpoint_errors.pop(key, None)
                    logger.info(
                        "runtime_v2_snapshot_checkpoint session=%s seq=%s ms=%s",
                        session_id,
                        cls._snapshot_seq(snapshot),
                        int((time.perf_counter() - started) * 1000),
                    )
            except Exception as exc:
                with cls._checkpoint_condition:
                    cls._checkpoint_errors[key] = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "runtime_v2_snapshot_checkpoint_failed session=%s seq=%s",
                    session_id,
                    cls._snapshot_seq(snapshot),
                    exc_info=True,
                )
            finally:
                # An idle worker otherwise pins its last snapshot and resolver
                # indefinitely, even after eviction or session deletion.
                del item, store, snapshot
                with cls._checkpoint_condition:
                    cls._checkpoint_active.discard(key)
                    cls._checkpoint_condition.notify_all()

    def _write_background_checkpoint_with_retry(
        self,
        session_id: str,
        snapshot: Dict[str, Any],
    ) -> None:
        for attempt in range(3):
            try:
                self._write_background_checkpoint(session_id, snapshot)
                return
            except RuntimeEventLogBusyError:
                raise
            except OSError:
                if attempt >= 2:
                    raise
                time.sleep(0.025 * (attempt + 1))

    def _write_background_checkpoint(self, session_id: str, snapshot: Dict[str, Any]) -> None:
        path = self.path(session_id)
        key = self._cache_key(path)
        try:
            lock_timeout = max(
                0.1,
                float(os.getenv("RUNTIME_V2_SNAPSHOT_LOCK_TIMEOUT_SECONDS", "30")),
            )
        except (TypeError, ValueError):
            lock_timeout = 30.0
        with self._disk_lock_for(key):
            with self._cross_process_checkpoint_lock(
                path,
                timeout_seconds=lock_timeout,
            ):
                if self._checkpoint_is_cancelled(key):
                    return
                disk_seq = self._read_disk_snapshot_seq(path)
                candidate_seq = self._snapshot_seq(snapshot)
                if not self._candidate_matches_event_log(path, snapshot):
                    with self._memory_cache_lock:
                        current = self._memory_cache.get(key)
                        if current and current.snapshot is snapshot:
                            self._memory_cache.pop(key, None)
                    return
                if disk_seq > candidate_seq:
                    with self._memory_cache_lock:
                        current = self._memory_cache.get(key)
                        if not current or self._snapshot_seq(current.snapshot) < disk_seq:
                            self._memory_cache.pop(key, None)
                    return
                self._write_file(path, snapshot)
                self._publish_written(key, path, snapshot)

    def cancel_checkpoint(self, session_id: str, timeout_seconds: float = 0.5) -> bool:
        """Cancel queued work and wait briefly for an active file handle to close."""
        path = self.path(session_id)
        key = self._cache_key(path)
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        quiesced = True
        with self._checkpoint_condition:
            self._checkpoint_cancelled.add(key)
            self._checkpoint_pending.pop(key, None)
            self._checkpoint_errors.pop(key, None)
            while key in self._checkpoint_active:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    quiesced = False
                    break
                self._checkpoint_condition.wait(timeout=remaining)
        # A synchronous repair may already be writing under the same disk
        # lock. Drain it within the original deadline, outside the condition.
        if quiesced:
            lock = self._disk_lock_for(key)
            quiesced = lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
            if quiesced:
                lock.release()
        with self._memory_cache_lock:
            self._memory_cache.pop(key, None)
        return quiesced

    def checkpoint_status(self, session_id: str) -> Dict[str, Any]:
        """Expose bounded-worker health for diagnostics and tests."""
        key = self._cache_key(self.path(session_id))
        with self._checkpoint_condition:
            return {
                "pending": key in self._checkpoint_pending,
                "active": key in self._checkpoint_active,
                "cancelled": key in self._checkpoint_cancelled,
                "last_error": self._checkpoint_errors.get(key, ""),
                "workers": int(self._checkpoint_workers_started),
            }

    @classmethod
    def _checkpoint_is_cancelled(cls, key: str) -> bool:
        with cls._checkpoint_condition:
            return key in cls._checkpoint_cancelled

    @contextmanager
    def _cross_process_checkpoint_lock(
        self,
        path: Path,
        *,
        timeout_seconds: Optional[float],
    ):
        lock_root = Path(tempfile.gettempdir()) / "sugaragent-runtime-v2-snapshot-locks"
        lock_root.mkdir(parents=True, exist_ok=True)
        lock_key = self._cache_key(path)
        lock_name = hashlib.sha256(lock_key.encode("utf-8", errors="replace")).hexdigest()[:32]
        lock_path = lock_root / f"{lock_name}.lock"
        timeout = (
            None
            if timeout_seconds is None or float(timeout_seconds) <= 0
            else float(timeout_seconds)
        )
        started = _active_uptime_seconds()
        deadline = None if timeout is None else started + timeout
        with lock_path.open("a+b") as fh:
            SessionEventLog._lock_file(
                fh,
                session_id=f"snapshot:{path.parent.parent.name}",
                deadline=deadline,
                timeout_seconds=timeout,
                started=started,
            )
            try:
                yield
            finally:
                SessionEventLog._unlock_file(fh)

    @staticmethod
    def _read_disk_snapshot_seq(path: Path) -> int:
        if not path.is_file():
            return 0
        try:
            from json_encoding import _orjson

            raw = path.read_bytes()
            if _orjson is not None:
                try:
                    fast_data = _orjson.loads(raw)
                    value = fast_data.get("last_seq") if isinstance(fast_data, dict) else None
                    if type(value) is int:
                        return max(0, value)
                except (TypeError, ValueError):
                    pass
            # Preserve legacy parsing/coercion for oversized integers, special
            # values or a missing optional decoder. No seq cache can hide edits.
            data = json.loads(raw.decode("utf-8"))
            return SnapshotStore._snapshot_seq(data if isinstance(data, dict) else {})
        except Exception:
            return 0

    @staticmethod
    def _candidate_matches_event_log(path: Path, snapshot: Dict[str, Any]) -> bool:
        candidate_signature = snapshot.get("_event_log") if isinstance(snapshot, dict) else None
        if not isinstance(candidate_signature, dict):
            return True
        event_path = path.parent.parent / "events.jsonl"
        try:
            current = event_path.stat()
        except OSError:
            return SnapshotStore._snapshot_seq(snapshot) == 0
        identity = candidate_signature.get("identity")
        if identity and identity != [int(current.st_dev), int(current.st_ino)]:
            return False
        candidate_size = int(candidate_signature.get("size") or -1)
        candidate_mtime = int(candidate_signature.get("mtime_ns") or -1)
        if int(current.st_size) < candidate_size:
            return False
        if int(current.st_size) == candidate_size:
            return int(current.st_mtime_ns) == candidate_mtime
        return True

    @classmethod
    def _discard_pending_checkpoint(cls, key: str, *, at_or_before_seq: int) -> None:
        with cls._checkpoint_condition:
            pending = cls._checkpoint_pending.get(key)
            if pending is not None and cls._snapshot_seq(pending[2]) <= int(at_or_before_seq):
                cls._checkpoint_pending.pop(key, None)
            cls._checkpoint_condition.notify_all()

    @classmethod
    def _disk_lock_for(cls, key: str) -> threading.Lock:
        with cls._disk_locks_guard:
            lock = cls._disk_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                cls._disk_locks[key] = lock
            return lock

    @staticmethod
    def _snapshot_seq(snapshot: Dict[str, Any]) -> int:
        try:
            return max(0, int((snapshot or {}).get("last_seq") or 0))
        except (TypeError, ValueError, AttributeError):
            return 0

    def stamp_event_log(self, session_id: str, snapshot: Dict[str, Any], event_path: Path) -> Dict[str, Any]:
        """Attach an O(1) freshness signature to a rebuildable snapshot."""
        snapshot["_projection"] = {
            "event_schema_version": EVENT_SCHEMA_VERSION,
            "projector_version": PROJECTOR_VERSION,
        }
        snapshot["projector_version"] = PROJECTOR_VERSION
        try:
            stat = event_path.stat()
            snapshot["_event_log"] = {
                "size": int(stat.st_size),
                "mtime_ns": int(stat.st_mtime_ns),
                "identity": [int(stat.st_dev), int(stat.st_ino)],
            }
        except OSError:
            snapshot.pop("_event_log", None)
        return snapshot

    def project_after_append(self, session_id: str, snapshot: dict, event_log, projector, through_seq: int) -> dict:
        """Catch up an append under its session transaction, including journal facts.

        Execution updates append independently between visible commits. A gap
        means replaying that suffix, not rebuilding every older message/token.
        """
        last_seq = self._snapshot_seq(snapshot)
        if self._projection_version_matches(snapshot) and 0 < last_seq < int(through_seq):
            # A stamped snapshot already knows its complete-fact byte boundary.
            # Read that suffix directly instead of reopening the sparse index,
            # validating an anchor and parsing the preceding stride again.
            # Older snapshots and inconsistent cursors retain the indexed path.
            with local_step("snapshot_suffix_read"):
                pending = self._read_stamped_suffix(session_id, snapshot, event_log, through_seq)
            if pending is None:
                pending = event_log.read_after_seq(session_id, last_seq)
            if (
                pending
                and int(pending[-1].seq) == int(through_seq)
                and all(int(event.seq) == last_seq + index for index, event in enumerate(pending, 1))
            ):
                for event in pending:
                    snapshot = projector.project_incremental(snapshot, event)
                return snapshot
        return projector.project(event_log.read_all(session_id))

    def _read_stamped_suffix(self, session_id, snapshot, event_log, through_seq):
        source = snapshot.get("_event_log") or {}
        if not isinstance(source, dict):
            return None
        identity, offset = source.get("identity"), source.get("size")
        if not (isinstance(identity, list) and len(identity) == 2 and identity[1]
                and type(offset) is int and offset > 0):
            return None
        path = event_log.event_path(session_id)
        stat = path.stat()
        if identity != [int(stat.st_dev), int(stat.st_ino)] or offset >= stat.st_size:
            return []  # Known replacement/truncation requires a full projection.
        metadata = {"byte_offset": offset}
        try:
            receipt = event_log.recent_owned_append(session_id, source, stat)
            if receipt is not None:
                from .attachment_migration import event_from_record
                pending = [event_from_record(json.loads(line.decode("utf8")))
                           for line in receipt["encoded"].splitlines()]
                metadata.update(identity=identity, byte_offset=stat.st_size)
            else:
                pending = list(event_log.iter_from_offset(
                    session_id, offset, end_offset=stat.st_size,
                    read_metadata=metadata, buffer_suffix=True))
        except (RuntimeEventLogCorruptionError, ValueError):
            # The derivative cursor itself may be stale/corrupt. The original
            # indexed read still diagnoses corruption of the actual facts.
            return None
        last_seq = self._snapshot_seq(snapshot)
        if (metadata.get("identity") != identity
                or metadata.get("byte_offset") != stat.st_size
                or not pending or int(pending[-1].seq) != int(through_seq)
                or any(int(event.seq) != last_seq + index
                       for index, event in enumerate(pending, 1))):
            return None
        return pending

    def read_consistent(self, session_id: str, event_log=None, projector=None) -> Dict[str, Any]:
        """Read the fast cache, rebuilding only when its log signature is stale.

        The normal path performs one snapshot read and one stat. Full replay is
        reserved for crash recovery, old snapshots without signatures, or
        external log edits.
        """
        return copy.deepcopy(
            self.read_consistent_view(session_id, event_log=event_log, projector=projector)
        )

    def read_consistent_view(self, session_id: str, event_log=None, projector=None) -> Dict[str, Any]:
        """Return a read-only view of the current consistent projection.

        Callers must never mutate the returned mapping or nested values. This
        hot path relies on the projectors' copy-on-write publication contract.
        """
        if event_log is None or projector is None:
            from .event_log import SessionEventLog
            from .projector import RuntimeProjector
            event_log = event_log or SessionEventLog(self.root, path_resolver=self._path_resolver)
            projector = projector or RuntimeProjector()
        snapshot = self._read_published(session_id)
        if self._signature_matches(snapshot, event_log.event_path(session_id)):
            return snapshot
        if self._checkpoint_is_cancelled(self._cache_key(self.path(session_id))):
            return {}
        with event_log.session_transaction(session_id):
            snapshot = self._read_published(session_id)
            if self._signature_matches(snapshot, event_log.event_path(session_id)):
                return snapshot
            if self._projection_version_matches(snapshot):
                through = max(0, event_log.next_seq(session_id) - 1)
                rebuilt = self.project_after_append(
                    session_id, snapshot, event_log, projector, through)
                self.stamp_event_log(
                    session_id, rebuilt, event_log.event_path(session_id)
                )
                # Facts are already committed. Publish the COW view now and
                # use the same bounded checkpoint path as live appends, rather
                # than encoding/fsyncing a full snapshot under the fact lock
                # for every reader that catches up a few stream updates.
                self.write_checkpointed(session_id, rebuilt)
                return rebuilt
            rebuilt = projector.project(event_log.read_all(session_id))
            self.stamp_event_log(session_id, rebuilt, event_log.event_path(session_id))
            self.write(session_id, rebuilt)
            return rebuilt

    @staticmethod
    def _signature_matches(snapshot: Dict[str, Any], event_path: Path) -> bool:
        if not isinstance(snapshot, dict) or not snapshot:
            return not event_path.exists()
        signature = snapshot.get("_event_log")
        if not isinstance(signature, dict):
            return False
        if not SnapshotStore._projection_version_matches(snapshot):
            return False
        try:
            stat = event_path.stat()
        except OSError:
            return int(snapshot.get("last_seq") or 0) == 0
        identity = signature.get("identity")
        return (
            (not identity or identity == [int(stat.st_dev), int(stat.st_ino)])
            and int(signature.get("size") or -1) == int(stat.st_size)
            and int(signature.get("mtime_ns") or -1) == int(stat.st_mtime_ns)
        )

    @staticmethod
    def _projection_version_matches(snapshot: Dict[str, Any]) -> bool:
        if not isinstance(snapshot, dict) or not snapshot:
            return False
        projection = snapshot.get("_projection")
        if not isinstance(projection, dict):
            return False
        return (
            int(projection.get("event_schema_version") or 0) == EVENT_SCHEMA_VERSION
            and int(projection.get("projector_version") or 0) == PROJECTOR_VERSION
        )

    @staticmethod
    def _safe_id(session_id: str) -> str:
        safe = str(session_id or "").strip()
        if not safe or any(part in safe for part in ("/", "\\", "..")):
            raise ValueError("invalid session_id")
        return safe

    @staticmethod
    def _file_signature(path: Path) -> tuple[bool, int, int, int, int]:
        try:
            stat = path.stat()
            return True, int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_dev), int(stat.st_ino)
        except OSError:
            return False, 0, 0, 0, 0

    @staticmethod
    def _cache_key(path: Path) -> str:
        # ``Path.resolve`` can switch between a long and 8.3 path spelling on
        # Windows when a path changes from nonexistent to existent. A lexical
        # absolute key remains stable across the background file creation.
        return os.path.normcase(os.path.abspath(str(path)))
