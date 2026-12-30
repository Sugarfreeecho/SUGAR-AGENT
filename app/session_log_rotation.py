"""Optional, single-writer gzip generations for the existing session logger."""
import gzip
from hashlib import sha256
from logging.handlers import RotatingFileHandler as StandardHandler
import os
from pathlib import Path
import stat
import sys
import tempfile
import zlib


def _identity(info):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("unsafe log generation")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _copy_hash(reader, writer=None):
    digest = sha256()
    for block in iter(lambda: reader.read(128 * 1024), b""):
        digest.update(block)
        if writer is not None:
            writer.write(block)
    return digest.digest()


class RotatingFileHandler(StandardHandler):
    """Keep old raw backups and move overflow out of the numbered gzip window."""

    def doRollover(self):
        if (os.getenv("SUGARAGENT_SESSION_LOG_GZIP") != "1" or self.backupCount < 1
                or self.stream is None):
            return super().doRollover()
        source = Path(self.baseFilename)

        def generation(index):
            return Path(f"{source}.{index}.gz")

        try:
            self.stream.flush()
            original = _identity(os.fstat(self.stream.fileno()))
            self.stream.close()
            self.stream = None
            with tempfile.TemporaryDirectory(dir=source.parent, prefix=".session-rotate-") as temp:
                archive = Path(temp) / "verified.gz"
                if _identity(source.lstat()) != original:
                    raise OSError("log changed before rotation")
                with source.open("rb") as reader, archive.open("xb") as out:
                    if _identity(os.fstat(reader.fileno())) != original:
                        raise OSError("log changed during rotation")
                    with gzip.GzipFile(filename="", mode="wb", compresslevel=1,
                                       fileobj=out, mtime=0) as packed:
                        expected = _copy_hash(reader, packed)
                    out.flush()
                    os.fsync(out.fileno())
                archive.chmod(0o600)
                with gzip.open(archive, "rb") as reader:
                    if _copy_hash(reader) != expected:
                        raise OSError("archive verification failed")
                if _identity(source.lstat()) != original:
                    raise OSError("log changed after rotation")
                # Refuse redirects before moving anything, including the oldest
                # slot and the destination of a one-generation rotation.
                slots = [generation(i) for i in range(1, self.backupCount + 1)]
                existing = {p: _identity(p.lstat()) for p in slots if os.path.lexists(p)}
                for i in reversed(range(len(slots))):
                    older = slots[i]
                    if older not in existing:
                        continue
                    if _identity(older.lstat()) != existing[older]:
                        raise OSError("generation changed")
                    if i + 1 == len(slots):
                        saved = Path(tempfile.mkdtemp(dir=source.parent, prefix=".session-saved-"))
                        target = saved / older.name
                    else:
                        target = slots[i + 1]
                    # Exclusive publication, including on filesystems where
                    # rename silently overwrites an unexpected destination.
                    os.link(older, target, follow_symlinks=False)
                    older.unlink()
                os.link(archive, slots[0])
                if _identity(source.lstat()) != original:
                    raise OSError("log changed after publication")
                source.unlink()
        except (OSError, EOFError, zlib.error) as error:
            # Don't lose the record that triggered rollover or retry per record.
            # Reopening the handler restores normal rotation.
            self.maxBytes = 0
            print(f"session log rotation deferred ({type(error).__name__})", file=sys.stderr)
        finally:
            if self.stream is None and not self.delay:
                self.stream = self._open()
