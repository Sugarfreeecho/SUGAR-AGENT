"""Compare active readers against an independently retained JSONL, always offline."""
import concurrent.futures
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid
import zipfile

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="private POSIX archive trial")
FLAG = "SUGARAGENT_COLD_HISTORY"
ROOT = "SUGARAGENT_COLD_HISTORY_DIR"


@pytest.fixture
def trial(monkeypatch, tmp_path):
    import event_archive as archive
    from runtime_v2 import SessionEventLog
    root = tmp_path / "cold"
    root.mkdir(mode=0o700)
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(ROOT, str(root))
    log = SessionEventLog(tmp_path / "sessions")
    return log, root, archive


def populate(log, sid="s"):
    log.append(sid, "user_turn_committed", {"content": "cold needle 冷段"})
    log.append(sid, "assistant_final_committed", {"content": "reply"})
    log.append_batch(sid, [{"type": "run_heartbeat", "payload": {"padding": "x" * 4096}}
                           for _ in range(430)])
    return log.event_path(sid)


def test_cli_round_trip_seek_append_concurrency_and_switch_off(trial, monkeypatch, tmp_path):
    from runtime_v2 import RuntimeHistoryOps, RuntimeProjector
    log, root, archive = trial
    source = populate(log)
    data = source.read_bytes()
    baseline = log.read_all("s")
    base = RuntimeHistoryOps(log.root)._source_snapshot_at_seq("s", 2)
    cmd = [sys.executable, "-m", "scripts.event_archive"]
    report = json.loads(subprocess.check_output([*cmd, "seal", source, root]))
    assert report["segments"] >= 3 and report["sha256"] == hashlib.sha256(data).hexdigest()
    sealed = Path(report["archive"])
    meta = json.loads((sealed / "manifest.json").read_bytes())
    with archive.open_events(source) as fh:
        assert isinstance(fh.raw, archive._ColdReader)
        for segment in meta["segments"][1:]:
            start = segment["offset"] - 13
            fh.seek(start)
            assert fh.read(75) == data[start:start + 75]
            assert fh.tell() == start + 75
        fh.seek(-133, os.SEEK_END)
        assert fh.read() == data[-133:]
    assert RuntimeProjector().project(log.read_all("s")) == RuntimeProjector().project(baseline)
    assert RuntimeHistoryOps(log.root)._source_snapshot_at_seq("s", 2) == base
    RuntimeHistoryOps(log.root).create_reference_branch("branch", "s", 2)
    assert log.read_all("branch")
    log.append("s", "message_user", {"content": "newer than sealed snapshot"})
    assert log.read_latest("s", 1)[0].seq == 433
    assert [x.seq for x in log.read_by_seqs("s", [1, 67, 432, 433])] == [1, 67, 432, 433]
    assert log.read_after_seq("s", 431, end_offset=len(data)) == [baseline[-1]]
    assert log.read_tail_window("s", max_bytes=10**7)[0][:-1] == baseline
    def check(i):
        return [event.seq for event in log.read_by_seqs("s", [i, 433])]
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        assert list(pool.map(check, range(1, 51))) == [[n, 433] for n in range(1, 51)]
    restored = tmp_path / "recovered.jsonl"
    subprocess.run([*cmd, "restore", sealed, restored], check=True)
    assert restored.read_bytes() == data
    monkeypatch.delenv(FLAG)
    with pytest.raises(PermissionError):
        archive.seal_for_reads(source, root)
    with archive.open_events(source) as fh:
        assert not isinstance(fh.raw, archive._ColdReader)
    assert log.read_all("s")[-1].seq == 433
    assert source.read_bytes().startswith(data)


@pytest.mark.parametrize("damage", ["forged", "broken", "missing", "stale", "redirect", "bad-index", "unsafe"])
def test_bad_or_stale_segment_does_not_change_facts(trial, damage):
    log, root, archive = trial
    source = populate(log)
    meta = archive.seal_for_reads(source, root)
    folder = archive.archive_path(source, root)
    segment = folder / "00000000.jsonl.gz"
    if damage == "forged":
        # Even a self-consistent, forged manifest and segment cannot supply facts.
        raw = gzip.decompress(segment.read_bytes()).replace(b"cold needle", b"fake needle")
        segment.write_bytes(gzip.compress(raw))
        meta["segments"][0].update(stored=segment.stat().st_size, sha256=hashlib.sha256(raw).hexdigest())
        meta["sha256"] = hashlib.sha256(source.read_bytes().replace(b"cold needle", b"fake needle")).hexdigest()
        (folder / "manifest.json").write_text(json.dumps(meta))
    elif damage == "stale":
        source.write_bytes(source.read_bytes().replace(b"cold needle", b"real needle"))
    elif damage == "missing":
        segment.rename(folder / "quarantined")
    elif damage == "broken":
        segment.write_bytes(b"x" * segment.stat().st_size)
    elif damage == "redirect":
        segment.rename(folder / "redirect")
        segment.symlink_to(folder / "redirect")
    elif damage == "unsafe":
        folder.chmod(0o755)
    else:
        meta["segments"][1]["offset"] += 1
        (folder / "manifest.json").write_text(json.dumps(meta))
    with archive.open_events(source) as fh:
        assert fh.read() == source.read_bytes()
    assert "fake" not in log.read_all("s")[0].payload["content"]
    source.rename(source.with_suffix(".saved"))
    assert not log.read_all("s")
    with pytest.raises(FileNotFoundError):
        archive.open_events(source)


