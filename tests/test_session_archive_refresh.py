from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SESSION_MANAGEMENT = ROOT / "frontend/src/app/modules/session-management.js"
SESSION_RENDERERS = ROOT / "frontend/src/app/state/session-renderers.js"


def test_unarchive_updates_cached_row_and_refreshes_archive_directory():
    source = SESSION_MANAGEMENT.read_text(encoding="utf-8")

    optimistic_start = source.index("function applyOptimisticSessionUpdate(sessionId, patch) {")
    optimistic_end = source.index("// Event count cache", optimistic_start)
    optimistic_body = source[optimistic_start:optimistic_end]
    assert "sessionStore.get(sid) || (sessionStore.archivedLoaded" in optimistic_body
    assert "sessionStore.archivedSessions || []" in optimistic_body
    assert "String(session.id) === sid" in optimistic_body

    archive_handler_start = source.index("async function toggleSessionArchivedFromMenu(sess) {")
    archive_handler_end = source.index("async function renameSessionFromMenu(sess) {", archive_handler_start)
    archive_handler = source[archive_handler_start:archive_handler_end]
    assert "await refreshSingleSessionRow(sess.id);" in archive_handler
    assert "if (!nextArchived && sessionStore.archivedLoaded)" in archive_handler
    assert (
        "await loadArchivedSessions({ background: true, refresh: true, forceRender: true });"
        in archive_handler
    )


def test_archive_load_more_auto_triggers_near_sidebar_bottom():
    source = SESSION_RENDERERS.read_text(encoding="utf-8")

    auto_start = source.index("function maybeAutoLoadMoreArchivedSessions() {")
    auto_end = source.index("function renderSessionTitleFromStore()", auto_start)
    auto_loader = source[auto_start:auto_end]

    assert "ARCHIVED_AUTO_LOAD_BOTTOM_PX = 32" in source
    assert "sessionStore.archivedLoaded" in auto_loader
    assert "sessionStore.hasMoreArchivedSessions()" in auto_loader
    assert "archiveSection.classList.contains('is-collapsed')" in auto_loader
    assert "sessionsList.scrollHeight - sessionsList.scrollTop - sessionsList.clientHeight" in auto_loader
    assert "loadBtn.click();" in auto_loader
    assert (
        "sessionsList.addEventListener('scroll', maybeAutoLoadMoreArchivedSessions, { passive: true });"
        in auto_loader
    )
    assert "requestAnimationFrame(maybeAutoLoadMoreArchivedSessions);" in source


def test_archived_session_count_and_auto_archive_exclude_draft_sessions(tmp_path):
    import sys

    sys.path.insert(0, str(ROOT / "app"))
    from agent_harness import SessionManager

    manager = SessionManager.__new__(SessionManager)
    manager._auto_archive_last_check = 10**12
    manager._auto_archive_check_lock = __import__("threading").Lock()
    manager.AUTO_ARCHIVE_CHECK_INTERVAL_SEC = 60.0
    manager.index = [
        {"id": "live-1", "archived": False, "draft": False},
        {"id": "arch-1", "archived": True, "draft": False},
        {"id": "arch-2", "archived": True},
        {"id": "arch-draft", "archived": True, "draft": True},
    ]

    assert manager.archived_session_count() == 2


def test_auto_archive_stale_sessions_skips_draft_entries(tmp_path):
    import sys
    import threading
    from datetime import datetime, timedelta, timezone

    sys.path.insert(0, str(ROOT / "app"))
    from agent_harness import SessionManager

    old_ts = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat().replace("+00:00", "Z")
    manager = SessionManager.__new__(SessionManager)
    manager._auto_archive_last_check = 0.0
    manager._auto_archive_check_lock = threading.Lock()
    manager.AUTO_ARCHIVE_CHECK_INTERVAL_SEC = 60.0
    manager.AUTO_ARCHIVE_AFTER_DAYS = 30
    manager.sessions_dir = tmp_path
    manager._runtime_v2_primary = lambda: False
    manager._session_entry_with_activity = lambda row: row
    manager._get_metadata_path = lambda sid: tmp_path / f"{sid}.json"
    manager._session_metadata_lock = lambda _sid: threading.Lock()
    manager._load_metadata_unlocked = lambda _sid: {}
    saved = []
    manager._save_metadata_unlocked = lambda sid, meta: saved.append((sid, dict(meta)))
    manager._save_index = lambda: None
    manager._notify_session_state_changed = lambda *_args, **_kwargs: None

    (tmp_path / "stale-draft.json").write_text("{}", encoding="utf-8")
    (tmp_path / "stale-real.json").write_text("{}", encoding="utf-8")
    manager.index = [
        {"id": "stale-draft", "archived": False, "draft": True, "updated_at": old_ts},
        {"id": "stale-real", "archived": False, "draft": False, "updated_at": old_ts},
    ]

    manager._auto_archive_stale_sessions()

    assert manager.index[0]["archived"] is False
    assert manager.index[1]["archived"] is True
    assert [sid for sid, _ in saved] == ["stale-real"]
    assert manager.archived_session_count() == 1

