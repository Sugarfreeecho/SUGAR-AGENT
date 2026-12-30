"""Verified cold event segments with an optional read-through trial.

Never compact, delete or append to the input. Only a complete, verified manifest
is a publication. Callers must retain the original until a full restore and
application replay have both succeeded. Unsupported lines abort conversion.
"""
from __future__ import annotations

import gzip
from bisect import bisect_right
import io
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import tempfile
import zlib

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
    if not isinstance(manifest, dict):
        raise ValueError("invalid manifest")
    rows = manifest.get("segments")
    if manifest.get("version") != 1 or not isinstance(rows, list) or not rows:
        raise ValueError("unknown or empty event archive")
    offset = last = 0
    for row in rows:
        if (not isinstance(row, dict)
                or any(type(row.get(k)) is not int for k in ("offset", "length", "stored", "first", "last"))
                or row["offset"] != offset or not 0 < row["length"] <= _LINE + _TAIL
                or not 0 < row["stored"] <= _LINE + _TAIL + _COLD
                or not last < row["first"] <= row["last"]):
            raise ValueError("invalid segment boundary")
        offset += row["length"]
        last = row["last"]
    if (type(manifest.get("length")) is not int or offset != manifest["length"]
            or rows[-1]["length"] < min(_TAIL, offset)):
        raise ValueError("incomplete archive")
    return rows


def _load(archive):
    if archive.is_symlink():
        raise ValueError("redirected archive")
    path = archive / "manifest.json"
    if _identity(path)[2] > 8 * 1024 * 1024:
        raise ValueError("oversized manifest")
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
    encoded = json.dumps(manifest, separators=(",", ":")).encode()
    if len(encoded) > 8 * 1024 * 1024:
        raise ValueError("oversized manifest")
    _write(temp, encoded)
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


def _private_dir(path):
    info = path.lstat()
    if (not path.is_absolute() or path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode)
            or not hasattr(os, "getuid") or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("requires a private, absolute cold history root")


def archive_path(source: Path, root: Path) -> Path:
    _private_dir(root)
    if source.name != "events.jsonl" or source.is_symlink():
        raise ValueError("expected events.jsonl")
    path = source.resolve(strict=True)
    if root.is_relative_to(path.parent) or path.is_relative_to(root):
        raise ValueError("archive root must be separate from the session")
    return root / sha256(os.fsencode(path)).hexdigest()


def seal_for_reads(source: Path, root: Path):
    """Offline only. A new root selects a new generation without replacing old data."""
    if os.getenv("SUGARAGENT_COLD_HISTORY") != "1":
        raise PermissionError("cold history trial is disabled")
    return seal(source, archive_path(source, root))


_INVALID = (OSError, ValueError, KeyError, TypeError, EOFError, zlib.error, RecursionError, OverflowError)


class _ColdReader(io.RawIOBase):
    """Seekable logical JSONL with a raw, appendable tail.

    The manifest is untrusted. Match each cold segment against the open
    authoritative descriptor before serving it, even when the gzip digest
    matches. A forged approval, a repair or a stale copy must never win.
    Retain at most the current decoded segment. No shared cursor or cache.
    """

    def __init__(self, source, archive, rows):
        self.source = source
        self.archive = archive
        self.rows = rows
        self.starts = [row["offset"] for row in rows]
        self.index = None
        self.block = b""

    def readable(self):
        return True

    def seekable(self):
        return True

    def fileno(self):
        return self.source.fileno()

    def tell(self):
        return self.source.tell()

    def seek(self, offset, whence=os.SEEK_SET):
        return self.source.seek(offset, whence)

    def readinto(self, buffer):
        start = self.tell()
        index = bisect_right(self.starts, start) - 1
        if 0 <= index < len(self.rows) - 1:
            row = self.rows[index]
            if self.index != index:
                try:
                    block = _segment(self.archive, self.rows, index)
                    self.source.seek(row["offset"])
                    if self.source.read(row["length"]) != block:
                        raise ValueError("archive differs from current event log")
                except _INVALID:
                    self.starts = []  # abandon this archive, never skip a fact
                    self.source.seek(start)
                else:
                    self.index, self.block = index, block
            if self.starts:
                relative = start - row["offset"]
                count = min(len(buffer), len(self.block) - relative)
                buffer[:count] = memoryview(self.block)[relative:relative + count]
                self.source.seek(start + count)
                return count
        return self.source.readinto(buffer)

    def close(self):
        self.source.close()
        super().close()


def open_events(path, *, buffering=-1):
    """Open the original first. Never discover sessions through an archive."""
    path = Path(path)
    source = path.open("rb", buffering=buffering)
    if path.name != "events.jsonl" or os.getenv("SUGARAGENT_COLD_HISTORY") != "1":
        return source
    try:
        archive = archive_path(path, Path(os.environ["SUGARAGENT_COLD_HISTORY_DIR"]))
        _private_dir(archive)
        manifest = _load(archive)
        if manifest["length"] <= os.fstat(source.fileno()).st_size and len(manifest["segments"]) > 1:
            reader = _ColdReader(source, archive, manifest["segments"])
            return io.BufferedReader(reader, buffering if buffering > 0 else io.DEFAULT_BUFFER_SIZE)
    except _INVALID:
        pass
    return source


def open_text(path, *, errors="strict"):
    path = Path(path)
    if path.name != "events.jsonl" or os.getenv("SUGARAGENT_COLD_HISTORY") != "1":
        return path.open("r", encoding="utf-8", errors=errors)
    return io.TextIOWrapper(open_events(path), encoding="utf-8", errors=errors)
