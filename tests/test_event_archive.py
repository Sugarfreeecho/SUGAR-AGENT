"""Offline round trips use real runtime writers and readers, never a live session."""
import json

import pytest
from runtime_v2 import RuntimeHistoryOps, RuntimeProjector, SessionEventLog


def fixture_log(root, count=400):
    log = SessionEventLog(root)
    log.append("s", "message_user", {"content": "提问"})
    log.append("s", "message_assistant_final", {"content": "原始答复"})
    log.append_batch("s", [{"type": "execution_recorded", "payload": {
        "content": "测试" * 720, "cursor": i}} for i in range(count)])
    return log


def test_sealed_segments_restore_exact_offsets_projection_branch_and_append(tmp_path):
    from scripts.event_archive import seal, restore, read_range
    src, dst = tmp_path / "src", tmp_path / "dst"
    log = fixture_log(src)
    path = log.event_path("s")
    original = path.read_bytes()
    archive = tmp_path / "cold"
    manifest = seal(path, archive)
    assert len(manifest["segments"]) > 2
    assert manifest["segments"][-1]["length"] >= 1024 ** 2
    assert manifest["segments"][-1]["stored"] == manifest["segments"][-1]["length"]
    for segment in manifest["segments"][1:]:
        start = segment["offset"] - 23
        assert read_range(archive, start, 73) == original[start:start + 73]
    target = SessionEventLog(dst)
    output = target.event_path("s")
    output.parent.mkdir(parents=True)
    restore(archive, output)
    assert original == path.read_bytes() == output.read_bytes()
    assert RuntimeProjector().project(log.read_all("s")) == RuntimeProjector().project(target.read_all("s"))
    assert RuntimeHistoryOps(src)._source_snapshot_at_seq("s", 2) == RuntimeHistoryOps(dst)._source_snapshot_at_seq("s", 2)
    RuntimeHistoryOps(dst).create_reference_branch("branch", "s", 2)
    assert target.read_all("branch")
    assert target.append("s", "message_user", {"content": "next"}).seq == 403
    with pytest.raises(FileExistsError):
        restore(archive, output)
    assert target.read_all("s")[-1].seq == 403
    with pytest.raises(FileExistsError):
        seal(path, archive)


@pytest.mark.parametrize("damage", ["gzip", "tail", "absent", "link", "offset", "version", "seq", "hash"])
def test_fault_never_publishes_a_partial_rollback(tmp_path, damage):
    import os
    from scripts.event_archive import seal, restore
    archive, target = tmp_path / "sealed", tmp_path / "out.jsonl"
    source = fixture_log(tmp_path).event_path("s")
    before = source.read_bytes()
    meta = seal(source, archive)
    first = archive / "00000000.jsonl.gz"
    tail = archive / "tail.jsonl"
    if damage == "absent":
        first.rename(archive / "saved")
    elif damage in ("gzip", "tail"):
        path = first if damage == "gzip" else tail
        path.write_bytes(path.read_bytes()[:-4])
    elif damage == "link":
        if os.name == "nt":
            pytest.skip("symlink privilege")
        first.rename(archive / "saved")
        first.symlink_to(archive / "saved")
    else:
        if damage == "offset":
            meta["segments"][1]["offset"] += 1
        elif damage == "seq":
            meta["segments"][0]["last"] -= 1
        elif damage == "hash":
            meta["sha256"] = "0" * 64
        else:
            meta["version"] += 1
        (archive / "manifest.json").write_text(json.dumps(meta))
    with pytest.raises((ValueError, OSError, EOFError)):
        restore(archive, target)
    assert not target.exists()
    assert source.read_bytes() == before


def test_short_log_and_incomplete_source(tmp_path):
    from scripts.event_archive import seal, restore
    source = fixture_log(tmp_path, 0).event_path("s")
    meta = seal(source, tmp_path / "archive")
    assert len(meta["segments"]) == 1
    restore(tmp_path / "archive", tmp_path / "out.jsonl")
    assert (tmp_path / "out.jsonl").read_bytes() == source.read_bytes()
    with source.open("ab") as stream:
        stream.write(b'{"seq":3')
    with pytest.raises(ValueError):
        seal(source, tmp_path / "bad")
    assert not (tmp_path / "bad" / "manifest.json").exists()
