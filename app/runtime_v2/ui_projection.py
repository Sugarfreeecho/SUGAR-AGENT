from __future__ import annotations

import os
import json
import logging
import threading
import uuid
import time
from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .event_log import SessionEventLog
from .event_schema import RuntimeEvent
from .versions import UI_PROJECTION_INDEX_VERSION, UI_ROW_PROJECTION_VERSION
from .derived_cache import estimate_bytes, file_identity, seal_source, source_boundary, source_matches
from .ui_row_store import UiRowStore
from .blob_store import BlobStore
from .mirror import RuntimeMirror

logger = logging.getLogger(__name__)

_UI_HISTORY_EDITS = frozenset({
    "runtime_snapshot_compacted", "legacy_truncate_observed", "visible_range_changed",
    "message_deleted", "message_rewritten",
})


class RuntimeUiProjection:
    """Project Runtime V2 events into the legacy UI event shape.

    This lets the existing frontend switch read paths before the visual
    renderer is rewritten to consume native Runtime V2 events.
    """

    _cache_lock = threading.Lock()
    _events_cache: Dict[str, tuple[tuple[int, int, int, int], List[dict]]] = {}
    _events_cache_order: List[str] = []
    _events_cache_max = 64
    _recent_page_cache: Dict[tuple[str, tuple[bool, int, int], int, int], dict] = {}
    _recent_page_cache_order: List[tuple[str, tuple[bool, int, int], int, int]] = []
    _index_locks: Dict[str, threading.RLock] = {}
    _index_cache: Dict[str, dict] = {}
    _title_prefixes: Dict[Path, tuple[dict, str]] = {}
    _index_cache_sizes: Dict[str, int] = {}
    _events_cache_sizes: Dict[str, int] = {}
    _recent_page_cache_sizes: Dict[tuple, int] = {}
    _checkpoint_condition = threading.Condition()
    _checkpoint_pending: Dict[str, tuple] = {}
    _checkpoint_active: set[str] = set()
    _checkpoint_last: Dict[str, float] = {}
    _checkpoint_started = False
    _ASYNC_INDEX_MIN_BYTES = 8 * 1024 * 1024
    _INDEX_CHECKPOINT_SECONDS = 10.0

    def __init__(self, sessions_dir: str | Path, path_resolver: Optional[Callable[[str], str | Path]] = None):
        self.sessions_dir = Path(sessions_dir)
        self._path_resolver = path_resolver
        self.event_log = SessionEventLog(self.sessions_dir, path_resolver=path_resolver)

    @staticmethod
    def _int_or_none(value: Any) -> Optional[int]:
        try:
            if value is None:
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _react_process_sort_key(cls, event: dict, original_index: int) -> Optional[tuple[int, int, int, int]]:
        """Return the logical ReAct display order for one process row.

        Early tool execution made some legacy logs durable in completion order
        (tool, then LLM text).  Display order is a protocol invariant instead:
        reasoning, response, then tools in model call order for each iteration.
        """
        event_type = str((event or {}).get("type") or "")
        phase = {
            "llm_reasoning": 0,
            "llm_response": 1,
            "tool_call": 2,
            "tool_result": 2,
        }.get(event_type)
        react_iter = cls._int_or_none((event or {}).get("react_iter"))
        if phase is None or react_iter is None:
            return None
        tool_index = cls._int_or_none((event or {}).get("tool_call_index"))
        # A missing tool index keeps its original stable position.  Indexed
        # tools sort first by the model-provided order, never completion time.
        tool_order = tool_index if phase == 2 and tool_index is not None else original_index
        return int(react_iter), int(phase), int(tool_order), int(original_index)

    @staticmethod
    def _is_react_order_boundary(event: dict) -> bool:
        event_type = str((event or {}).get("type") or "")
        if event_type in {
            "user", "final", "interaction_requested", "interaction_resolved",
            "approval_requested", "approval_resolved",
        }:
            return True
        return bool(
            event_type == "user_steer"
            and str((event or {}).get("steer_mode") or "").strip().lower() == "interrupt"
        )

    @classmethod
    def _normalize_react_process_order(cls, events: List[dict]) -> List[dict]:
        """Stably repair legacy completion-order rows without moving UI chrome.

        Only ReAct process slots are exchanged. Status, metrics, extensions and user
        rows retain their exact positions, and user/final/interrupt boundaries
        prevent equal ``react_iter`` values from different runs being mixed.
        """
        if len(events) < 2:
            return events
        groups: Dict[int, List[tuple[int, dict, tuple[int, int, int, int]]]] = {}
        scope = 0
        previous_run_id = ""
        for index, event in enumerate(events):
            if cls._is_react_order_boundary(event):
                scope += 1
                previous_run_id = ""
            key = cls._react_process_sort_key(event, index)
            if key is not None:
                run_id = str((event or {}).get("run_id") or "")
                if run_id and run_id != previous_run_id and groups.get(scope):
                    scope += 1
                groups.setdefault(scope, []).append((index, event, key))
                if run_id:
                    previous_run_id = run_id
            if str((event or {}).get("type") or "") == "final":
                scope += 1
                previous_run_id = ""
        for entries in groups.values():
            if len(entries) < 2:
                continue
            ordered = sorted(entries, key=lambda item: item[2])
            for (target_index, _old, _old_key), (_source_index, source, _source_key) in zip(entries, ordered):
                events[target_index] = source
        return events

    @classmethod
    def _normalize_branch_process_groups(
        cls,
        events: List[dict],
        *,
        branch_remapped: bool = False,
        legacy_branch_seen: bool = False,
    ) -> List[dict]:
        """Repair stale source-session process_group_id values on legacy branches.

        Older branches copied projected UI events without remapping ``turn:<seq>``
        and ``after-final:<seq>`` from the source session's ``runtime_seq`` to the
        branch's local ``runtime_seq``.  New branches remap at write time and mark
        ``history_branch_created.process_groups_remapped = True``.
        """
        if branch_remapped or not events:
            return events
        origin_user_map: Dict[tuple[str, int], int] = {}
        origin_final_map: Dict[tuple[str, int], int] = {}
        local_user_seqs: set[int] = set()
        local_final_seqs: set[int] = set()
        for event in events:
            if not isinstance(event, dict):
                continue
            event_type = str(event.get("type") or "")
            local_seq = cls._int_or_none(event.get("runtime_seq"))
            if local_seq is None:
                continue
            origin_sid = str(event.get("branch_source_session_id") or "").strip()
            origin_seq = cls._int_or_none(event.get("branch_source_runtime_seq"))
            if event_type == "user":
                local_user_seqs.add(local_seq)
                if origin_sid and origin_seq is not None:
                    origin_user_map[(origin_sid, origin_seq)] = local_seq
            elif event_type == "final":
                local_final_seqs.add(local_seq)
                if origin_sid and origin_seq is not None:
                    origin_final_map[(origin_sid, origin_seq)] = local_seq
        if not origin_user_map and not origin_final_map:
            return events

        for index, event in enumerate(events):
            if not isinstance(event, dict):
                continue
            origin_sid = str(event.get("branch_source_session_id") or "").strip()
            if not origin_sid:
                continue
            local_seq = cls._int_or_none(event.get("runtime_seq"))
            new_pgid = None
            pgid = event.get("process_group_id")
            if isinstance(pgid, str):
                if pgid.startswith("turn:"):
                    ref_seq = cls._int_or_none(pgid[5:])
                    if ref_seq is not None:
                        mapped = origin_user_map.get((origin_sid, ref_seq))
                        if mapped is not None and mapped != ref_seq and (
                            legacy_branch_seen
                            or ref_seq not in local_user_seqs
                            or (local_seq is not None and ref_seq >= local_seq)
                        ):
                            new_pgid = f"turn:{mapped}"
                elif pgid.startswith("after-final:"):
                    ref_seq = cls._int_or_none(pgid[12:])
                    if ref_seq is not None:
                        mapped = origin_final_map.get((origin_sid, ref_seq))
                        if mapped is not None and mapped != ref_seq and (
                            legacy_branch_seen
                            or ref_seq not in local_final_seqs
                            or (local_seq is not None and ref_seq >= local_seq)
                        ):
                            new_pgid = f"after-final:{mapped}"
            new_turn_id = None
            raw_turn_id = event.get("turn_id")
            if (
                not isinstance(raw_turn_id, bool)
                and isinstance(raw_turn_id, (int, str))
                and str(raw_turn_id).isdigit()
            ):
                ref_turn = int(raw_turn_id)
                mapped_turn = origin_user_map.get((origin_sid, ref_turn))
                if mapped_turn is not None and mapped_turn != ref_turn and (
                    legacy_branch_seen
                    or ref_turn not in local_user_seqs
                    or (local_seq is not None and ref_turn >= local_seq)
                ):
                    new_turn_id = str(mapped_turn)
            new_exec_seq = None
            if new_pgid is not None and event.get("execution_runtime_seq") is not None and local_seq is not None:
                new_exec_seq = local_seq
            if new_pgid is not None or new_turn_id is not None or new_exec_seq is not None:
                updated = dict(event)
                if new_pgid is not None:
                    updated["process_group_id"] = new_pgid
                if new_turn_id is not None:
                    updated["turn_id"] = new_turn_id
                if new_exec_seq is not None:
                    updated["execution_runtime_seq"] = new_exec_seq
                events[index] = updated
        return events

    @staticmethod
    def _active_run_after_event(event: RuntimeEvent, active_run_id: str,
                                recovery_runs: Optional[set[str]] = None) -> str:
        if event.type == "run_started":
            run_id = str(event.run_id or "")
            if (recovery_runs is not None and run_id
                    and (event.payload or {}).get("continuation_source") == "recovery"):
                recovery_runs.add(run_id)
            return run_id
        if event.type in {"run_finished", "run_interrupted", "run_failed"}:
            if str(event.run_id or "") == active_run_id:
                return ""
        return active_run_id

    @staticmethod
    def _with_run_id(ui: Optional[dict], event: RuntimeEvent, active_run_id: str,
                     recovery_runs: Optional[set[str]] = None) -> Optional[dict]:
        if ui is None:
            return None
        run_id = str(ui.get("run_id") or event.run_id or active_run_id or "")
        recovery = recovery_runs is not None and run_id in recovery_runs
        if run_id and (not ui.get("run_id") or recovery):
            ui = dict(ui)
            ui["run_id"] = run_id
            if recovery:
                # Keep the boundary through compaction, which retains UI rows
                # but may discard the original run_started fact.
                ui["continuation_source"] = "recovery"
        return ui

    @classmethod
    def _normalize_before_history_op(cls, events: List[dict]) -> List[dict]:
        # Index-based history operations must observe the same logical order as
        # the frontend; normalizing only at the final return changes their target.
        return cls._normalize_react_process_order(events)

    @classmethod
    def _apply_history_op_to_projected_events(cls, events: List[dict], event: RuntimeEvent) -> List[dict]:
        payload = dict(event.payload or {})
        if event.type == "message_deleted":
            target = cls._int_or_none(payload.get("target_seq"))
            if target is None:
                return events
            return [
                item for item in events
                if cls._int_or_none((item or {}).get("runtime_seq")) != target
            ]
        if event.type == "message_rewritten":
            target = cls._int_or_none(payload.get("target_seq"))
            if target is None:
                return events
            out: List[dict] = []
            for item in events:
                row = dict(item or {})
                if cls._int_or_none(row.get("runtime_seq")) == target:
                    row["content"] = payload.get("content") or ""
                    row["rewritten"] = True
                    row["rewritten_by_seq"] = int(event.seq)
                out.append(row)
            return out
        return events

    @staticmethod
    def _apply_visible_range_to_projected_events(events: List[dict], payload: dict) -> List[dict]:
        if payload.get("to_ui_index") is not None:
            try:
                return events[:max(0, int(payload.get("to_ui_index")))]
            except (TypeError, ValueError):
                return events
        out = events
        from_seq = RuntimeUiProjection._int_or_none(payload.get("from_seq"))
        to_seq = RuntimeUiProjection._int_or_none(payload.get("to_seq"))
        if from_seq is not None:
            out = [event for event in out if int(event.get("runtime_seq") or 0) >= from_seq]
        if to_seq is not None:
            # Keep this exactly aligned with RuntimeProjector._seq_in_range.
            out = [event for event in out if int(event.get("runtime_seq") or 0) <= to_seq]
        return out

    def ensure_backfilled_from_legacy(self, session_id: str, legacy_events: Iterable[dict]) -> int:
        if self.event_log.event_path(session_id).exists() and self._has_ui_projectable_events(session_id):
            return 0
        mirror = RuntimeMirror(self.sessions_dir, path_resolver=self._path_resolver)
        count = len(mirror.mirror_ui_events_batch(session_id, legacy_events or []))
        if count:
            self.invalidate_cache(session_id)
        return count

    def replace_from_legacy(self, session_id: str, legacy_events: Iterable[dict], reason: str = "legacy_ui_backfill_replace") -> int:
        mirror = RuntimeMirror(self.sessions_dir, path_resolver=self._path_resolver)
        mirror.append(session_id, "legacy_truncate_observed", {
            "before_index": 0,
            "old_event_count": len(self.read_ui_events(session_id)),
            "new_event_count": 0,
            "reason": reason,
        })
        count = len(mirror.mirror_ui_events_batch(session_id, legacy_events or []))
        self.invalidate_cache(session_id)
        return count

    def replace_from_ui_events(self, session_id: str, ui_events: Iterable[dict], reason: str = "runtime_v2_ui_restore_replace") -> int:
        """Replace visible V2 history from UI-shaped events without reading or writing legacy files."""
        from .history_ops import RuntimeHistoryOps

        RuntimeHistoryOps(
            self.sessions_dir,
            path_resolver=self._path_resolver,
        ).truncate_ui_history(session_id, 0, reason=reason)
        mirror = RuntimeMirror(self.sessions_dir, path_resolver=self._path_resolver)
        count = len(mirror.mirror_ui_events_batch(session_id, ui_events or []))
        self.invalidate_cache(session_id)
        return count

    def sync_from_legacy_if_needed(self, session_id: str, legacy_loader: Callable[[], Iterable[dict]]) -> dict:
        legacy = [event for event in list(legacy_loader() or []) if isinstance(event, dict)]
        projected = self._projected_ui_events_cached(session_id)
        if not legacy:
            return {"checked": True, "action": "none", "legacy_count": 0, "projected_count": len(projected)}
        if not projected:
            wrote = self.ensure_backfilled_from_legacy(session_id, legacy)
            return {"checked": True, "action": "backfill", "legacy_count": len(legacy), "projected_count": 0, "written": wrote}
        if self._events_equal(projected, legacy):
            return {
                "checked": True,
                "action": "none",
                "legacy_count": len(legacy),
                "projected_count": len(projected),
                "written": 0,
            }
        if self._events_prefix_match(legacy, projected):
            return {
                "checked": True,
                "action": "v2_ahead",
                "legacy_count": len(legacy),
                "projected_count": len(projected),
                "written": 0,
            }
        if self._events_prefix_match(projected, legacy):
            # Both histories agree up to the current V2 boundary.  Appending the
            # missing legacy tail is deterministic and preserves every existing
            # Runtime V2 sequence id; a true fork still falls through to
            # ``mismatch`` and is never overwritten automatically.
            mirror = RuntimeMirror(self.sessions_dir, path_resolver=self._path_resolver)
            written = len(
                mirror.mirror_ui_events_batch(session_id, legacy[len(projected):])
            )
            self.invalidate_cache(session_id)
            return {
                "checked": True,
                "action": "legacy_tail_backfill",
                "legacy_count": len(legacy),
                "projected_count": len(projected),
                "written": written,
            }
        return {
            "checked": True,
            "action": "mismatch",
            "legacy_count": len(legacy),
            "projected_count": len(projected),
            "written": 0,
        }

    def read_ui_events(self, session_id: str, legacy_loader: Optional[Callable[[], Iterable[dict]]] = None) -> List[dict]:
        projected = self._projected_ui_events_cached(session_id)
        if legacy_loader is not None:
            legacy = [event for event in list(legacy_loader() or []) if isinstance(event, dict)]
            if legacy and not projected:
                self.ensure_backfilled_from_legacy(session_id, legacy)
                projected = self._projected_ui_events_cached(session_id)
        return projected

    def read_ui_events_fast(self, session_id: str) -> List[dict]:
        return self._projected_ui_events_cached(session_id)

    @staticmethod
    def _title_user_prefix(rows: Iterable[dict]) -> Optional[str]:
        # Only an ordinary user/human row is stable across future appends.
        # An earlier steer alone may be superseded by the first ordinary user.
        for row in rows:
            if str(row.get("type") or "").strip() not in {"user", "human"}:
                continue
            if row.get("content_ref"):
                return None  # A blob may change independently of the log.
            text = str(row.get("content") or "").strip()
            if text:
                return text[:100]
        return ""

    @classmethod
    def _remember_title_prefix(cls, path: Path, source: dict, prefix: Optional[str]) -> None:
        if not prefix or source["offset"] != source["size"]:
            return
        with cls._cache_lock:
            cls._title_prefixes.pop(path, None)
            cls._title_prefixes[path] = (source, prefix)
            if len(cls._title_prefixes) > 256:
                cls._title_prefixes.pop(next(iter(cls._title_prefixes)))

    def read_title_user_prefix(self, session_id: str) -> Optional[str]:
        """Prove a title mismatch without hydrating or copying the UI history.

        Reuse the same append boundary as the UI index. On a cold log stream
        just once. Edits require the normal ordered projection, which seeds
        the next check. Missing or incomplete evidence always falls back.
        """
        path = self.event_log.event_path(session_id)
        with self._cache_lock:
            cached = self._title_prefixes.get(path)
        if not cached:
            # Session summaries may already have validated a persisted index
            # after restart. Read one exact row, never the lossy turn preview.
            index_path = self._ui_index_path(session_id)
            index_key = str(index_path.resolve())
            with self._cache_lock:
                index = self._index_cache.get(index_key)
            if index and index.get("row_locations") and index.get("source"):
                first = UiRowStore(index_path.parent).read(index["row_files"], index["row_locations"][:1])
                text = self._title_user_prefix(first)
                if text:
                    cached = (index["source"], text)
        stat = path.stat()
        offset = 0
        prefix = ""
        if cached and source_matches(path, cached[0]):
            source, prefix = cached
            offset = source["offset"]
            if offset == stat.st_size:
                self._remember_title_prefix(path, source, prefix)
                return prefix
        metadata = {}
        for event in self.event_log.iter_from_offset(
            session_id, offset, end_offset=stat.st_size, read_metadata=metadata,
        ):
            if event.type in _UI_HISTORY_EDITS:
                # Reuse the projection's exact truncate, rewrite and replay
                # semantics. Subsequent ordinary turns can advance from here.
                prefix = self._title_user_prefix(self.read_ui_events(session_id))
                break
            if not prefix:
                ui = self.event_to_ui(event)
                if ui:
                    prefix = self._title_user_prefix((ui,))
                    if prefix is None:
                        return None
        else:
            if metadata.get("byte_offset") != stat.st_size:
                return None
        if not prefix:
            return None
        boundary = source_boundary(path, stat.st_size)
        if (metadata.get("identity") != boundary["identity"]
                or file_identity(stat) != boundary["identity"]
                or stat.st_mtime_ns != boundary["mtime_ns"] or stat.st_size != boundary["size"]):
            return None
        self._remember_title_prefix(path, boundary, prefix)
        return prefix

    def _has_ui_projectable_events(self, session_id: str) -> bool:
        for event in self.event_log.iter_events(session_id):
            if self.event_to_ui(event) is not None:
                return True
        return False

    @classmethod
    def _event_signature(cls, event: dict) -> tuple[str, str]:
        event_type = str((event or {}).get("type") or "")
        content = (event or {}).get("content")
        if content is None:
            content = (event or {}).get("result")
        if content is None:
            content = (event or {}).get("message")
        return event_type, str(content or "")

    @classmethod
    def _event_signatures(cls, events: Iterable[dict]) -> List[tuple[str, str]]:
        return [
            cls._event_signature(event)
            for event in events or []
            if isinstance(event, dict)
        ]

    @classmethod
    def _events_equal(cls, left: Iterable[dict], right: Iterable[dict]) -> bool:
        return cls._event_signatures(left) == cls._event_signatures(right)

    @classmethod
    def _events_prefix_match(cls, prefix: Iterable[dict], rows: Iterable[dict]) -> bool:
        prefix_sigs = cls._event_signatures(prefix)
        row_sigs = cls._event_signatures(rows)
        return len(prefix_sigs) <= len(row_sigs) and row_sigs[:len(prefix_sigs)] == prefix_sigs

    def _project_visible_ui_entries(
        self,
        session_id: str,
        *,
        hydrate: bool = True,
        end_offset: Optional[int] = None,
        read_metadata: Optional[dict] = None,
        history_state: Optional[dict] = None,
    ) -> Tuple[List[dict], int, bool]:
        out: List[dict] = []
        latest_truncate_seq = 0
        has_history_ops = False
        active_run_id = ""
        recovery_runs: set[str] = set()
        log_max_seq = 0
        truncate_ops = 0
        last_truncate_target_seq: Optional[int] = None
        last_truncate_to_seq: Optional[int] = None
        branch_remapped = False
        legacy_branch_seen = False
        for event in self.event_log.iter_events(
            session_id, end_offset=end_offset, read_metadata=read_metadata,
            _skip_attachment_types=frozenset({"execution_recorded"}),
        ):
            log_max_seq = max(log_max_seq, int(event.seq))
            active_run_id = self._active_run_after_event(event, active_run_id, recovery_runs)
            if read_metadata is not None:
                read_metadata.update(last_runtime_seq=int(event.seq), last_run_id=active_run_id)
            if event.type == "history_branch_created":
                if (event.payload or {}).get("process_groups_remapped"):
                    branch_remapped = True
                else:
                    legacy_branch_seen = True
                continue
            # These high-frequency facts feed ExecutionJournal, not chat rows.
            # Preserve their sequence boundary without scanning their nested
            # arguments/results for legacy images on a UI index rebuild.
            if event.type == "execution_recorded":
                continue
            if event.type == "runtime_snapshot_compacted":
                baseline_ui = (event.payload or {}).get("ui_events")
                out = [dict(item) for item in baseline_ui or [] if isinstance(item, dict)]
                last_truncate_target_seq = None
                last_truncate_to_seq = None
                continue
            if event.type == "legacy_truncate_observed":
                out = self._normalize_before_history_op(out)
                payload = dict(event.payload or {})
                new_count = payload.get("new_event_count")
                if new_count is None:
                    new_count = payload.get("before_index")
                try:
                    out = out[:max(0, int(new_count))]
                    latest_truncate_seq = int(event.seq)
                    truncate_ops += 1
                    last_truncate_target_seq = None
                    last_truncate_to_seq = None
                except (TypeError, ValueError):
                    pass
                continue
            if event.type == "visible_range_changed":
                out = self._normalize_before_history_op(out)
                payload = dict(event.payload or {})
                out = self._apply_visible_range_to_projected_events(out, payload)
                latest_truncate_seq = int(event.seq)
                truncate_ops += 1
                last_truncate_target_seq = self._int_or_none(payload.get("target_seq"))
                last_truncate_to_seq = self._int_or_none(payload.get("to_seq"))
                continue
            if event.type in {"message_deleted", "message_rewritten"}:
                out = self._normalize_before_history_op(out)
                has_history_ops = True
                out = self._apply_history_op_to_projected_events(out, event)
                continue
            if hydrate:
                ui = self._event_to_ui(session_id, event)
            else:
                ui = self.event_to_ui(event)
                if ui is not None:
                    ui = dict(ui)
                    ui["runtime_seq"] = int(event.seq)
                    ui["runtime_event_type"] = event.type
            ui = self._with_run_id(ui, event, active_run_id, recovery_runs)
            if ui is not None:
                out.append(ui)
        if read_metadata is not None:
            read_metadata["recovery_run_ids"] = recovery_runs
        normalized = self._normalize_branch_process_groups(
            self._normalize_react_process_order(out),
            branch_remapped=branch_remapped,
            legacy_branch_seen=legacy_branch_seen,
        )
        if history_state is not None:
            history_state["visible_max_seq"] = max(
                (self._int_or_none(item.get("runtime_seq")) or 0 for item in normalized),
                default=0,
            )
            history_state["log_max_seq"] = log_max_seq
            history_state["truncate_ops"] = truncate_ops
            history_state["has_history_ops"] = has_history_ops
            history_state["last_truncate_target_seq"] = last_truncate_target_seq
            history_state["last_truncate_to_seq"] = last_truncate_to_seq
        return normalized, latest_truncate_seq, has_history_ops

    def resolve_truncate_boundary(
        self,
        session_id: str,
        ui_index: int,
        runtime_seq: Optional[int] = None,
        *,
        history_state: Optional[dict] = None,
    ) -> Optional[Tuple[int, int, int]]:
        """Resolve (index, target seq, previous seq) in one unhydrated replay.

        An explicit but stale seq must not fall back to an index: that index
        may now refer to an entirely different user turn after a rewrite.

        ``history_state`` receives the visible/log sequence extent and whether a
        previous truncation already hides the requested target, so a retried
        destructive edit can be acknowledged instead of failing forever.
        """
        index = int(ui_index)
        if index < 0:
            return None
        target = int(runtime_seq) if runtime_seq is not None else None
        if target is not None and target <= 0:
            return None
        events, _, _ = self._project_visible_ui_entries(
            session_id, hydrate=False, history_state=history_state,
        )
        if target is None:
            if index >= len(events):
                return None
            target = self._int_or_none(events[index].get("runtime_seq"))
        if not target or target <= 0:
            return None
        for pos, event in enumerate(events):
            if self._int_or_none(event.get("runtime_seq")) == target:
                previous = self._int_or_none(events[pos - 1].get("runtime_seq")) if pos else 0
                return (pos, target, previous) if previous is not None else None
        if isinstance(history_state, dict):
            visible_max = int(history_state.get("visible_max_seq") or 0)
            log_max = int(history_state.get("log_max_seq") or 0)
            recorded_target = self._int_or_none(history_state.get("last_truncate_target_seq"))
            recorded_to = self._int_or_none(history_state.get("last_truncate_to_seq"))
            # 只有最后一次裁剪明确针对同一 target_seq、且之后没有新可见事件越过
            # 裁剪边界时，才算幂等命中；避免过时标签页改写较晚轮次时，把前文
            # 已被另一端裁掉的历史误判成"已生效"。
            history_state["already_applied"] = bool(
                history_state.get("truncate_ops")
                and recorded_target is not None
                and recorded_target == target
                and (recorded_to is None or visible_max <= recorded_to)
                and visible_max < target <= log_max
            )
        return None

    def ui_index_to_runtime_seq(self, session_id: str, ui_index: int) -> Optional[int]:
        target = int(ui_index)
        if target < 0:
            return None
        events, _latest_truncate_seq, _has_history_ops = self._project_visible_ui_entries(session_id)
        if target >= len(events):
            return None
        return self._int_or_none(events[target].get("runtime_seq"))

    def runtime_seq_to_ui_end_index(self, session_id: str, runtime_seq: int) -> Optional[int]:
        """Return the UI slice end index immediately after a visible runtime event.

        The result is a count, not a zero-based index. A final event at visible
        UI index 3 returns 4, which matches the legacy ``before_index``
        contract while still deriving the boundary from the Runtime V2 log.
        """
        target = int(runtime_seq)
        if target <= 0:
            return None
        events, _latest_truncate_seq, _has_history_ops = self._project_visible_ui_entries(session_id)
        for idx, event in enumerate(events):
            if self._int_or_none(event.get("runtime_seq")) == target:
                return idx + 1
        return None

    def read_ui_events_through_runtime_seq(self, session_id: str, runtime_seq: int) -> List[dict]:
        """Project once and return the visible prefix ending at ``runtime_seq``."""
        target = int(runtime_seq)
        if target <= 0:
            return []
        events, _latest_truncate_seq, _has_history_ops = self._project_visible_ui_entries(session_id)
        for index, event in enumerate(events):
            if self._int_or_none((event or {}).get("runtime_seq")) == target:
                return events[:index + 1]
        return []

    def previous_visible_runtime_seq_before(self, session_id: str, runtime_seq: int) -> Optional[int]:
        """Return the visible runtime seq immediately before ``runtime_seq``.

        Returns ``0`` when ``runtime_seq`` is the first visible event. Returns
        ``None`` when the target seq is not currently visible/projectable.
        """
        target = int(runtime_seq)
        if target <= 0:
            return None
        events, _latest_truncate_seq, _has_history_ops = self._project_visible_ui_entries(session_id)
        idx = -1
        for pos, event in enumerate(events):
            if self._int_or_none(event.get("runtime_seq")) == target:
                idx = pos
                break
        if idx < 0:
            return None
        if idx <= 0:
            return 0
        return self._int_or_none(events[idx - 1].get("runtime_seq"))

    @staticmethod
    def _user_turn_preview(ui_event: dict) -> str:
        return str((ui_event or {}).get("content") or "").strip().replace("\r\n", "\n").replace("\r", "\n")[:200]

    def read_user_turns_light(self, session_id: str) -> List[dict]:
        index = self._read_or_build_ui_index(session_id)
        turns = index.get("user_turns") if isinstance(index, dict) else None
        if isinstance(turns, list):
            out: List[dict] = []
            for row in turns:
                if not isinstance(row, dict):
                    continue
                try:
                    event_index = int(row.get("event_index"))
                except (TypeError, ValueError):
                    continue
                out.append({
                    "event_index": event_index,
                    "preview": str(row.get("preview") or ""),
                })
            return out
        return [
            {"event_index": idx, "preview": self._user_turn_preview(event)}
            for idx, event in enumerate(self.read_ui_events_fast(session_id))
            if isinstance(event, dict) and event.get("type") == "user"
        ]

    def read_user_preview_hint(self, session_id: str) -> str:
        """Best-effort sidebar text with bounded work and no index rebuilding."""
        signature = self._event_log_signature(session_id)
        path = self._ui_index_path(session_id)
        with self._cache_lock:
            data = self._index_cache.get(str(path.resolve()))
        try:
            if data is None and path.stat().st_size <= 2 * 1024 * 1024:
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            if (isinstance(data, dict) and data.get("index_version") == UI_PROJECTION_INDEX_VERSION
                    and tuple(data.get("signature") or ()) == signature
                    and data.get("source") and source_matches(self.event_log.event_path(session_id), data["source"])):
                turns = data.get("user_turns") or []
                return str(turns[-1].get("preview") or "") if turns else ""
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            pass
        events, _ = self.event_log.read_tail_window(session_id, max_bytes=64 * 1024, max_events=256)
        if any(event.type in {"runtime_snapshot_compacted", "legacy_truncate_observed", "visible_range_changed",
                              "message_deleted", "message_rewritten"} for event in events):
            return ""  # A bounded suffix cannot resolve edits to older history.
        for event in reversed(events):
            ui = self.event_to_ui(event)
            if ui is not None and ui.get("type") == "user":
                return self._user_turn_preview(ui)
        return ""

    def count_ui_events_light(self, session_id: str) -> tuple[int, int]:
        """Return projected UI count and latest truncate seq.

        This is still a linear pass when metadata is unavailable, but it does
        not materialize every UI payload into a list. It keeps paged V2 reads
        compatible with the legacy event-index contract.
        """
        index = self._read_or_build_ui_index(session_id)
        if index:
            return int(index.get("total") or 0), int(index.get("latest_truncate_seq") or 0)
        return self._count_ui_events_linear(session_id)

    def _count_ui_events_linear(self, session_id: str) -> tuple[int, int]:
        events, latest_truncate_seq, _has_history_ops = self._project_visible_ui_entries(session_id)
        return len(events), latest_truncate_seq

    def _ui_index_path(self, session_id: str) -> Path:
        return self.event_log.session_dir(session_id) / "snapshots" / "ui_projection_index.json"

    def seed_compacted_ui(self, session_id: str, ui_events: List[dict], runtime_seq: int) -> dict:
        """Publish already computed baseline rows while owning the log transaction."""
        with self._cache_lock:
            lock = self._index_locks.setdefault(self._cache_key(session_id), threading.RLock())
        with lock:
            stat = self.event_log.event_path(session_id).stat()
            signature = (True, int(stat.st_mtime_ns), int(stat.st_size))
            metadata = {"byte_offset": int(stat.st_size), "last_runtime_seq": int(runtime_seq),
                        "last_run_id": "", "identity": file_identity(stat)}
            return self._publish_ui_rows(session_id, self._normalize_react_process_order(ui_events),
                                         signature, metadata, 0, False)

    def _read_or_build_ui_index(self, session_id: str, diagnostics: Optional[dict] = None) -> dict:
        started = time.perf_counter()
        with self._cache_lock:
            lock = self._index_locks.setdefault(self._cache_key(session_id), threading.RLock())
        with lock:
            if diagnostics is not None:
                diagnostics["index_lock_wait_ms"] = round((time.perf_counter() - started) * 1000, 3)
            return self._read_or_build_ui_index_unlocked(session_id, diagnostics)

    def _read_or_build_ui_index_unlocked(self, session_id: str, diagnostics: Optional[dict] = None) -> dict:
        # Recovery/summary prewarming also rebuilds indexes without an HTTP
        # diagnostics dict. Keep the reason and timing observable there too.
        diagnostics = {} if diagnostics is None else diagnostics
        signature = self._event_log_signature(session_id)
        path = self._ui_index_path(session_id)
        key = str(path.resolve())
        with self._cache_lock:
            cached = self._index_cache.get(key)
        if cached is not None and tuple(cached.get("signature") or ()) == signature:
            if not cached.get("source") or source_matches(self.event_log.event_path(session_id), cached["source"]):
                if diagnostics is not None:
                    diagnostics["index"] = "memory"
                return cached
        try:
            data = cached
            if data is None:
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            if data.get("row_locations") is not None:
                if data.get("row_version") != UI_ROW_PROJECTION_VERSION:
                    if diagnostics is not None:
                        diagnostics.update(index_rebuild_reason="row_version",
                                           stored_row_version=data.get("row_version"),
                                           expected_row_version=UI_ROW_PROJECTION_VERSION)
                    raise ValueError("stale UI row version")
                if len(data["row_locations"]) != int(data.get("total") or 0):
                    if diagnostics is not None:
                        diagnostics["index_rebuild_reason"] = "row_count"
                    raise ValueError("stale UI row count")
                if not source_matches(self.event_log.event_path(session_id), data["source"], full=cached is None):
                    if diagnostics is not None:
                        diagnostics["index_rebuild_reason"] = "source_validation"
                    raise ValueError("stale UI row source")
            if (
                isinstance(data, dict)
                and int(data.get("index_version") or 0) == UI_PROJECTION_INDEX_VERSION
                and tuple(data.get("signature") or ()) == signature
            ):
                if data.get("has_history_ops") and data.get("row_locations") is None:
                    raise ValueError("history edits require materialized UI rows")
                self._remember_ui_index(path, data)
                if diagnostics is not None:
                    diagnostics["index"] = "disk"
                return data
            if (
                isinstance(data, dict)
                and int(data.get("index_version") or 0) == UI_PROJECTION_INDEX_VERSION
                and data.get("last_runtime_seq") is not None
                and self._can_extend_ui_index(data, signature)
            ):
                extended = self._extend_ui_index(session_id, data, signature)
                if extended is not None:
                    self._remember_ui_index(path, extended)
                    if diagnostics is not None:
                        diagnostics["index"] = "extended"
                    return extended
            if diagnostics is not None:
                diagnostics["index_rebuild_reason"] = (
                    "index_version" if int(data.get("index_version") or 0) != UI_PROJECTION_INDEX_VERSION
                    else "source_signature"
                )
        except Exception as exc:
            if diagnostics is not None:
                diagnostics.setdefault("index_rebuild_reason", "missing" if isinstance(exc, FileNotFoundError) else "invalid_index")
                diagnostics["index_read_error"] = type(exc).__name__
        build_started, build_cpu_started = time.perf_counter(), time.thread_time()
        try:
            if diagnostics is not None:
                diagnostics["index"] = "rebuilt"
            return self._build_ui_index(session_id, signature)
        except Exception as exc:
            if diagnostics is not None:
                diagnostics["index_build_error"] = type(exc).__name__
            return {}
        finally:
            if diagnostics is not None:
                diagnostics["index_rebuild_ms"] = round((time.perf_counter() - build_started) * 1000, 3)
                diagnostics["index_rebuild_cpu_ms"] = round((time.thread_time() - build_cpu_started) * 1000, 3)
                logger.info("ui_projection_index_rebuild session=%s reason=%s elapsed_ms=%s thread_cpu_ms=%s error=%s",
                            session_id, diagnostics.get("index_rebuild_reason", "unknown"),
                            diagnostics["index_rebuild_ms"], diagnostics["index_rebuild_cpu_ms"],
                            diagnostics.get("index_build_error", ""))

    def _remember_ui_index(self, path: Path, data: dict) -> None:
        key = str(path.resolve())
        retained = estimate_bytes(data)
        with self._cache_lock:
            self._index_cache.pop(key, None)
            self._index_cache[key] = data
            self._index_cache_sizes[key] = retained
            while len(self._index_cache) > 1 and (len(self._index_cache) > 64
                    or sum(self._index_cache_sizes.get(k, 0) for k in self._index_cache) > 32 * 1024 * 1024):
                oldest = next(iter(self._index_cache))
                self._index_cache.pop(oldest)
                self._index_cache_sizes.pop(oldest, None)

    def _build_ui_index(self, session_id: str, signature: Optional[tuple[bool, int, int]] = None) -> dict:
        if signature is None:
            signature = self._event_log_signature(session_id)
        read_metadata = {"last_runtime_seq": 0, "last_run_id": "", "byte_offset": 0}
        started, cpu_started = time.perf_counter(), time.thread_time()
        projected, latest_truncate_seq, has_history_ops = self._project_visible_ui_entries(
            session_id,
            hydrate=False,
            end_offset=int(signature[2]),
            read_metadata=read_metadata,
        )
        timings = {"project_ms": round((time.perf_counter() - started) * 1000, 3),
                   "project_cpu_ms": round((time.thread_time() - cpu_started) * 1000, 3)}
        read_metadata["_build_timings"] = timings
        try:
            return self._publish_ui_rows(session_id, projected, signature, read_metadata,
                                         latest_truncate_seq, has_history_ops)
        finally:
            logger.info("ui_projection_index_build_phases session=%s timings=%s", session_id, timings)

    def _publish_ui_rows(self, session_id, projected, signature, read_metadata,
                         latest_truncate_seq, has_history_ops):
        timings = read_metadata.get("_build_timings")
        started = time.perf_counter()
        entries: List[tuple[int, str, str]] = []
        recovery_runs = set(read_metadata.get("recovery_run_ids") or ())
        final_indices = []
        react_order_tail: Optional[List[int]] = None
        for ui in projected:
            typ = str(ui.get("type") or "")
            if typ == "final":
                final_indices.append(len(entries))
            if ui.get("continuation_source") == "recovery" and ui.get("run_id"):
                recovery_runs.add(str(ui["run_id"]))
            if self._is_react_order_boundary(ui):
                react_order_tail = None
            process_key = self._react_process_sort_key(ui, len(entries))
            if process_key is not None:
                react_order_tail = [int(process_key[0]), int(process_key[1])]
            preview = self._user_turn_preview(ui) if typ == "user" else ""
            seq = self._int_or_none(ui.get("runtime_seq")) or 0
            entries.append((seq, typ, preview))
        total = len(entries)
        user_turns = [
            {"event_index": idx, "preview": preview}
            for idx, (_seq, typ, preview) in enumerate(entries)
            if typ == "user"
        ]
        user_indices = [int(row["event_index"]) for row in user_turns]
        data = {
            "index_version": UI_PROJECTION_INDEX_VERSION,
            "signature": list(signature),
            "last_runtime_seq": read_metadata["last_runtime_seq"],
            "total": total,
            "latest_truncate_seq": latest_truncate_seq,
            "has_history_ops": has_history_ops,
            "runtime_seqs": [int(seq) for seq, _typ, _preview in entries],
            "run_ids": [str(ui.get("run_id") or "") for ui in projected],
            "recovery_run_ids": sorted(recovery_runs),
            "final_indices": final_indices,
            "last_run_id": read_metadata["last_run_id"],
            "react_order_tail": react_order_tail,
            "user_indices": user_indices,
            "user_turns": user_turns,
        }
        path = self._ui_index_path(session_id)
        if timings is not None:
            timings["metadata_ms"] = round((time.perf_counter() - started) * 1000, 3)
        if signature[0]:
            started = time.perf_counter()
            boundary = source_boundary(self.event_log.event_path(session_id), read_metadata["byte_offset"])
            if read_metadata.get("identity") != boundary["identity"]:
                raise ValueError("event source changed during UI projection")
            event_path = self.event_log.event_path(session_id)
            source = seal_source(event_path, boundary)
            self._remember_title_prefix(event_path, source, self._title_user_prefix(projected))
            if timings is not None:
                timings["source_validation_ms"] = round((time.perf_counter() - started) * 1000, 3)
            store = UiRowStore(path.parent)
            started = time.perf_counter()
            name, locations = store.write(projected)
            if timings is not None:
                timings["row_write_ms"] = round((time.perf_counter() - started) * 1000, 3)
            data.update(row_version=UI_ROW_PROJECTION_VERSION, row_files=[name],
                        row_locations=locations, source=source)
        started = time.perf_counter()
        self._write_ui_index(path, data)
        if timings is not None:
            timings["index_write_ms"] = round((time.perf_counter() - started) * 1000, 3)
        started = time.perf_counter()
        self._remember_ui_index(path, data)
        if timings is not None:
            timings["memory_publish_ms"] = round((time.perf_counter() - started) * 1000, 3)
        if data.get("row_files"):
            store.cleanup(data["row_files"])
        return data

    @staticmethod
    def _can_extend_ui_index(data: dict, signature: tuple[bool, int, int]) -> bool:
        old_signature = tuple(data.get("signature") or ())
        if len(old_signature) != 3 or len(signature) != 3:
            return False
        old_exists, _old_mtime, old_size = old_signature
        new_exists, _new_mtime, new_size = signature
        return bool(old_exists and new_exists and int(new_size) >= int(old_size))

    def _extend_ui_index(
        self,
        session_id: str,
        data: dict,
        signature: tuple[bool, int, int],
    ) -> Optional[dict]:
        after_seq = int(data.get("last_runtime_seq") or 0)
        read_metadata = {"byte_offset": int((data.get("source") or {}).get("offset") or 0)}
        if data.get("source"):
            events = list(self.event_log.iter_from_offset(session_id, read_metadata["byte_offset"],
                          end_offset=int(signature[2]), read_metadata=read_metadata))
        else:
            events = list(self.event_log.iter_after_seq(session_id, after_seq, end_offset=int(signature[2]),
                                                       read_metadata=read_metadata))
        if data.get("source") and read_metadata.get("identity") != data["source"]["identity"]:
            return None
        if not events:
            # A changed file with no higher sequence is a rewrite/repair, not an
            # append-only extension. Rebuild rather than trusting stale offsets.
            return None
        if any(event.type in _UI_HISTORY_EDITS for event in events):
            if data.get("row_locations") is not None:
                return self._reproject_ui_tail(session_id, data, signature, events, read_metadata)
            return None
        extended = dict(data)
        recovery_runs = set(data.get("recovery_run_ids") or ())
        final_indices = list(data.get("final_indices") or ())
        user_indices = [int(value) for value in extended.get("user_indices") or []]
        user_turns = [dict(row) for row in extended.get("user_turns") or [] if isinstance(row, dict)]
        total = int(extended.get("total") or 0)
        runtime_seqs = [int(value) for value in extended.get("runtime_seqs") or []]
        run_ids = [str(value or "") for value in extended.get("run_ids") or []]
        active_run_id = str(extended.get("last_run_id") or "")
        raw_react_tail = extended.get("react_order_tail")
        react_order_tail: Optional[tuple[int, int]] = None
        if isinstance(raw_react_tail, list) and len(raw_react_tail) == 2:
            try:
                react_order_tail = (int(raw_react_tail[0]), int(raw_react_tail[1]))
            except (TypeError, ValueError):
                react_order_tail = None
        if len(runtime_seqs) != total or len(run_ids) != total:
            return None
        added_rows = []
        for event in events:
            active_run_id = self._active_run_after_event(event, active_run_id, recovery_runs)
            ui = self._with_run_id(self.event_to_ui(event), event, active_run_id, recovery_runs)
            if ui is None:
                continue
            if ui.get("type") == "final":
                final_indices.append(total)
            if ui.get("continuation_source") == "recovery" and ui.get("run_id"):
                recovery_runs.add(str(ui["run_id"]))
            if self._is_react_order_boundary(ui):
                react_order_tail = None
            process_key = self._react_process_sort_key(ui, total)
            if process_key is not None:
                current_order = (int(process_key[0]), int(process_key[1]))
                if react_order_tail is not None and current_order < react_order_tail:
                    # A late LLM commit must be inserted before an already
                    # indexed tool row. Rebuild so runtime_seqs reflects the
                    # repaired visual order instead of extending incorrectly.
                    if data.get("row_locations") is not None:
                        return self._reproject_ui_tail(session_id, data, signature, events, read_metadata)
                    return None
                react_order_tail = current_order
            if str(ui.get("type") or "") == "user":
                user_indices.append(total)
                user_turns.append({
                    "event_index": total,
                    "preview": self._user_turn_preview(ui),
                })
            runtime_seqs.append(int(event.seq))
            run_ids.append(str(ui.get("run_id") or ""))
            added_rows.append({**ui, "runtime_seq": int(event.seq), "runtime_event_type": event.type})
            total += 1
        extended.update({
            "signature": list(signature),
            "last_runtime_seq": int(events[-1].seq),
            "total": total,
            "user_indices": user_indices,
            "user_turns": user_turns,
            "runtime_seqs": runtime_seqs,
            "run_ids": run_ids,
            "recovery_run_ids": sorted(recovery_runs),
            "final_indices": final_indices,
            "last_run_id": active_run_id,
            "react_order_tail": list(react_order_tail) if react_order_tail is not None else None,
        })
        if data.get("row_locations") is not None:
            files = list(data["row_files"])
            locations = list(data["row_locations"])
            if added_rows:
                store = UiRowStore(self._ui_index_path(session_id).parent)
                if len(files) >= 128:
                    return self._reproject_ui_tail(session_id, data, signature, events, read_metadata)
                name, added_locations = store.write(added_rows, file_number=len(files))
                files.append(name)
                locations.extend(added_locations)
            boundary = source_boundary(self.event_log.event_path(session_id), read_metadata["byte_offset"])
            extended.update(row_files=files, row_locations=locations, source=boundary)
            if int(signature[2]) >= self._ASYNC_INDEX_MIN_BYTES:
                # Memory readers already validated their previous generation
                # and the appended suffix. Hash the entire persisted prefix in
                # a coalesced checkpoint, outside the foreground index lock.
                self._schedule_ui_index_checkpoint(session_id, extended)
                return extended
            extended["source"] = seal_source(self.event_log.event_path(session_id), boundary)
        self._write_ui_index(self._ui_index_path(session_id), extended)
        return extended

    def _schedule_ui_index_checkpoint(self, session_id, data):
        cls = type(self)
        key = str(self._ui_index_path(session_id).resolve())
        with cls._checkpoint_condition:
            if key not in cls._checkpoint_pending and len(cls._checkpoint_pending) >= 16:
                return  # The older disk generation remains independently recoverable.
            cls._checkpoint_pending[key] = (self, session_id, data)
            if not cls._checkpoint_started:
                threading.Thread(target=cls._ui_index_checkpoint_worker,
                                 name="ui-index-checkpoint", daemon=True).start()
                cls._checkpoint_started = True
            cls._checkpoint_condition.notify_all()

    @classmethod
    def _ui_index_checkpoint_worker(cls):
        while True:
            with cls._checkpoint_condition:
                while True:
                    now = time.monotonic()
                    due = [key for key in cls._checkpoint_pending
                           if now - cls._checkpoint_last.get(key, 0) >= cls._INDEX_CHECKPOINT_SECONDS]
                    if due:
                        key = due[0]
                        projection, session_id, data = cls._checkpoint_pending.pop(key)
                        cls._checkpoint_active.add(key)
                        break
                    waits = [cls._INDEX_CHECKPOINT_SECONDS - (now - cls._checkpoint_last.get(key, 0))
                             for key in cls._checkpoint_pending]
                    cls._checkpoint_condition.wait(max(.01, min(waits)) if waits else None)
            try:
                source = seal_source(projection.event_log.event_path(session_id), data["source"])
                with cls._cache_lock:
                    lock = cls._index_locks.setdefault(projection._cache_key(session_id), threading.RLock())
                with lock:
                    with cls._cache_lock:
                        current = cls._index_cache.get(key)
                    # A newer index, repair or invalidation owns publication.
                    if (current is data and projection._ui_index_path(session_id).parent.is_dir()
                            and source_matches(projection.event_log.event_path(session_id), source)):
                        projection._write_ui_index(projection._ui_index_path(session_id), {**data, "source": source})
            except Exception:
                logger.warning("UI index checkpoint failed: session=%s", session_id, exc_info=True)
            finally:
                with cls._checkpoint_condition:
                    cls._checkpoint_active.discard(key)
                    cls._checkpoint_last[key] = time.monotonic()
                    if len(cls._checkpoint_last) > 64:
                        cls._checkpoint_last.pop(next(iter(cls._checkpoint_last)))
                    cls._checkpoint_condition.notify_all()

    def _reproject_ui_tail(self, session_id, data, signature, events, read_metadata):
        """Apply history edits/order repairs to derived rows, not old facts."""
        store = UiRowStore(self._ui_index_path(session_id).parent)
        out = store.read(data["row_files"], data["row_locations"])
        active_run_id = str(data.get("last_run_id") or "")
        recovery_runs = set(data.get("recovery_run_ids") or ())
        latest_truncate_seq = int(data.get("latest_truncate_seq") or 0)
        has_history_ops = bool(data.get("has_history_ops"))
        for event in events:
            active_run_id = self._active_run_after_event(event, active_run_id, recovery_runs)
            payload = event.payload or {}
            if event.type == "runtime_snapshot_compacted":
                out = [dict(row) for row in payload.get("ui_events") or [] if isinstance(row, dict)]
            elif event.type == "legacy_truncate_observed":
                out = self._normalize_before_history_op(out)
                new_count = payload.get("new_event_count")
                if new_count is None:
                    new_count = payload.get("before_index")
                try:
                    out = out[:max(0, int(new_count))]
                    latest_truncate_seq = event.seq
                except (TypeError, ValueError):
                    pass
            elif event.type == "visible_range_changed":
                out = self._apply_visible_range_to_projected_events(self._normalize_before_history_op(out), payload)
                latest_truncate_seq = event.seq
            elif event.type in {"message_deleted", "message_rewritten"}:
                out = self._apply_history_op_to_projected_events(self._normalize_before_history_op(out), event)
                has_history_ops = True
            else:
                ui = self._with_run_id(self.event_to_ui(event), event, active_run_id, recovery_runs)
                if ui is not None:
                    out.append({**ui, "runtime_seq": int(event.seq), "runtime_event_type": event.type})
        metadata = {**read_metadata, "last_runtime_seq": int(events[-1].seq), "last_run_id": active_run_id,
                    "recovery_run_ids": recovery_runs}
        return self._publish_ui_rows(session_id, self._normalize_react_process_order(out), signature,
                                     metadata, latest_truncate_seq, has_history_ops)

    @staticmethod
    def _write_ui_index(path: Path, data: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            tmp.replace(path)
        except Exception:
            pass
        finally:
            if "tmp" in locals():
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def invalidate_cache(self, session_id: str) -> None:
        key = self._cache_key(session_id)
        event_path = self.event_log.event_path(session_id)
        with self._cache_lock:
            self._title_prefixes.pop(event_path, None)
            index_key = str(self._ui_index_path(session_id).resolve())
            self._index_cache.pop(index_key, None)
            self._index_cache_sizes.pop(index_key, None)
            self._events_cache.pop(key, None)
            self._events_cache_sizes.pop(key, None)
            try:
                self._events_cache_order.remove(key)
            except ValueError:
                pass
            stale_pages = [cache_key for cache_key in self._recent_page_cache if cache_key[0] == key]
            for cache_key in stale_pages:
                self._recent_page_cache.pop(cache_key, None)
                self._recent_page_cache_sizes.pop(cache_key, None)
                try:
                    self._recent_page_cache_order.remove(cache_key)
                except ValueError:
                    pass
        try:
            self._ui_index_path(session_id).unlink(missing_ok=True)
        except Exception:
            pass

    def _projected_ui_events_cached(self, session_id: str) -> List[dict]:
        key = self._cache_key(session_id)
        # Atomic repairs can preserve both length and timestamp. Match the
        # identity check used by the index before returning full title inputs.
        try:
            stat = self.event_log.event_path(session_id).stat()
            signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except FileNotFoundError:
            signature = (0, 0, 0, 0)
        with self._cache_lock:
            cached = self._events_cache.get(key)
        if cached and cached[0] == signature:
            return [dict(event) for event in cached[1]]
        projected = self._events_to_ui(session_id, self.event_log.iter_events(session_id,
                                      end_offset=signature[2]))
        retained = estimate_bytes(projected)
        with self._cache_lock:
            self._events_cache[key] = (signature, projected)
            if key in self._events_cache_order:
                self._events_cache_order.remove(key)
            self._events_cache_order.append(key)
            self._events_cache_sizes[key] = retained
            while len(self._events_cache_order) > 1 and (len(self._events_cache_order) > self._events_cache_max
                    or sum(self._events_cache_sizes.get(k, 0) for k in self._events_cache) > 128 * 1024 * 1024):
                old_key = self._events_cache_order.pop(0)
                self._events_cache.pop(old_key, None)
                self._events_cache_sizes.pop(old_key, None)
        return [dict(event) for event in projected]

    def _remember_recent_page(self, key, page):
        retained = estimate_bytes(page)
        with self._cache_lock:
            # A generating chat changes its signature constantly. Retaining
            # every previous first page wastes memory without serving a reader.
            for old in list(self._recent_page_cache):
                if old[0] == key[0]:
                    self._recent_page_cache.pop(old, None)
                    self._recent_page_cache_sizes.pop(old, None)
                    try:
                        self._recent_page_cache_order.remove(old)
                    except ValueError:
                        pass
            self._recent_page_cache[key] = page
            self._recent_page_cache_order.append(key)
            self._recent_page_cache_sizes[key] = retained
            while len(self._recent_page_cache_order) > 1 and (len(self._recent_page_cache_order) > self._events_cache_max
                    or sum(self._recent_page_cache_sizes.get(k, 0) for k in self._recent_page_cache) > 64 * 1024 * 1024):
                old = self._recent_page_cache_order.pop(0)
                self._recent_page_cache.pop(old, None)
                self._recent_page_cache_sizes.pop(old, None)

    def _event_log_signature(self, session_id: str) -> tuple[bool, int, int]:
        path = self.event_log.event_path(session_id)
        try:
            stat = path.stat()
        except FileNotFoundError:
            return (False, 0, 0)
        return (True, int(stat.st_mtime_ns), int(stat.st_size))

    def _cache_key(self, session_id: str) -> str:
        return f"{self.sessions_dir.resolve()}::{session_id}"

    def has_unanswered_user(self, session_id: str) -> bool:
        """Inspect visible turn boundaries without hydrating tools/images.

        Session summaries ask this on every visit. Replaying all runtime facts
        and loading every historical blob for a boolean starves other readers.
        The derived index already incorporates edits and compacted baselines.
        """
        index = self._read_or_build_ui_index(session_id)
        if not index:
            raise RuntimeError("Visible session history is unavailable")
        users = index.get("user_indices") or []
        if not users:
            return False
        if "final_indices" in index:
            finals = index["final_indices"]
            return not finals or int(finals[-1]) < int(users[-1])
        locations = index.get("row_locations")
        if locations is not None:
            store = UiRowStore(self._ui_index_path(session_id).parent)
            start = int(users[-1]) + 1
            end = int(index.get("total") or 0)
            while end > start:
                first = max(start, end - 64)
                rows = store.read(index["row_files"], locations[first:end])
                if any(row.get("type") == "final" for row in rows):
                    return False
                end = first
            return True
        # Pre-row indexes remain readable until their next projection rebuild.
        events = self.read_ui_events(session_id)
        last_user = max((i for i, row in enumerate(events) if row.get("type") == "user"), default=-1)
        return last_user >= 0 and not any(row.get("type") == "final" for row in events[last_user + 1:])

    def read_ui_page(
        self,
        session_id: str,
        *,
        limit: int = 200,
        before_index: Optional[int] = None,
        after_index: Optional[int] = None,
        target_index: Optional[int] = None,
        turns: Optional[int] = None,
        event_budget: Optional[int] = None,
        legacy_loader: Optional[Callable[[], Iterable[dict]]] = None,
        diagnostics: Optional[dict] = None,
        include_user_turns: bool = False,
        align_to_turn: bool = False,
    ) -> dict:
        recent_key = None
        if not include_user_turns and legacy_loader is None and before_index is None and after_index is None and target_index is None and turns is not None:
            recent_key = (self._cache_key(session_id), self._event_log_signature(session_id),
                          int(turns), int(event_budget or 0))
            with self._cache_lock:
                cached = self._recent_page_cache.get(recent_key)
            if cached is not None:
                if diagnostics is not None:
                    diagnostics["page"] = "memory"
                return self._copy_page(cached)
        if legacy_loader is None:
            indexed = self._read_indexed_ui_page(
                session_id, limit=limit, before_index=before_index, after_index=after_index,
                target_index=target_index, turns=turns, event_budget=event_budget,
                diagnostics=diagnostics,
                include_user_turns=include_user_turns,
                align_to_turn=align_to_turn,
            )
            if indexed is not None:
                if recent_key is not None:
                    self._remember_recent_page(recent_key, indexed)
                return indexed
        if legacy_loader is None and before_index is None and after_index is None and target_index is None and turns is not None:
            budget = max(1, int(event_budget)) if event_budget is not None else 0
            cache_key = (self._cache_key(session_id), self._event_log_signature(session_id), int(turns), budget)
            with self._cache_lock:
                cached_page = self._recent_page_cache.get(cache_key)
            if cached_page is not None:
                return self._copy_page(cached_page)
            page = self._read_recent_turns_from_tail(
                session_id,
                turns=int(turns),
                event_budget=budget or None,
            )
            if page is not None:
                self._remember_recent_page(cache_key, page)
                return page
        events = self.read_ui_events(session_id, legacy_loader=legacy_loader)
        return self._page_events(
            events,
            limit=limit,
            before_index=before_index,
            after_index=after_index,
            target_index=target_index,
            turns=turns,
            event_budget=event_budget,
            align_to_turn=align_to_turn,
        )

    def _read_indexed_ui_page(self, session_id: str, *, diagnostics: Optional[dict] = None,
                               include_user_turns: bool = False,
                               _rebuilt: bool = False, **options) -> Optional[dict]:
        started = time.perf_counter()
        index = self._read_or_build_ui_index(session_id, diagnostics)
        if diagnostics is not None:
            diagnostics["index_ms"] = round((time.perf_counter() - started) * 1000, 3)
        if not index:
            return None
        total = int(index.get("total") or 0)
        seqs = index.get("runtime_seqs") or []
        run_ids = index.get("run_ids") or []
        if (len(seqs) != total or len(run_ids) != total
                or (index.get("row_locations") is None and any(seq <= 0 for seq in seqs))):
            return None
        # Select the window directly on the immutable index. Constructing a
        # temporary dict per historical row was costly even for a tiny page.
        recovery_runs = set(index.get("recovery_run_ids") or ())
        page = self._page_range(
            run_ids, index.get("user_indices") or [], index.get("final_indices") or [],
            recovery_runs, **options,
        )
        if diagnostics is not None and page.get("turn_aligned"):
            diagnostics.update(turn_aligned=True,
                               requested_range_start=page.get("requested_range_start"),
                               aligned_range_start=page.get("range_start"))
        if include_user_turns and isinstance(index.get("user_turns"), list):
            # Capture the TOC from the very same immutable index generation.
            # A live append after page reading must not trigger another full
            # index extension/hash just to read its user-turn previews.
            page["user_turns"] = [dict(row) for row in index["user_turns"] if isinstance(row, dict)]
        start, end = page["range_start"], page["range_end"]
        if index.get("row_locations") is not None:
            try:
                started = time.perf_counter()
                rows = UiRowStore(self._ui_index_path(session_id).parent).read(
                    index["row_files"], index["row_locations"][start:end])
                if [int(row.get("runtime_seq") or 0) for row in rows] != seqs[start:end]:
                    raise ValueError("UI row identity does not match index")
                page.update(events=[self._hydrate_blob_refs(session_id, row) for row in rows],
                            source="runtime_v2_ui_rows", last_runtime_seq=int(index.get("last_runtime_seq") or 0))
                if diagnostics is not None:
                    diagnostics.update(page="ui_rows", rows=len(rows),
                                       rows_ms=round((time.perf_counter() - started) * 1000, 3))
                return page
            except (OSError, KeyError, IndexError, TypeError, ValueError):
                if _rebuilt:
                    return None
                if diagnostics is not None:
                    diagnostics["rebuild_reason"] = "row_corruption"
                self.invalidate_cache(session_id)
                # Rebuild once from facts, then serve the selected rows. Do not
                # repeatedly probe the huge baseline through tail windows.
                rebuilt = self._read_or_build_ui_index(session_id)
                if rebuilt.get("row_locations") is None:
                    return None
                return self._read_indexed_ui_page(session_id, diagnostics=diagnostics,
                    include_user_turns=include_user_turns, _rebuilt=True, **options)
        if index.get("has_history_ops"):
            return None
        wanted = seqs[start:end]
        by_seq = {event.seq: event for event in self.event_log.read_by_seqs(session_id, wanted)}
        selected = []
        for pos in range(start, end):
            event = by_seq.get(seqs[pos])
            if event is None:
                if _rebuilt:
                    return None
                if diagnostics is not None:
                    diagnostics["rebuild_reason"] = "compacted_rows"
                # Upgrade an existing thin index lazily when its rows live in a
                # compacted baseline rather than independent physical facts.
                self.invalidate_cache(session_id)
                rebuilt = self._read_or_build_ui_index(session_id)
                if rebuilt.get("row_locations") is None:
                    return None
                return self._read_indexed_ui_page(session_id, diagnostics=diagnostics,
                    include_user_turns=include_user_turns, _rebuilt=True, **options)
            ui = self._with_run_id(self._event_to_ui(session_id, event), event, run_ids[pos], recovery_runs)
            if ui is None:
                return None
            selected.append(ui)
        page.update(events=selected, source="runtime_v2_seq_index",
                    last_runtime_seq=int(index.get("last_runtime_seq") or 0))
        if diagnostics is not None:
            diagnostics.update(page="seq_index", rows=len(selected))
        return page

    @staticmethod
    def _copy_page(page: dict) -> dict:
        copied = dict(page)
        copied["events"] = [dict(event) for event in page.get("events") or [] if isinstance(event, dict)]
        return copied

    def read_ui_after_runtime_seq(
        self,
        session_id: str,
        *,
        after_runtime_seq: int,
        limit: int = 100,
    ) -> dict:
        """Project only newly appended facts for a live observer.

        The caller already has the historical UI projection, so replaying the
        entire JSONL file after every durable event is unnecessary. Semantic
        history operations explicitly request a full reprojection.
        """
        lim = max(1, min(int(limit), 500))
        captured_latest = self.event_log.next_seq(session_id) - 1
        signature = self._event_log_signature(session_id)
        runtime_events = self.event_log.iter_after_seq(session_id, int(after_runtime_seq),
                                                      end_offset=signature[2])
        projected: List[dict] = []
        last_runtime_seq = int(after_runtime_seq)
        active_run_id = ""
        history_types = {
            "runtime_snapshot_compacted",
            "legacy_truncate_observed",
            "visible_range_changed",
            "message_deleted",
            "message_rewritten",
        }
        for event in runtime_events:
            last_runtime_seq = int(event.seq)
            active_run_id = self._active_run_after_event(event, active_run_id)
            if event.type in history_types:
                return {
                    "events": [],
                    "last_runtime_seq": last_runtime_seq,
                    "requires_reprojection": True,
                }
            if event.type == "execution_recorded":
                ui = {"type": "execution_update", "ephemeral": True,
                      "update": dict(event.payload or {}), "runtime_seq": event.seq,
                      "run_id": event.run_id}
            else:
                ui = self._with_run_id(self._event_to_ui(session_id, event), event, active_run_id)
            if ui is not None:
                projected.append(ui)
                if len(projected) >= lim:
                    break
        projected = self._normalize_react_process_order(projected)
        return {
            "events": projected,
            "last_runtime_seq": last_runtime_seq,
            "requires_reprojection": False,
            "has_more": last_runtime_seq < captured_latest,
        }

    @staticmethod
    def _budgeted_turn_start(
        user_indices: List[int],
        *,
        requested_start: int,
        end: int,
        event_budget: Optional[int],
    ) -> int:
        """Move a page start forward only at a user-turn boundary.

        A dense turn is never split. If the newest complete turn alone exceeds
        the budget, that whole turn is retained so callers do not receive a
        misleading partial conversation.
        """
        start = max(0, min(int(requested_start), int(end)))
        if event_budget is None:
            return start
        budget = max(1, int(event_budget))
        if int(end) - start <= budget:
            return start
        stop = bisect_left(user_indices, end)
        candidate = bisect_left(user_indices, end - budget, hi=stop)
        if candidate < stop:
            return user_indices[candidate]
        if stop and user_indices[stop - 1] >= start:
            return user_indices[stop - 1]
        return max(start, int(end) - budget)

    def _read_recent_turns_from_tail(
        self,
        session_id: str,
        *,
        turns: int,
        event_budget: Optional[int] = None,
    ) -> Optional[dict]:
        turn_count = max(1, min(int(turns), 50))
        max_bytes_limit = max(
            64 * 1024,
            int(os.getenv("RUNTIME_V2_TAIL_MAX_BYTES", str(8 * 1024 * 1024))),
        )
        window = max(
            64 * 1024,
            int(os.getenv("RUNTIME_V2_TAIL_INITIAL_BYTES", str(512 * 1024))),
        )
        index = self._read_or_build_ui_index(session_id)
        total = int(index.get("total") or 0) if index else 0
        latest_truncate_seq = int(index.get("latest_truncate_seq") or 0) if index else 0
        if total <= 0:
            return None
        user_indices_index = list(index.get("user_indices") or []) if index else []
        if user_indices_index:
            if len(user_indices_index) <= turn_count:
                wanted_start = 0
            else:
                wanted_start = int(user_indices_index[len(user_indices_index) - turn_count])
        else:
            wanted_start = 0
        requested_start = wanted_start
        wanted_start = self._budgeted_turn_start(
            [int(index) for index in user_indices_index],
            requested_start=wanted_start,
            end=total,
            event_budget=event_budget,
        )
        wanted_len = max(0, total - wanted_start)
        runtime_seqs = [int(value) for value in index.get("runtime_seqs") or []]
        indexed_run_ids = [str(value or "") for value in index.get("run_ids") or []]
        run_id_by_seq = dict(zip(runtime_seqs, indexed_run_ids))
        index_last_runtime_seq = max(0, int(index.get("last_runtime_seq") or 0))
        semantic_ops = {
            "runtime_snapshot_compacted",
            "legacy_truncate_observed",
            "visible_range_changed",
            "message_deleted",
            "message_rewritten",
        }
        if len(runtime_seqs) == total:
            boundary_seq = runtime_seqs[wanted_start - 1] if wanted_start > 0 else 0
            # The run may append another UI event after the index was read but
            # before this tail query. Keep the page on the index's published
            # boundary; otherwise ``indexed_ui[-wanted_len:]`` drops the first
            # visible row (often the only user bubble) to make room for the
            # concurrently appended event. The observer SSE delivers facts
            # newer than this boundary immediately after the snapshot.
            indexed_runtime_events = [
                event
                for event in self.event_log.read_after_seq(session_id, boundary_seq)
                if int(event.seq) <= index_last_runtime_seq
            ]
            if not any(event.type in semantic_ops for event in indexed_runtime_events):
                indexed_ui_by_seq = {
                    int(event.seq): self._with_run_id(ui, event, run_id_by_seq.get(int(event.seq), ""))
                    for event in indexed_runtime_events
                    for ui in [self._event_to_ui(session_id, event)]
                    if ui is not None
                }
                wanted_runtime_seqs = runtime_seqs[wanted_start:]
                selected = [
                    indexed_ui_by_seq[seq]
                    for seq in wanted_runtime_seqs
                    if seq in indexed_ui_by_seq
                ]
                if len(selected) == wanted_len:
                    return {
                        "events": selected,
                        "total": total,
                        "range_start": wanted_start,
                        "range_end": total,
                        "has_older": wanted_start > 0,
                        "has_newer": False,
                        "source": "runtime_v2_seq_index",
                        "requested_range_start": requested_start,
                        "event_budget_applied": wanted_start > requested_start,
                    }
        max_events = max(
            500,
            int(os.getenv("RUNTIME_V2_TAIL_MAX_EVENTS", "8000")),
            wanted_len,
        )
        while window <= max_bytes_limit:
            runtime_events, reached_start = self.event_log.read_tail_window(
                session_id,
                max_bytes=window,
                max_events=max_events,
            )
            runtime_events = [
                event for event in runtime_events
                if int(event.seq) <= index_last_runtime_seq
            ]
            if not runtime_events:
                return None
            if any(
                event.type in {"legacy_truncate_observed", "message_deleted", "message_rewritten"}
                or (
                    event.type == "visible_range_changed"
                    and (
                        dict(event.payload or {}).get("to_ui_index") is not None
                        or dict(event.payload or {}).get("from_seq") is not None
                        or dict(event.payload or {}).get("to_seq") is not None
                    )
                )
                for event in runtime_events
            ):
                return None
            ui_events: List[dict] = []
            tail_branch_remapped = False
            tail_legacy_branch_seen = False
            for event in runtime_events:
                if latest_truncate_seq and event.seq <= latest_truncate_seq:
                    continue
                if event.type == "history_branch_created":
                    if (event.payload or {}).get("process_groups_remapped"):
                        tail_branch_remapped = True
                    else:
                        tail_legacy_branch_seen = True
                    continue
                ui = self._event_to_ui(session_id, event)
                if ui is not None:
                    ui_events.append(self._with_run_id(ui, event, run_id_by_seq.get(int(event.seq), "")))
            ui_events = self._normalize_branch_process_groups(
                self._normalize_react_process_order(ui_events),
                branch_remapped=tail_branch_remapped,
                legacy_branch_seen=tail_legacy_branch_seen,
            )
            if not ui_events:
                if reached_start:
                    return {
                        "events": [],
                        "total": total,
                        "range_start": total,
                        "range_end": total,
                        "has_older": total > 0,
                        "has_newer": False,
                        "source": "runtime_v2_tail",
                        "requested_range_start": requested_start,
                        "event_budget_applied": wanted_start > requested_start,
                    }
                window *= 2
                continue
            if len(ui_events) >= wanted_len:
                selected = ui_events[-wanted_len:] if wanted_len > 0 else []
                return {
                    "events": selected,
                    "total": total,
                    "range_start": wanted_start,
                    "range_end": total,
                    "has_older": wanted_start > 0,
                    "has_newer": False,
                    "source": "runtime_v2_tail_index",
                    "tail_reached_start": bool(reached_start),
                    "requested_range_start": requested_start,
                    "event_budget_applied": wanted_start > requested_start,
                }
            user_indices = [
                i for i, ev in enumerate(ui_events)
                if isinstance(ev, dict) and ev.get("type") == "user"
            ]
            if user_indices_index and len(ui_events) < wanted_len and (reached_start or window >= max_bytes_limit):
                return None
            if len(user_indices) >= turn_count or reached_start or window >= max_bytes_limit:
                if not user_indices:
                    start = 0
                elif len(user_indices) <= turn_count:
                    start = 0
                else:
                    start = user_indices[len(user_indices) - turn_count]
                requested_tail_start = start
                start = self._budgeted_turn_start(
                    user_indices,
                    requested_start=start,
                    end=len(ui_events),
                    event_budget=event_budget,
                )
                selected = ui_events[start:]
                range_end = total
                range_start = max(0, range_end - len(selected))
                return {
                    "events": selected,
                    "total": total,
                    "range_start": range_start,
                    "range_end": range_end,
                    "has_older": range_start > 0,
                    "has_newer": False,
                    "source": "runtime_v2_tail",
                    "tail_reached_start": bool(reached_start),
                    "requested_range_start": max(0, total - (len(ui_events) - requested_tail_start)),
                    "event_budget_applied": start > requested_tail_start,
                }
            window *= 2
        return None

    @classmethod
    def events_to_ui(cls, events: Iterable[RuntimeEvent]) -> List[dict]:
        out: List[dict] = []
        active_run_id = ""
        recovery_runs: set[str] = set()
        branch_remapped = False
        legacy_branch_seen = False
        for event in events:
            active_run_id = cls._active_run_after_event(event, active_run_id, recovery_runs)
            if event.type == "history_branch_created":
                if (event.payload or {}).get("process_groups_remapped"):
                    branch_remapped = True
                else:
                    legacy_branch_seen = True
                continue
            if event.type == "runtime_snapshot_compacted":
                baseline_ui = (event.payload or {}).get("ui_events")
                out = [dict(item) for item in baseline_ui or [] if isinstance(item, dict)]
                continue
            if event.type == "legacy_truncate_observed":
                out = cls._normalize_before_history_op(out)
                payload = dict(event.payload or {})
                new_count = payload.get("new_event_count")
                if new_count is None:
                    new_count = payload.get("before_index")
                try:
                    out = out[:max(0, int(new_count))]
                except (TypeError, ValueError):
                    pass
                continue
            if event.type == "visible_range_changed":
                out = cls._normalize_before_history_op(out)
                payload = dict(event.payload or {})
                out = cls._apply_visible_range_to_projected_events(out, payload)
                continue
            if event.type in {"message_deleted", "message_rewritten"}:
                out = cls._normalize_before_history_op(out)
                out = cls._apply_history_op_to_projected_events(out, event)
                continue
            ui = cls.event_to_ui(event)
            if ui is not None:
                ui = dict(ui)
                ui["runtime_seq"] = int(event.seq)
                ui["runtime_event_type"] = event.type
                out.append(cls._with_run_id(ui, event, active_run_id, recovery_runs))
        return cls._normalize_branch_process_groups(
            cls._normalize_react_process_order(out),
            branch_remapped=branch_remapped,
            legacy_branch_seen=legacy_branch_seen,
        )

    def _events_to_ui(self, session_id: str, events: Iterable[RuntimeEvent]) -> List[dict]:
        out: List[dict] = []
        active_run_id = ""
        recovery_runs: set[str] = set()
        branch_remapped = False
        legacy_branch_seen = False
        for event in events:
            active_run_id = self._active_run_after_event(event, active_run_id, recovery_runs)
            if event.type == "history_branch_created":
                if (event.payload or {}).get("process_groups_remapped"):
                    branch_remapped = True
                else:
                    legacy_branch_seen = True
                continue
            if event.type == "runtime_snapshot_compacted":
                baseline_ui = (event.payload or {}).get("ui_events")
                out = [dict(item) for item in baseline_ui or [] if isinstance(item, dict)]
                continue
            if event.type == "legacy_truncate_observed":
                out = self._normalize_before_history_op(out)
                payload = dict(event.payload or {})
                new_count = payload.get("new_event_count")
                if new_count is None:
                    new_count = payload.get("before_index")
                try:
                    out = out[:max(0, int(new_count))]
                except (TypeError, ValueError):
                    pass
                continue
            if event.type == "visible_range_changed":
                out = self._normalize_before_history_op(out)
                payload = dict(event.payload or {})
                out = self._apply_visible_range_to_projected_events(out, payload)
                continue
            if event.type in {"message_deleted", "message_rewritten"}:
                out = self._normalize_before_history_op(out)
                out = self._apply_history_op_to_projected_events(out, event)
                continue
            ui = self._with_run_id(self._event_to_ui(session_id, event), event, active_run_id, recovery_runs)
            if ui is not None:
                out.append(ui)
        return self._normalize_branch_process_groups(
            self._normalize_react_process_order(out),
            branch_remapped=branch_remapped,
            legacy_branch_seen=legacy_branch_seen,
        )

    def _event_to_ui(self, session_id: str, event: RuntimeEvent) -> Optional[dict]:
        ui = self.event_to_ui(event)
        if ui is None:
            return None
        ui = dict(ui)
        ui["runtime_seq"] = int(event.seq)
        ui["runtime_event_type"] = event.type
        return self._hydrate_blob_refs(session_id, ui)

    def _hydrate_blob_refs(self, session_id: str, event: dict) -> dict:
        hydrated = dict(event)
        store = None
        for key, value in list(hydrated.items()):
            if not key.endswith("_ref") or not isinstance(value, dict):
                continue
            target_key = key[:-4]
            if target_key in hydrated:
                continue
            blob_ref = value.get("blob_ref")
            if not blob_ref:
                continue
            try:
                if store is None:
                    store = BlobStore(self.event_log.session_dir(session_id))
                hydrated[target_key] = store.read_text(str(blob_ref))
            except Exception:
                continue
        return hydrated

    @staticmethod
    def event_to_ui(event: RuntimeEvent) -> Optional[dict]:
        payload = dict(event.payload or {})
        if event.type == "model_user":
            from plugin_context import message_snapshot, snapshot_ui
            context = message_snapshot(payload)
            if context:
                return snapshot_ui(payload.get("content"), context)
        if payload.get("ephemeral") and payload.get("type") in {
            "llm_reasoning_delta",
            "llm_response_delta",
            "tool_call_delta",
            "tool_command_delta",
            "context_summary_delta",
            "context_summary_reasoning_delta",
            "context_summary_reasoning_end",
            "key_context_delta",
        }:
            return None
        if event.type in {"message_user", "user_turn_committed"}:
            if payload.get("ui_type") == "user_steer":
                data = {
                    "type": "user_steer",
                    "content": payload.get("ui_content") or payload.get("content") or "",
                    "created_at": event.timestamp,
                    "steer": True,
                }
                steer_id = payload.get("steer_id") or payload.get("operation_id")
                if steer_id:
                    data["steer_id"] = str(steer_id or "")
                if payload.get("client_id"):
                    data["client_id"] = str(payload.get("client_id") or "")
                if payload.get("attachments"):
                    data["attachments"] = payload["attachments"]
                data["steer_mode"] = (
                    "append" if str(payload.get("steer_mode") or "").strip().lower() == "append" else "interrupt"
                )
                return data
            data = {"type": "user", "content": payload.get("ui_content") or payload.get("content") or "", "created_at": event.timestamp}
            if payload.get("operation_id"):
                data["operation_id"] = str(payload["operation_id"])
            if event.run_id:
                data["turn_id"] = str(payload.get("turn_id") or event.run_id)
            if payload.get("queued_followup"):
                data.update(queued_followup=True, steer_id=str(payload.get("operation_id") or ""),
                            client_id=str(payload.get("client_id") or ""), preserve_unread_result=True)
            if payload.get("attachments"):
                data["attachments"] = payload["attachments"]
            if payload.get("branch_source_session_id"):
                data["branch_source_session_id"] = str(payload.get("branch_source_session_id"))
            if payload.get("branch_source_runtime_seq") is not None:
                data["branch_source_runtime_seq"] = payload.get("branch_source_runtime_seq")
            return data
        if event.type in {"message_assistant_final", "assistant_final_committed"}:
            data = {
                "type": "final",
                "content": payload.get("ui_content") or payload.get("content") or "",
                "created_at": event.timestamp,
            }
            if payload.get("branch_source_session_id"):
                data["branch_source_session_id"] = str(payload.get("branch_source_session_id"))
            if payload.get("branch_source_runtime_seq") is not None:
                data["branch_source_runtime_seq"] = payload.get("branch_source_runtime_seq")
            return data
        if event.type == "tool_started":
            data = dict(payload)
            data["type"] = data.get("type") or "tool_call"
            data.setdefault("created_at", event.timestamp)
            return data
        if event.type == "tool_finished":
            data = dict(payload)
            data["type"] = data.get("type") or "tool_call"
            data.setdefault("created_at", event.timestamp)
            return data
        if event.type == "context_summary_committed":
            # This is durable model context, not a visible chat event.  It is
            # already available from the Runtime snapshot to the next run.
            # Projecting it into the UI makes a late compaction (especially
            # after an interrupted steer) attach a stale "Compression" row to
            # the last process group whenever history is reloaded.
            return None
        if event.type == "extension_event":
            # Optional feature events remain domain-neutral in Runtime.  The
            # main frontend resolves their plugin-owned event_name against a
            # validated declarative renderer contribution at display time.
            return {
                "type": "extension_event",
                "plugin_id": str(payload.get("plugin_id") or ""),
                "event_name": str(payload.get("event_name") or ""),
                "data": payload.get("data"),
                "created_at": event.timestamp,
            }
        if event.type.startswith("interaction_") or event.type.startswith("approval_"):
            data = dict(payload)
            data["type"] = event.type
            data["runtime_event_type"] = event.type
            data.setdefault("created_at", event.timestamp)
            return data
        if event.type.startswith("hook_"):
            data = dict(payload)
            # Payloads may describe an executor with their own ``type`` field;
            # the UI event type must remain the lifecycle event so dispatch is
            # deterministic.
            data["type"] = event.type
            data["hook_runtime_event"] = event.type
            data.setdefault("created_at", event.timestamp)
            return data
        if event.type == "context_tokens":
            data = dict(payload)
            data["type"] = data.get("type") or "context_tokens"
            data.setdefault("created_at", event.timestamp)
            return data
        if event.type == "run_failed":
            # Failures must survive reconnect/history loading, just like the
            # tool rows before them. A terminal flag alone hides why output ended.
            return {"type": "run_failed", "run_id": event.run_id,
                    "error": str(payload.get("error") or ""), "created_at": event.timestamp}
        if event.type in {"ui_event", "legacy_ui_event"}:
            data = dict(payload)
            if data.get("type"):
                if str(data.get("type") or "") in {"llm_reasoning", "llm_response"}:
                    content = data.get("content")
                    if content is None:
                        content = data.get("text")
                    if not str(content or "").strip():
                        return None
                data.setdefault("created_at", event.timestamp)
                return data
            content = data.get("content") or data.get("message") or data.get("text")
            if content:
                return {"type": "log", "content": str(content), "created_at": event.timestamp}
            return None
        if event.type.startswith("subagent_"):
            data = dict(payload)
            data["type"] = data.get("type") or event.type
            data.setdefault("created_at", event.timestamp)
            return data
        return None

    @staticmethod
    def _page_events(events: List[dict], **options) -> dict:
        run_ids, users, finals = [], [], []
        recovery_runs: set[str] = set()
        for i, event in enumerate(events):
            row = event if isinstance(event, dict) else {}
            run_id = str(row.get("run_id") or "")
            run_ids.append(run_id)
            if row.get("type") == "user":
                users.append(i)
            elif row.get("type") == "final":
                finals.append(i)
            if run_id and row.get("continuation_source") == "recovery":
                recovery_runs.add(run_id)
        page = RuntimeUiProjection._page_range(run_ids, users, finals, recovery_runs, **options)
        page["events"] = events[page["range_start"]:page["range_end"]]
        return page

    @staticmethod
    def _page_range(
        run_ids: List[str],
        user_indices: List[int],
        final_indices: List[int],
        recovery_run_ids: set[str],
        *,
        limit: int = 200,
        before_index: Optional[int] = None,
        after_index: Optional[int] = None,
        target_index: Optional[int] = None,
        turns: Optional[int] = None,
        event_budget: Optional[int] = None,
        align_to_turn: bool = False,
    ) -> dict:
        total = len(run_ids)
        lim = max(1, min(int(limit), 500))

        if after_index is not None:
            start = max(0, min(int(after_index) + 1, total))
            end = min(total, start + lim)
            return {
                "total": total,
                "range_start": start,
                "range_end": end,
                "has_older": start > 0,
                "has_newer": end < total,
            }

        if target_index is not None:
            target = max(0, min(int(target_index), max(0, total - 1)))
            turn_count = max(1, min(int(turns) if turns is not None else 50, 50))
            target_user_pos = bisect_right(user_indices, target) - 1
            if target_user_pos < 0:
                start = max(0, target - (lim // 3))
                end = min(total, start + lim)
            else:
                before_turns = min(5, max(0, turn_count // 4))
                start_user_pos = max(0, target_user_pos - before_turns)
                end_user_pos = min(len(user_indices), target_user_pos + turn_count + 1)
                start = user_indices[start_user_pos]
                end = user_indices[end_user_pos] if end_user_pos < len(user_indices) else total
            if end <= start:
                end = min(total, start + 1)
            return {
                "total": total,
                "range_start": start,
                "range_end": end,
                "has_older": start > 0,
                "has_newer": end < total,
                "target_index": target,
            }

        if turns is not None:
            turn_count = max(1, min(int(turns), 50))
            end = total if before_index is None else max(0, min(int(before_index), total))
            pos = bisect_left(user_indices, end) - turn_count
            requested_start = user_indices[pos] if pos > 0 else 0
            start = RuntimeUiProjection._budgeted_turn_start(
                user_indices,
                requested_start=requested_start,
                end=end,
                event_budget=event_budget,
            )
            return {
                "total": total,
                "range_start": start,
                "range_end": end,
                "has_older": start > 0,
                "has_newer": end < total,
                "requested_range_start": requested_start,
                "event_budget_applied": start > requested_start,
            }

        end = total if before_index is None else max(0, min(int(before_index), total))
        requested_start = max(0, end - lim)
        start = requested_start
        pos = bisect_left(user_indices, start)
        next_user = user_indices[pos] if pos < len(user_indices) else total
        if align_to_turn and start > 0 and next_user != start:
            # The initial screen is a bounded tail window. When the cut lands
            # inside a turn, the owning user bubble sits just before the
            # window while its final/process rows remain visible, so the
            # reader sees an answer with no question. Prefer the next user row
            # inside the window (a complete following turn, without loading a
            # whole earlier session); otherwise move back to the owning user
            # row and keep that whole turn even when it exceeds the event cap.
            # Callers that do not request alignment keep the exact cursor.
            run_id = run_ids[start]
            run_start = start
            if run_id:
                while run_start > 0 and run_ids[run_start - 1] == run_id:
                    run_start -= 1
            previous_user = user_indices[pos - 1] if pos else None
            owns_user = previous_user is not None and (not run_id or previous_user >= run_start)
            if not owns_user and previous_user is not None:
                # Recovery resumes the unanswered turn, possibly across several
                # restarts. Never cross a final answer or a userless workflow run.
                answered = bisect_left(final_indices, run_start) > bisect_right(final_indices, previous_user)
                if not answered:
                    owns_user = all(
                        run_ids[i] in recovery_run_ids
                        or run_ids[i].startswith(("react-recovery-", "interaction-recovery-"))
                        for i in range(run_start, previous_user, -1)
                        if run_ids[i] != run_ids[i - 1]
                    )
            if run_id and not owns_user:
                # A standalone Goal continuation has no owning question here.
                start = run_start
            elif next_user < end:
                start = next_user
            elif previous_user is not None:
                start = previous_user
        alignment_kind = "none"
        if start < total:
            if start == next_user or (pos and start == user_indices[pos - 1]):
                alignment_kind = "user"
            elif run_ids[start] and (start == 0 or run_ids[start - 1] != run_ids[start]):
                alignment_kind = "run"
        return {
            "total": total,
            "range_start": start,
            "range_end": end,
            "has_older": start > 0,
            "has_newer": end < total,
            "requested_range_start": requested_start,
            "turn_aligned": start != requested_start,
            "alignment_kind": alignment_kind,
        }
