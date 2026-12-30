"""End-to-end storage contracts with generated data only."""
from io import BytesIO
from pathlib import Path
import sqlite3

import pytest
from PIL import Image


@pytest.mark.parametrize("mode,color", [("RGB", (1, 2, 3)), ("RGBA", (1, 2, 3, 90))])
def test_source_sized_image_does_not_create_a_second_payload(tmp_path, mode, color):
    from attachments import LocalAttachmentStore, SaveImageAttachment, AttachmentError
    from attachments.types import ImageRequestPolicy

    store = LocalAttachmentStore(tmp_path)
    body = BytesIO()
    Image.new(mode, (80, 60), color).save(body, "PNG")
    ref = store.save_images_sync([SaveImageAttachment(body.getvalue(), "image/png")])[0]
    original = store.read_image_sync(ref)
    direct = store.read_request_image_sync(ref, ImageRequestPolicy())
    assert direct.data == original.data
    assert direct.media_type == ref["mediaType"] and direct.has_alpha == (mode == "RGBA")
    assert not list(store.cache_root.rglob("*"))
    resized = store.read_request_image_sync(ref, ImageRequestPolicy(max_pixels=400))
    assert resized.variant_id != direct.variant_id
    assert resized.width * resized.height <= 400
    assert any(path.is_file() and path.read_bytes() == resized.data for path in store.cache_root.rglob("*"))
    image_path = Path(store.image_host_path(ref))
    image_path.chmod(0o600)
    image_path.write_bytes(b"corrupt")
    with pytest.raises(AttachmentError, match="corrupt"):
        store.read_request_image_sync(ref, ImageRequestPolicy())


def test_external_index_is_separate_and_reversible(tmp_path, monkeypatch):
    import history_global_index as index
    from runtime_v2 import SessionEventLog
    log = SessionEventLog(tmp_path)
    render = lambda item: (str(item["seq"]), item["payload"]["content"])
    event_path = log.event_path("s")
    log.append("s", "assistant_final_committed", {"content": "历史 中文测试 needle"})
    key = "SUGARAGENT_HISTORY_INDEX_FORMAT"
    monkeypatch.setenv(key, "legacy")
    index._build(tmp_path, event_path, render)
    legacy = index.db_path(tmp_path)
    before = legacy.read_bytes()
    monkeypatch.delenv(key)
    assert index.db_path(tmp_path) == legacy
    monkeypatch.setenv(key, "external")
    assert index.db_path(tmp_path) != legacy
    index._build(tmp_path, event_path, render)
    assert index.search(tmp_path, ["中文"], limit=5)
    assert index.search(tmp_path, ["needle"], limit=5)
    log.append("s", "assistant_final_committed", {"content": "needle"})
    index._build(tmp_path, event_path, render)
    assert len(index.search(tmp_path, ["needle"], limit=5)) == 2
    db = sqlite3.connect(index.db_path(tmp_path))
    try:
        if index._has_fts(db):
            assert not db.execute("SELECT name FROM sqlite_master WHERE name='docs_fts_content'").fetchone()
            db.execute("INSERT INTO docs_fts(docs_fts,rank) VALUES('integrity-check',1)")
            db.commit()
    finally:
        db.close()
    assert legacy.read_bytes() == before
    monkeypatch.delenv(key)
    assert index.db_path(tmp_path) == legacy
    index._build(tmp_path, event_path, render)
    assert len(index.search(tmp_path, ["needle"], limit=5)) == 2
    monkeypatch.setenv(key, "external")
    event_path.rename(event_path.with_suffix(".saved"))
    assert index.gc(tmp_path) == 1
    assert not index.search(tmp_path, ["needle"], limit=5)
