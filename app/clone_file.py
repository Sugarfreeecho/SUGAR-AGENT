"""Optional macOS copy-on-write into a caller-owned, new staging path."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import sys


def clone_file(source: Path, destination: Path) -> bool:
    """No in-place copies, hard links or overwrites. Caller owns the staging directory."""
    if sys.platform != "darwin":
        return False
    import ctypes

    try:
        info = source.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o7022):
            return False
        clone = ctypes.CDLL(None).clonefile
        clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        clone.restype = ctypes.c_int
        # CLONE_NOFOLLOW. Never retry a failure by linking the source.
        if clone(os.fsencode(source), os.fsencode(destination), 1) != 0:
            return False
    except (OSError, AttributeError):
        return False
    copied = destination.lstat()
    if (not stat.S_ISREG(copied.st_mode) or copied.st_uid != info.st_uid
            or copied.st_nlink != 1 or copied.st_ino == info.st_ino
            or copied.st_size != info.st_size or copied.st_mode != info.st_mode):
        raise OSError("Unexpected cloned file identity")
    return True
