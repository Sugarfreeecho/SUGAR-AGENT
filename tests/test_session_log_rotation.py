import gzip
import logging
from pathlib import Path

import pytest
from tests.test_setup_logging_metadata_only import harness  # noqa: F401


def test_session_log_compression_round_trips_and_honors_window(harness, monkeypatch):
    module, directory = harness
    monkeypatch.setenv("SUGARAGENT_SESSION_LOG_GZIP", "1")
    monkeypatch.setattr(module, "LOG_BACKUP_COUNT", 2)
    path = Path(module.setup_logging("never disclose prompt", "abcd1234-0000"))
    handler = module.logger.handlers[0]
    assert isinstance(handler, logging.handlers.RotatingFileHandler)
    legacy = directory / (path.name + ".1")
    legacy.write_bytes(b"legacy")
    for i in range(3):
        module.logger.info("job=%d", i)
        handler.flush()
        previous = path.read_bytes()
        handler.doRollover()
        assert gzip.decompress(Path(str(path) + ".1.gz").read_bytes()) == previous
        assert b"never disclose prompt" not in previous
    assert legacy.read_bytes() == b"legacy"
    assert len(list(directory.glob("*.gz"))) == 2
    assert b"job=1" in gzip.decompress(Path(str(path) + ".2.gz").read_bytes())
    saved, = directory.glob(".session-saved-*/*.gz")
    assert b"job=0" in gzip.decompress(saved.read_bytes())
    monkeypatch.delenv("SUGARAGENT_SESSION_LOG_GZIP")
    reopened = module.setup_logging("anything", "abcd1234-0000")
    assert reopened == path
    assert path.exists()


def test_failed_archive_does_not_drop_current_record(harness, monkeypatch):
    module, directory = harness
    monkeypatch.setenv("SUGARAGENT_SESSION_LOG_GZIP", "1")
    path = Path(module.setup_logging("hello", "abcd5678-0000"))
    handler = module.logger.handlers[0]
    previous = path.read_bytes()
    handler.maxBytes = 1

    def full(*args, **kwargs):
        raise OSError("simulated disk full")

    monkeypatch.setattr(gzip, "GzipFile", full)
    module.logger.info("latest")
    handler.flush()
    assert path.read_bytes().startswith(previous)
    assert b"latest" in path.read_bytes()
    assert not list(directory.glob("*.gz"))
    assert not list(directory.glob("*.tmp"))


def test_link_in_last_slot_stops_rotation_without_overwriting(harness, monkeypatch):
    module, directory = harness
    monkeypatch.setenv("SUGARAGENT_SESSION_LOG_GZIP", "1")
    monkeypatch.setattr(module, "LOG_BACKUP_COUNT", 1)
    path = Path(module.setup_logging("hello", "bbbc5678-0000"))
    handler = module.logger.handlers[0]
    before = path.read_bytes()
    target = directory / "unrelated"
    target.write_bytes(b"preserve")
    slot = Path(str(path) + ".1.gz")
    try:
        slot.symlink_to(target)
    except OSError:
        pytest.skip("requires symlink support")
    handler.maxBytes = 1
    module.logger.info("latest")
    assert slot.is_symlink() and target.read_bytes() == b"preserve"
    assert path.read_bytes().startswith(before) and b"latest" in path.read_bytes()
