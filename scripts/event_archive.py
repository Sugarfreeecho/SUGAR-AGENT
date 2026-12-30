"""Offline prototype for immutable copies of events.jsonl. No online reader switch.

Never compact, delete or append to the input. Only a complete, verified manifest
is a publication. Callers must retain the original until a full restore and
application replay have both succeeded. Unsupported lines abort conversion.
"""
from __future__ import annotations

import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile

_COLD = 256 * 1024
_TAIL = 1024 * 1024
_LINE = 64 * 1024 * 1024


def _identity(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("expected plain file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _seq(line):
    if len(line) > _LINE or not line.endswith(b"\n"):
        raise ValueError("unsupported or partial event")
    row = json.loads(line)
    if not isinstance(row, dict) or not row.get("type") or type(row.get("seq")) is not int:
        raise ValueError("missing event metadata")
    return row["seq"]


def _filename(index, tail):
    return "tail.jsonl" if tail else f"{index:08d}.jsonl.gz"


def _write(path, content):
    with path.open("xb") as out:
        out.write(content)
        out.flush()
        os.fsync(out.fileno())


def _check_index(manifest):
    rows = manifest.get("segments")
    if manifest.get("version") != 1 or not isinstance(rows, list) or not rows:
        raise ValueError("unknown or empty event archive")
    offset = last = 0
    for row in rows:
        if (row["offset"] != offset or not 0 < row["length"] <= _LINE + _TAIL
                or not last < row["first"] <= row["last"]):
            raise ValueError("invalid segment boundary")
        offset += row["length"]
        last = row["last"]
    if offset != manifest["length"] or rows[-1]["length"] < min(_TAIL, offset):
        raise ValueError("incomplete archive")
    return rows


def _load(archive):
    if archive.is_symlink():
        raise ValueError("redirected archive")
    path = archive / "manifest.json"
    _identity(path)
    data = json.loads(path.read_bytes())
    _check_index(data)
    return data


def _segment(archive, rows, index):
    tail = index == len(rows) - 1
    path = archive / _filename(index, tail)
    row = rows[index]
    if _identity(path)[2] != row["stored"]:
        raise ValueError("stored length mismatch")
    with (path.open("rb") if tail else gzip.open(path, "rb")) as stream:
        content = stream.read(row["length"] + 1)
    if len(content) != row["length"] or sha256(content).hexdigest() != row["sha256"]:
        raise ValueError("invalid segment")
    return content


def _verify(archive, manifest, output=None):
    rows = _check_index(manifest)
    digest = sha256()
    last = 0
    for index, row in enumerate(rows):
        block = _segment(archive, rows, index)
        for pos, line in enumerate(block.splitlines(keepends=True)):
            seq = _seq(line)
            if (pos == 0 and seq != row["first"]) or seq <= last:
                raise ValueError("event order mismatch")
            last = seq
        if last != row["last"]:
            raise ValueError("sequence mismatch")
        digest.update(block)
        if output is not None:
            output.write(block)
    if digest.hexdigest() != manifest["sha256"]:
        raise ValueError("incorrect original digest")


def seal(source: Path, archive: Path) -> dict:
    """Seal whole lines. Keep at least 1 MiB of uncompressed tail, or the entire file."""
    before = _identity(source)
    archive.mkdir(mode=0o700, exist_ok=False)
    total = before[2]
    manifest = {"version": 1, "length": total, "segments": []}
    digest = sha256()
    rows = manifest["segments"]
    offset = first = last = 0
    block = bytearray()

    def emit(tail):
        nonlocal offset
        packed = block if tail else gzip.compress(block, compresslevel=1, mtime=0)
        _write(archive / _filename(len(rows), tail), packed)
        rows.append(dict(offset=offset, length=len(block), first=first, last=last,
                         stored=len(packed), sha256=sha256(block).hexdigest()))
        offset += len(block)
        block.clear()

    with source.open("rb") as reader:
        for line in iter(lambda: reader.readline(_LINE + 1), b""):
            seq = _seq(line)
            if seq <= last:
                raise ValueError("out of order")
            if block and offset + len(block) <= total - _TAIL < offset + len(block) + len(line):
                emit(False)
            if not block:
                first = seq
            last = seq
            digest.update(line)
            block.extend(line)
            if len(block) >= _COLD and offset + len(block) <= total - _TAIL:
                emit(False)
    if not block or before != _identity(source):
        raise ValueError("empty or changed source")
    emit(True)
    manifest["sha256"] = digest.hexdigest()
    _verify(archive, manifest)
    if before != _identity(source):
        raise ValueError("source changed during verification")
    temp = archive / ".manifest.tmp"
    _write(temp, json.dumps(manifest, separators=(",", ":")).encode())
    os.replace(temp, archive / "manifest.json")
    return manifest


def read_range(archive: Path, offset: int, length: int) -> bytes:
    """Validate the index and each touched segment before returning logical bytes."""
    manifest = _load(archive)
    end = offset + length
    if min(offset, length) < 0 or end > manifest["length"]:
        raise ValueError("invalid byte range")
    rows = manifest["segments"]
    result = bytearray()
    for i, row in enumerate(rows):
        start = row["offset"]
        if start >= end:
            break
        if start + row["length"] > offset:
            result.extend(_segment(archive, rows, i)[max(0, offset - start):end - start])
    return bytes(result)


def restore(archive: Path, target: Path):
    """Publish a new JSONL only after complete verification. Never replace a log."""
    meta = _load(archive)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".restore-") as tmp:
        path = Path(tmp) / "events.jsonl"
        with path.open("xb") as out:
            _verify(archive, meta, out)
            out.flush()
            os.fsync(out.fileno())
        path.chmod(0o600)
        os.link(path, target)  # exclusive publish; staging name goes away on exit
