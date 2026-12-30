"""Runtime-only defaults for the signed macOS interpreter, including shell jobs."""
import os
import sys
from pathlib import Path


def _configure():
    runtime = Path(sys.prefix).resolve().parent
    if (sys.flags.isolated or sys.prefix != sys.base_prefix
            or runtime.parts[-3:] != ("Contents", "Resources", "runtime")):
        return
    sys.dont_write_bytecode = True
    if sys.argv and Path(sys.argv[0]).resolve().is_relative_to(runtime / "app"):
        return
    root = Path.home() / "Library/Application Support/SugarAgent/runtime-data-v1"
    host = Path(os.getenv("AGENT_HOST_SITE_DIR") or root / "python-site")
    if not host.is_absolute() or host.resolve().is_relative_to(runtime.parents[2]):
        raise ValueError("invalid external Python dependency directory")
    # Don't propagate a pip target to newly created virtual environments.
    # The host sets up its own site (including .pth) after validating the profile.
    pip = any(a == "-m" and b == "pip" for a,b in zip(sys.orig_argv, sys.orig_argv[1:]))
    if pip or (sys.argv and Path(sys.argv[0]).name in ("pip", "pip3")):
        os.environ["PIP_TARGET"] = str(host)
    if root.resolve() == root and (root / ".layout.json").is_file() and root.stat().st_uid == os.getuid():
        for path in (root / "python-overlay", host):
            if path.is_dir() and not path.is_symlink() and str(path) not in sys.path:
                sys.path.append(str(path))


_configure()
