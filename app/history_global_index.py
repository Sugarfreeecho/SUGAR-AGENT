"""Cross-session trigram index for global history search.

Per-file caches answer current-scope reads; a global query would otherwise
re-read every ``events.jsonl``. This index keeps one folded row per rendered
event (plus the source line offsets needed for verification), so a global scan
becomes a trigram lookup followed by a stat-only freshness check.

The source JSONL stays authoritative: every hit is re-read from its byte range
and re-rendered before it is returned. Any failure falls back to the original
streaming scan.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import sqlite3
import threading
from typing import Iterable, Optional

if __package__:
    from .event_archive import open_events
else:
    from event_archive import open_events

_NAME = ".history-search-global.sqlite3"
_EXTERNAL_NAME = ".history-search-global-v4.sqlite3"
_SKIP_BYTES = 256 * 1024 * 1024
_WORKER_IDLE_SECONDS = 2.0

_guard = threading.Lock()
_pending: set[tuple[str, str]] = set()
_queue: queue.Queue = queue.Queue(maxsize=256)
_worker = None
logger = logging.getLogger(__name__)


def _norm_root(root) -> Path:
    return Path(root).resolve()


def _norm_path(path) -> Path:
    return Path(path).resolve()


def db_path(root) -> Path:
    # Existing installations keep their working v3 until explicitly switched.
    # An older release can always reopen/rebuild v3 without touching v4.
    root = _norm_root(root)
    mode = os.getenv("SUGARAGENT_HISTORY_INDEX_FORMAT", "auto").strip().lower()
    if mode == "legacy" or (mode != "external" and (root / _NAME).exists()):
        return root / _NAME
    return root / _EXTERNAL_NAME


def _schema_version(path: Path) -> int:
    return 4 if path.name == _EXTERNAL_NAME else 3


def _unlink_db_files(target: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(target) + suffix)
        try:
            candidate.unlink()
        except OSError:
            pass


def _is_corruption_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.DatabaseError) and any(
        token in msg for token in ("malformed", "not a database", "corrupt", "file is encrypted")
    )


def _has_fts(db: sqlite3.Connection) -> bool:
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='docs_fts'"
    ).fetchone()
    return bool(row)


def _init_schema(db: sqlite3.Connection, expected: int) -> None:
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=4000")
    db.execute("PRAGMA synchronous=OFF")  # Derived cache; rebuilt automatically if corrupt.
    db.execute("CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY, value TEXT NOT NULL)")
    row = db.execute("SELECT value FROM meta WHERE id=1").fetchone()
    version = json.loads(row[0]).get("version") if row else None
    if version != expected:
        if version == 2 and expected == 3:
            # Keep the projection and only adopt boundary-checked appends.
            try:
                db.execute("ALTER TABLE files ADD COLUMN boundary TEXT")
            except sqlite3.OperationalError:
                pass
            for path, offset in db.execute("SELECT path,offset FROM files").fetchall():
                try:
                    boundary = _hash_tail(Path(path), int(offset or 0))
                except OSError:
                    boundary = ""
                db.execute("UPDATE files SET boundary=? WHERE path=?", (boundary, path))
        else:
            db.execute("DROP TABLE IF EXISTS docs")
            db.execute("DROP TABLE IF EXISTS docs_fts")
            db.execute("DROP TABLE IF EXISTS files")
        db.execute("INSERT OR REPLACE INTO meta VALUES(1,?)", (json.dumps({"version": expected}),))
    db.execute(
        "CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, "
        "ctime INTEGER, offset INTEGER, digest TEXT, docs INTEGER, skipped INTEGER, boundary TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY, path TEXT, start INTEGER, "
        "end INTEGER, ref TEXT, folded TEXT, content TEXT)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS docs_path ON docs(path)")
    try:
        options = ", content='docs', content_rowid='id'" if expected == 4 else ""
        was_missing = not _has_fts(db)
        db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(folded, tokenize='trigram'{options})")
    except sqlite3.OperationalError:
        return
    if expected == 4 and was_missing and db.execute("SELECT 1 FROM docs LIMIT 1").fetchone():
        # Never leave an empty inverted index over rows written without FTS.
        try:
            db.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
        except sqlite3.Error:
            db.execute("DROP TABLE docs_fts")
            raise


def _connect(root) -> sqlite3.Connection:
    target = db_path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        db = sqlite3.connect(str(target), timeout=2, check_same_thread=False)
        try:
            _init_schema(db, _schema_version(target))
            return db
        except sqlite3.Error as exc:
            try:
                db.close()
            except sqlite3.Error:
                pass
            if attempt == 0 and _is_corruption_error(exc):
                logger.warning("Rebuilding corrupt global history index: %s", target)
                _unlink_db_files(target)
                continue
            raise
    raise sqlite3.OperationalError("unable to initialize global history index")


def _connect_ro(root) -> Optional[sqlite3.Connection]:
    """Open an existing current-schema DB without issuing write-lock DDL."""
    target = db_path(root)
    if not target.is_file():
        return None
    db = sqlite3.connect(str(target), timeout=2, check_same_thread=False)
    try:
        row = db.execute("SELECT value FROM meta WHERE id=1").fetchone()
        version = json.loads(row[0]).get("version") if row else None
        if version != _schema_version(target):
            db.close()
            return _connect(root)
        return db
    except (sqlite3.Error, ValueError, TypeError) as exc:
        try:
            db.close()
        except sqlite3.Error:
            pass
        if isinstance(exc, sqlite3.Error) and _is_corruption_error(exc):
            logger.warning("Removing corrupt global history index: %s", target)
            _unlink_db_files(target)
            return None
        return None


def _stamp(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _hash_tail(path: Path, offset: int, window: int = 64 * 1024) -> str:
    """Digest of the last bounded bytes of the indexed prefix."""
    start = max(0, offset - window)
    with path.open("rb") as handle:
        handle.seek(start)
        return hashlib.sha256(handle.read(offset - start)).hexdigest()


def _drop(db: sqlite3.Connection, path: str, *, has_fts: bool) -> None:
    # External-content FTS5 must read the old folded value before docs is deleted.
    if has_fts:
        db.execute("DELETE FROM docs_fts WHERE rowid IN (SELECT id FROM docs WHERE path=?)", (path,))
    db.execute("DELETE FROM docs WHERE path=?", (path,))


def _index_file(db: sqlite3.Connection, path: Path, render, render_ui=None) -> None:
    resolved = _norm_path(path)
    key = str(resolved)
    has_fts = _has_fts(db)
    size, mtime, ctime = _stamp(resolved)
    existing = db.execute(
        "SELECT size,mtime,ctime,offset,digest,docs,skipped,boundary FROM files WHERE path=?", (key,)
    ).fetchone()
    if size > _SKIP_BYTES or (existing and existing[6] and render_ui is None):
        _drop(db, key, has_fts=has_fts)
        db.execute(
            "INSERT OR REPLACE INTO files VALUES(?,?,?,?,0,'',0,1,'')", (key, size, mtime, ctime)
        )
        return
    if (
        existing
        and existing[0] == size
        and existing[1] == mtime
        and existing[2] == ctime
        and (not existing[6] or render_ui is None)
    ):
        # A skipped row is only final when no UI renderer could improve it.
        return
    offset = 0
    if existing and size > existing[3] and existing[3] > 0:
        # Re-hashing a multi-hundred-MB prefix on every append dominated the
        # build. Verify the indexed boundary instead: O(64 KB) per append.
        try:
            if _hash_tail(resolved, existing[3]) == existing[7]:
                offset = existing[3]
        except OSError:
            offset = 0
    if offset == 0:
        _drop(db, key, has_fts=has_fts)
        docs = 0
    else:
        docs = int(existing[5] or 0)
    with open_events(resolved) as handle:
        handle.seek(offset)
        while True:
            start = handle.tell()
            raw = handle.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):
                raise ValueError("history source has an unfinished line")
            try:
                event = json.loads(raw.decode("utf-8", errors="replace"))
            except (TypeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            if str(event.get("type") or "") == "runtime_snapshot_compacted":
                rows = (event.get("payload") or {}).get("ui_events")
                if render_ui is None or not isinstance(rows, list):
                    # Without a UI renderer the raw scan keeps this dialogue.
                    _drop(db, key, has_fts=has_fts)
                    db.execute(
                        "INSERT OR REPLACE INTO files VALUES(?,?,?,?,0,'',0,1,'')",
                        (key, size, mtime, ctime),
                    )
                    return
                # A snapshot is the compacted session's only dialogue: index
                # each retained row, pointing at the whole line for verification.
                _drop(db, key, has_fts=has_fts)
                docs = 0
                seq = int(event.get("seq") or 0)
                for ui_index, ui_row in enumerate(rows):
                    if not isinstance(ui_row, dict):
                        continue
                    content = render_ui(ui_row)
                    if not content:
                        continue
                    folded = content.casefold()
                    cursor = db.execute(
                        "INSERT INTO docs(path,start,end,ref,folded,content) VALUES(?,?,?,?,?,?)",
                        (key, start, start + len(raw), f"{seq}:{ui_index}", folded, content),
                    )
                    if has_fts:
                        db.execute(
                            "INSERT INTO docs_fts(rowid,folded) VALUES(?,?)",
                            (cursor.lastrowid, folded),
                        )
                    docs += 1
                continue
            ref, content = render(event)
            if not content:
                continue
            folded = content.casefold()
            cursor = db.execute(
                "INSERT INTO docs(path,start,end,ref,folded,content) VALUES(?,?,?,?,?,?)",
                (key, start, start + len(raw), str(ref), folded, None),
            )
            if has_fts:
                db.execute("INSERT INTO docs_fts(rowid,folded) VALUES(?,?)", (cursor.lastrowid, folded))
            docs += 1
        offset = handle.tell()
    # Guard against concurrent replacement/truncation while reading.
    after_size, after_mtime, after_ctime = _stamp(resolved)
    if after_size != offset:
        raise ValueError("history source changed during indexing")
    db.execute(
        "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,'',?,0,?)",
        (key, after_size, after_mtime, after_ctime, offset, docs, _hash_tail(resolved, offset)),
    )


def _build(root, path: Path, render, render_ui=None, db=None) -> None:
    resolved_root = _norm_root(root)
    resolved_path = _norm_path(path)
    try:
        if db is None:
            with closing(_connect(resolved_root)) as own, own:
                _index_file(own, resolved_path, render, render_ui)
        else:
            _index_file(db, resolved_path, render, render_ui)
            db.commit()
    except (OSError, ValueError, sqlite3.Error) as exc:
        if db is not None:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
        logger.debug("Global history index skipped a source (%s)", type(exc).__name__, exc_info=True)
    except Exception:
        if db is not None:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
        logger.debug("Global history index worker skipped a source", exc_info=True)
    finally:
        with _guard:
            _pending.discard((str(resolved_root), str(resolved_path)))


def _close_worker_db(db: Optional[sqlite3.Connection]) -> None:
    if db is None:
        return
    try:
        db.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except sqlite3.Error:
        pass
    try:
        db.close()
    except sqlite3.Error:
        pass


def _work() -> None:
    db: Optional[sqlite3.Connection] = None
    current_root: Optional[Path] = None
    while True:
        try:
            item_root, path, render, render_ui = _queue.get(timeout=_WORKER_IDLE_SECONDS)
        except queue.Empty:
            # Release the DB handle and checkpoint WAL when idle so files are
            # never held open across tests or root changes.
            _close_worker_db(db)
            db = None
            current_root = None
            continue
        try:
            if db is not None and current_root != item_root:
                _close_worker_db(db)
                db = None
                current_root = None
            if db is None:
                try:
                    db = _connect(item_root)
                    current_root = item_root
                except (OSError, sqlite3.Error):
                    logger.debug("Global history index unavailable", exc_info=True)
                    with _guard:
                        _pending.discard((str(item_root), str(path)))
                    continue
            _build(item_root, path, render, render_ui, db=db)
        finally:
            _queue.task_done()


def warm(root, entries, *, budget_bytes: int = 200 * 1024 * 1024) -> int:
    """Queue files lacking a current projection, newest first, bounded by bytes."""
    global _worker
    resolved_root = _norm_root(root)
    known: dict[str, tuple[int, int, int]] = {}
    try:
        db = _connect_ro(resolved_root)
        if db is not None:
            with closing(db):
                known = {
                    path: (size, mtime, ctime)
                    for path, size, mtime, ctime in db.execute(
                        "SELECT path,size,mtime,ctime FROM files WHERE skipped=0"
                    )
                }
    except (OSError, sqlite3.Error):
        known = {}
    queued = total = 0
    for raw_path, render, render_ui in entries:
        if total >= budget_bytes:
            break
        try:
            path = _norm_path(raw_path)
            stamp = _stamp(path)
        except OSError:
            continue
        if known.get(str(path)) == stamp:
            continue
        size = stamp[0]
        if size > _SKIP_BYTES:
            continue
        total += size
        pending_key = (str(resolved_root), str(path))
        with _guard:
            if pending_key in _pending or len(_pending) >= 256:
                continue
            _pending.add(pending_key)
            try:
                _queue.put_nowait((resolved_root, path, render, render_ui))
            except queue.Full:
                _pending.discard(pending_key)
                break
            if _worker is None or not _worker.is_alive():
                _worker = threading.Thread(target=_work, name="history-global-index", daemon=True)
                _worker.start()
        queued += 1
    return queued


def indexed_paths(root) -> set[str]:
    """Paths whose projection matches the file on disk right now."""
    ready: set[str] = set()
    try:
        db = _connect_ro(root)
        if db is None:
            return ready
        with closing(db):
            rows = db.execute("SELECT path,size,mtime,ctime,skipped FROM files").fetchall()
    except (OSError, sqlite3.Error):
        return ready
    for path, size, mtime, ctime, skipped in rows:
        if skipped:
            continue
        try:
            resolved = _norm_path(path)
            if _stamp(resolved) == (size, mtime, ctime):
                ready.add(str(resolved))
        except OSError:
            continue
    return ready


def path_is_indexed(root, path) -> bool:
    """True when this one file has a current projection and is not skipped."""
    try:
        resolved = _norm_path(path)
        stamp = _stamp(resolved)
    except OSError:
        return False
    try:
        db = _connect_ro(root)
        if db is None:
            return False
        with closing(db):
            row = db.execute(
                "SELECT size,mtime,ctime,skipped FROM files WHERE path=?", (str(resolved),)
            ).fetchone()
    except (OSError, sqlite3.Error):
        return False
    return bool(row) and not row[3] and (row[0], row[1], row[2]) == stamp


def warm_recent(
    sessions_dir,
    *,
    budget_bytes: int = 512 * 1024 * 1024,
    limit: int = 400,
) -> int:
    """Queue the newest sessions once, bounded by total bytes."""
    from history_context import _archive_renderer, _render_event_row, _ui_row_text

    root = _norm_root(sessions_dir)
    candidates: list[tuple[int, Path]] = []
    try:
        for pattern in ("*/events.jsonl", "*/history_context_archives/*.jsonl"):
            for path in root.glob(pattern):
                try:
                    resolved = path.resolve()
                    candidates.append((resolved.stat().st_mtime_ns, resolved))
                except OSError:
                    continue
    except OSError:
        return 0
    candidates.sort(reverse=True)
    entries = []
    for _modified, path in candidates[:limit]:
        if path.parent.name == "history_context_archives":
            entries.append((path, _archive_renderer(path), None))
        else:
            entries.append((path, _render_event_row, _ui_row_text))
    return warm(root, entries, budget_bytes=budget_bytes)


def search(
    root,
    terms,
    *,
    limit: int,
    path: str | None = None,
    allowed_paths: Optional[Iterable[str]] = None,
    exclude_archives: bool = False,
    order_by_mtime: bool = False,
) -> list[tuple[str, int, int, str, str, str | None]] | None:
    """Return candidates ``(path, start, end, ref, folded_text, stored_text)``."""
    term_list = [str(term) for term in (terms or ()) if str(term)]
    if not term_list:
        return []
    allowed: Optional[list[str]] = None
    if allowed_paths is not None:
        allowed = [str(_norm_path(p)) for p in allowed_paths]
        if not allowed:
            return []
    longest = max(term_list, key=len)
    try:
        db = _connect_ro(root)
        if db is None:
            return None
        with closing(db):
            use_fts = len(longest) >= 3 and _has_fts(db)
            args: list = []
            if use_fts:
                match = '"' + longest.replace('"', '""') + '"'
                query = (
                    "SELECT d.path,d.start,d.end,d.ref,d.folded,d.content FROM docs d "
                    "JOIN docs_fts f ON f.rowid=d.id"
                )
            else:
                # A trigram cannot answer two-character terms (common in Chinese);
                # scanning the folded column is still far cheaper than raw JSONL.
                query = "SELECT d.path,d.start,d.end,d.ref,d.folded,d.content FROM docs d"
            if order_by_mtime:
                query += " JOIN files fi ON fi.path=d.path"
            if allowed is not None:
                db.execute("CREATE TEMP TABLE IF NOT EXISTS _allowed(path TEXT PRIMARY KEY)")
                db.execute("DELETE FROM _allowed")
                db.executemany("INSERT OR IGNORE INTO _allowed(path) VALUES(?)", [(p,) for p in allowed])
                query += " JOIN _allowed a ON a.path=d.path"
            if use_fts:
                query += " WHERE docs_fts MATCH ?"
                args.append(match)
            else:
                query += " WHERE 1"
            if order_by_mtime:
                query += " AND fi.skipped=0"
            if exclude_archives:
                query += " AND d.ref NOT LIKE 'archive:%'"
            for term in term_list:
                query += " AND instr(d.folded,?)>0"
                args.append(term)
            if path is not None:
                query += " AND d.path=?"
                args.append(str(_norm_path(path)))
            if order_by_mtime:
                query += " ORDER BY fi.mtime DESC, d.id ASC LIMIT ?"
            else:
                query += " ORDER BY d.id LIMIT ?"
            args.append(max(1, int(limit)))
            return db.execute(query, args).fetchall()
    except (OSError, sqlite3.Error):
        logger.debug("Global history index query failed", exc_info=True)
        return None


def gc(root) -> int:
    """Forget projections whose source file disappeared."""
    removed = 0
    resolved_root = _norm_root(root)
    if not db_path(resolved_root).is_file():
        return 0
    try:
        with closing(_connect(resolved_root)) as db, db:
            has_fts = _has_fts(db)
            for (path,) in db.execute("SELECT path FROM files").fetchall():
                if Path(path).is_file():
                    continue
                _drop(db, path, has_fts=has_fts)
                db.execute("DELETE FROM files WHERE path=?", (path,))
                removed += 1
            try:
                db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except sqlite3.Error:
                pass
    except (OSError, sqlite3.Error):
        return removed
    return removed