def test_search_visibility_attachments_export_and_repair(trial, monkeypatch, tmp_path):
    from tests.test_history_context import _SessionManager
    from tests.test_session_export import _FakeSessionManager
    from attachments.lifecycle import collect_references
    from attachments import LocalAttachmentStore
    import history_context as ctx
    import history_global_index as index
    import webui
    log, root, archive = trial
    sid = str(uuid.uuid4())
    identity = "sha256:" + "a" * 64
    log.append(sid, "session_meta", {"note": identity})
    path = populate(log, sid)
    archive.seal_for_reads(path, root)
    calls = []
    original = archive._segment
    def observed(*args):
        calls.append(args[-1])
        return original(*args)
    monkeypatch.setattr(archive, "_segment", observed)
    index._build(log.root, path, ctx._render_event_row)
    assert calls and index.search(log.root, ["needle"], limit=5)
    manager = _SessionManager(log.root)
    results = ctx.history_context(manager, sid, action="search", scope="current", query="needle")
    ref = results["results"][0]["ref"]
    assert "冷段" in ctx.history_context(manager, sid, action="read", scope="current", ref=ref)["content"]
    with pytest.raises(ValueError, match="another session"):
        ctx.history_context(manager, str(uuid.uuid4()), action="read", scope="current", ref=ref)
    calls.clear()
    assert identity in collect_references([path.parent]) and calls
    monkeypatch.setattr(webui, "session_manager", _FakeSessionManager(log.root))
    monkeypatch.setattr(webui, "get_attachment_store", lambda _: LocalAttachmentStore(tmp_path / "media"))
    packed, _ = webui._build_session_export_archive(sid)
    try:
        with zipfile.ZipFile(packed) as bundle:
            assert bundle.read(sid + "/events.jsonl") == path.read_bytes()
            assert not any(name.endswith(".gz") for name in bundle.namelist())
    finally:
        packed.unlink()
    with path.open("ab") as output:
        output.write(b"{malformed\n")
    assert log.repair(sid)["dropped"] == 1
    assert log.read_all(sid)[-1].seq == 433


def test_approval_and_uncertain_operation_survive_cold_replay(trial, monkeypatch):
    from runtime_v2.execution_journal import ExecutionJournal
    from human_interaction.service import HumanInteractionService, HumanInteractionValidationError
    from tests.test_execution_recovery import emit
    log, root, archive = trial
    journal = ExecutionJournal(log.root)
    log.append("s", "user_turn_committed", {"content": "work"}, run_id="r")
    args = {"path": "out.txt"}
    emit(journal, "tool_pending", tool_call_id="call", tool="write_file", args=args)
    emit(journal, "tool_execution_state", tool_call_id="call", executed=True, status="unknown")
    service = HumanInteractionService(log.root, path_resolver=log.session_dir)
    service.create_approval("s", approval_id="gate", run_id="r", tool_call_id="next",
                            metadata={"force_approval": True})
    log.append_batch("s", [{"type": "run_heartbeat", "payload": {"padding": "y" * 4096}}
                           for _ in range(360)])
    path = log.event_path("s")
    archive.seal_for_reads(path, root)
    monkeypatch.setattr(ExecutionJournal, "_cache", {})
    recovered = ExecutionJournal(log.root)
    assert recovered.uncertain_execution("s", "write_file", args)
    service = HumanInteractionService(log.root, path_resolver=log.session_dir)
    with pytest.raises(HumanInteractionValidationError):
        service.resolve_approval("s", "gate", "allow_session")
    result = service.resolve_approval("s", "gate", "deny")
    assert service.resolve_approval("s", "gate", "allow_once") == result
    assert sum(e.type == "approval_resolved" for e in log.read_all("s")) == 1
    assert recovered.uncertain_execution("s", "write_file", args)
