from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Callable, Optional

from run_ownership import inspect_session_run_fence
from event_archive import open_text

from .event_log import REACT_RECOVERY_MARKER, SessionEventLog
from .attachment_migration import event_from_record
from .execution_journal import ExecutionJournal
from .recovery_checkpoint import RecoveryCheckpoint
from .event_schema import RuntimeEvent, now_iso
from .projector import RuntimeProjector
from .snapshot_store import SnapshotStore
from .ui_projection import RuntimeUiProjection

logger = logging.getLogger(__name__)


class RuntimeV2LogCompactionError(RuntimeError):
    pass


class RuntimeV2LogCompactionService:
    """Explicit offline compaction for inactive, unbranched Runtime V2 logs."""

    def __init__(
        self,
        sessions_dir: str | Path,
        path_resolver: Optional[Callable[[str], str | Path]] = None,
    ) -> None:
        self.sessions_dir = Path(sessions_dir)
        self._path_resolver = path_resolver
        self.event_log = SessionEventLog(sessions_dir, path_resolver=path_resolver)
        self.snapshots = SnapshotStore(sessions_dir, path_resolver=path_resolver)
        self.projector = RuntimeProjector()
        self.ui_projection = RuntimeUiProjection(sessions_dir, path_resolver=path_resolver)
        self._branch_files = {}

    def compact(
        self,
        session_id: str,
        *,
        keep_backup: bool = True,
        force: bool = False,
    ) -> dict:
        with self.event_log.session_transaction(session_id):
            path = self.event_log.event_path(session_id)
            if path.is_symlink() or path.parent.is_symlink():
                raise RuntimeV2LogCompactionError("redirected event source")
            if not path.exists():
                return {"compacted": False, "reason": "missing", "bytes_before": 0, "bytes_after": 0}
            events = self.event_log.read_all(session_id)
            if not events:
                return {"compacted": False, "reason": "empty", "bytes_before": 0, "bytes_after": 0}
            snapshot = self.projector.project(events)
            if not force:
                self._assert_offline_safe(session_id, events, snapshot)
            if not self.snapshots.wait_for_checkpoint(session_id, timeout_seconds=5.0):
                raise RuntimeV2LogCompactionError("snapshot checkpoint did not become idle")

            ui_events = self.ui_projection.read_ui_events(session_id)
            baseline = self._baseline_snapshot(snapshot)
            compacted = RuntimeEvent(
                seq=int(snapshot.get("last_seq") or events[-1].seq),
                type="runtime_snapshot_compacted",
                session_id=session_id,
                timestamp=now_iso(),
                payload={"snapshot": baseline, "ui_events": ui_events},
            )
            encoded = (
                json.dumps(compacted.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n"
            ).encode("utf-8")
            before_size = int(path.stat().st_size)
            if len(encoded) >= before_size:
                return {
                    "compacted": False,
                    "reason": "no_savings",
                    "events_before": len(events),
                    "bytes_before": before_size,
                    "bytes_after": before_size,
                }
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.compact.tmp")
            backup = path.with_name(f"events.precompact.{int(events[-1].seq)}.jsonl.bak")
            try:
                with tmp.open("xb") as fh:
                    fh.write(encoded)
                    fh.flush()
                    os.fsync(fh.fileno())
                # Validate the staged bytes before replacing the only live file,
                # even if an offline caller explicitly opted out of a backup.
                rebuilt = self.projector.project([event_from_record(json.loads(tmp.read_bytes()))])
                if self._semantic_snapshot(rebuilt) != self._semantic_snapshot(snapshot):
                    raise RuntimeV2LogCompactionError("compacted projection did not match source")
                if keep_backup:
                    if os.path.lexists(backup):
                        backup = path.with_name(f"events.precompact.{compacted.seq}.{uuid.uuid4().hex}.jsonl.bak")
                    with path.open("rb") as source, backup.open("xb") as saved:
                        os.chmod(backup, 0o600)
                        shutil.copyfileobj(source, saved)
                        saved.flush()
                        os.fsync(saved.fileno())
                os.replace(tmp, path)
                self.event_log.seq_offset_index_path(session_id).unlink(missing_ok=True)
                self.event_log._update_seq_cache(session_id, int(compacted.seq))
                self.snapshots.stamp_event_log(session_id, rebuilt, path)
                self.snapshots.write(session_id, rebuilt)
                self.ui_projection.invalidate_cache(session_id)
                try:
                    self.ui_projection.seed_compacted_ui(session_id, ui_events, compacted.seq)
                except Exception:
                    # The facts are committed. A derivative can be rebuilt on
                    # demand without declaring the successful compaction failed.
                    logger.warning("compacted_ui_rows_seed_failed session=%s", session_id, exc_info=True)
                return {
                    "compacted": True,
                    "events_before": len(events),
                    "events_after": 1,
                    "bytes_before": before_size,
                    "bytes_after": int(path.stat().st_size),
                    "backup": str(backup) if keep_backup else "",
                }
            finally:
                tmp.unlink(missing_ok=True)

    def _assert_offline_safe(self, session_id: str, events: list[RuntimeEvent], snapshot: dict) -> None:
        if snapshot.get("active_runs"):
            raise RuntimeV2LogCompactionError("session has an active run")
        if snapshot.get("pending_interactions") or snapshot.get("pending_approvals"):
            raise RuntimeV2LogCompactionError("session has pending human interaction")
        if not self._idle_state(snapshot):
            raise RuntimeV2LogCompactionError("session has unfinished execution")
        # A *child* branch keeps a ``history_branch_created`` row describing
        # where it forked from. That row is what makes this session a branch,
        # not what makes it a branch source: compacting it only folds its own
        # history and leaves the parent untouched. Refusing here blocked every
        # forked conversation from ever being compacted.
        if self._is_referenced_by_branch(session_id):
            raise RuntimeV2LogCompactionError("session is referenced by a branch")

    # ------------------------------------------------------------------
    # Subagent logs
    # ------------------------------------------------------------------
    def subagent_roots(self, parent_session_id: str) -> list[Path]:
        """Return every subagent log root that belongs to one parent session."""
        parent_dir = self.event_log.session_dir(parent_session_id) / "subagents"
        if parent_dir.is_symlink() or not parent_dir.is_dir():
            return []
        return [child for child in sorted(parent_dir.iterdir()) if not child.is_symlink()
                and not (child / "events.jsonl").is_symlink() and (child / "events.jsonl").is_file()]

    def compact_subagents(
        self,
        parent_session_id: str,
        *,
        keep_backup: bool = True,
        only_terminal: bool = True,
    ) -> list[dict]:
        """Compact finished subagent logs.

        Each subagent keeps its own event log under
        ``<parent>/subagents/<agent_id>/``.  They are never touched by the root
        session sweep, yet in one archived session they accounted for 76 MiB of
        events.  A finished subagent log is append-only history: its task is
        over, so the same offline compaction rules apply.
        """
        results: list[dict] = []
        for agent_dir in self.subagent_roots(parent_session_id):
            agent_id = agent_dir.name
            try:
                if only_terminal and not self._subagent_is_terminal(agent_dir):
                    results.append({
                        "session_id": f"{parent_session_id}/subagents/{agent_id}",
                        "compacted": False,
                        "reason": "active",
                    })
                    continue
                # A subagent log lives directly at ``<agent_dir>/events.jsonl``,
                # so the agent dir *is* the session dir: pass its parent as the
                # sessions root and the directory name as the session id.
                service = RuntimeV2LogCompactionService(
                    agent_dir.parent,
                    path_resolver=None,
                )
                result = service.compact(agent_id, keep_backup=keep_backup, force=False)
                results.append({"session_id": f"{parent_session_id}/subagents/{agent_id}", **result})
            except Exception as exc:  # keep one bad subagent from stopping the sweep
                logger.warning("subagent_compaction_failed parent=%s agent=%s", parent_session_id, agent_id, exc_info=True)
                results.append({
                    "session_id": f"{parent_session_id}/subagents/{agent_id}",
                    "compacted": False,
                    "error": str(exc),
                })
        return results

    @staticmethod
    def _subagent_is_terminal(agent_dir: Path) -> bool:
        """A subagent is compactable once its metadata reports a terminal state."""
        meta_path = agent_dir / "metadata.json"
        try:
            with meta_path.open("r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            return False
        if not isinstance(meta, dict):
            return False
        status = str(
            meta.get("subagent_run_status") or meta.get("status") or ""
        ).strip().lower()
        if status not in {"finished", "failed", "interrupted", "completed", "cancelled", "stopped"}:
            return False
        # ``compact`` re-checks the projection for active runs; this is only a
        # cheap pre-filter so a live subagent is never even opened for rewrite.
        return bool(meta.get("subagent_run_finished_at") or meta.get("archived"))

    @staticmethod
    def _idle_state(snapshot: dict) -> bool:
        if not snapshot.get("last_seq") or any(snapshot.get(key) for key in
                ("active_runs", "pending_interactions", "pending_approvals")):
            return False
        for row in (snapshot.get("executions") or {}).values():
            if not isinstance(row, dict):
                return False
            # A saved model delta can remain "generating" after an interrupted
            # turn. Its text survives projection. Only tools can have an
            # outstanding external side effect independent of the run owner.
            if row.get("kind") != "tool":
                continue
            status = row.get("status")
            if (status in {"running", "generating", "waiting_input", "waiting_execution", "waiting_approval", "pending"}
                    or (row.get("executed") and status in {"unknown", "interrupted"}
                        and row.get("process_state") != "stopped")):
                return False
        tools = snapshot.get("extensions", {}).get("execution-tools", {})
        for name, row in tools.items():
            if name.startswith(("job.", "terminal.")):
                value = row.get("value") or {}
                if (value.get("status") not in {"completed", "closed", "failed", "cancelled", "stopped"}
                        or value.get("notice_pending") or value.get("result_pending")):
                    return False
        return True

    def _prune_idle(self, sid: str, root: Path, removed: list, *, child=False) -> int:
        directory = self.event_log.session_dir(sid)
        path = directory / "snapshots" / "execution_recovery.chk"
        if (directory.is_symlink() or path.parent.is_symlink() or path.is_symlink()
                or self.event_log.event_path(sid).is_symlink() or self.snapshots.path(sid).is_symlink()):
            raise RuntimeV2LogCompactionError("unsafe session path")
        if child and (not path.is_file() or (directory / "metadata.json").is_symlink()
                      or not self._subagent_is_terminal(directory)):
            return 0
        journal = ExecutionJournal(self.sessions_dir, self.event_log._path_resolver)
        with self.event_log.session_transaction(sid, timeout_seconds=0.5):
            if (not self.snapshots.wait_for_checkpoint(sid, timeout_seconds=0.5)
                    or not RecoveryCheckpoint.wait(journal, sid, timeout_seconds=0.5)):
                raise RuntimeV2LogCompactionError("checkpoint busy")
            # A readable but stale snapshot can predate a run or approval.
            snapshot = self.snapshots.read(sid)
            if not self._idle_state(snapshot):
                raise RuntimeV2LogCompactionError("session is active or snapshot unavailable")
            facts = self.projector.project(self.event_log.iter_events(sid))
            if not self._idle_state(facts) or int(snapshot["last_seq"]) > int(facts["last_seq"]):
                raise RuntimeV2LogCompactionError("session is active or journal incomplete")
            with self.snapshots._cross_process_checkpoint_lock(path, timeout_seconds=0.5):
                if (inspect_session_run_fence(directory).status != "absent"
                        or (directory / REACT_RECOVERY_MARKER).exists()):
                    raise RuntimeV2LogCompactionError("recovery or ownership pending")
                freed = 0
                if path.is_file() and not path.is_symlink():
                    freed = path.stat().st_size
                    path.unlink()
                    removed.append(str(path.relative_to(root)))
                # Hold the parent transaction while independently fencing each child.
                if not child:
                    for agent in self.subagent_roots(sid):
                        try:
                            service = RuntimeV2LogCompactionService(agent.parent)
                            freed += service._prune_idle(agent.name, root, removed, child=True)
                        except Exception:
                            logger.warning("checkpoint_prune_child_skipped parent=%s agent=%s",
                                           sid, agent.name, exc_info=True)
                return freed

    def prune_derived(self, session_id: str) -> dict:
        """Only prune recovery checkpoints of independently verified idle owners."""
        removed = []
        try:
            root = self.event_log.session_dir(session_id)
            freed = self._prune_idle(session_id, root, removed)
        except Exception as exc:
            logger.warning("checkpoint_prune_skipped session=%s", session_id, exc_info=True)
            return {"pruned": removed, "bytes_freed": 0, "skipped": str(exc)}
        return {"pruned": removed, "bytes_freed": freed}

    def _is_referenced_by_branch(self, session_id: str) -> bool:
        target = str(session_id)
        return target in self._branch_sources()

    def _branch_sources(self) -> set[str]:
        """Every session id that some other session branched from.

        Recheck names and identities on each offline operation. Re-read only
        changed files, including the lineage retained in a compacted branch.
        """
        sources: set[str] = set()
        for folder in self.sessions_dir.iterdir():
            if folder.is_symlink() or not folder.is_dir():
                continue
            event_path = folder / "events.jsonl"
            try:
                info = event_path.lstat()
            except FileNotFoundError:
                continue
            if event_path.is_symlink() or not event_path.is_file():
                raise RuntimeV2LogCompactionError("unsafe branch source")
            key = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            cached = self._branch_files.get(event_path)
            if cached and cached[0] == key:
                sources.update(cached[1])
                continue
            refs = set()
            try:
                with open_text(event_path) as fh:
                    for line in fh:
                        if "history_branch_created" not in line:
                            continue
                        data = json.loads(line)
                        events = [data]
                        if data.get("type") == "runtime_snapshot_compacted":
                            events = data["payload"]["snapshot"]["history_ops"]
                        for item in events:
                            if item.get("type") == "history_branch_created":
                                refs.add(str(item["payload"]["source_session_id"]).strip())
            except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
                raise RuntimeV2LogCompactionError("cannot verify branch references") from error
            self._branch_files[event_path] = key, refs
            sources.update(refs)
        return sources

    @staticmethod
    def _baseline_snapshot(snapshot: dict) -> dict:
        baseline = copy.deepcopy(snapshot)
        baseline.pop("_event_log", None)
        baseline.pop("_projection", None)
        baseline["history_ops"] = [
            row for row in baseline.get("history_ops") or []
            if isinstance(row, dict)
            and row.get("type") not in {"model_history_replaced", "model_prefix_compacted"}
        ]
        return baseline

    @staticmethod
    def _semantic_snapshot(snapshot: dict) -> dict:
        value = copy.deepcopy(snapshot)
        value.pop("_event_log", None)
        value.pop("_projection", None)
        value.pop("updated_at", None)
        value.pop("history_ops", None)
        return value
