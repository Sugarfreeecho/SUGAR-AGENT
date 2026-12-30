"""Shared data layout for the signed macOS runtime. No imports from user sites."""
from __future__ import annotations

import contextlib
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

CODE = Path(__file__).resolve().parents[1]
PACKAGED = (sys.platform == "darwin" and CODE.parts[-3:] == ("Contents", "Resources", "runtime")
            and CODE.parents[2].suffix == ".app")
USER = Path.home() / "Library/Application Support/SugarAgent"
NAME = "runtime-data-v1"  # preserve existing absolute workspace and python-site paths
MARKER = ".sugaragent-profile"
LAYOUT = ".layout.json"
DATA = USER / NAME if PACKAGED else CODE
DIRECTORIES = ("workspace", "python-site", "python-overlay", "plugins", ".config", "app", "logs")
VERSION = b"v2\n"


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def inventory(root):
    """No symlink traversal. Bind file names, modes, bytes and link targets."""
    def fail(err):
        raise err
    h = hashlib.sha256()
    for directory, folders, names in os.walk(root, onerror=fail, followlinks=False):
        folders.sort()
        for name in sorted(names + folders):
            path = Path(directory) / name
            info = path.lstat()
            mode = info.st_mode
            if stat.S_ISREG(mode):
                value = sha(path)
            elif stat.S_ISLNK(mode):
                value = os.readlink(path)
            elif stat.S_ISDIR(mode):
                value = None
            else:
                raise ValueError(f"特殊文件需要手动确认: {path}")
            h.update(json.dumps([str(path.relative_to(root)), mode, value]).encode() + b"\n")
    return h.hexdigest()



def identity(path):
    if not os.path.lexists(path):
        return None
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
        raise ValueError(f"invalid directory identity: {path}")
    return [info.st_dev, info.st_ino]


def check_replacement(app, candidate, user=USER):
    """Read-only eligibility check. Never initialize, copy, migrate or repair."""
    root = user / NAME
    marker = user / MARKER
    receipt = user / ".migration-completed"
    if os.path.lexists(user):
        private(user, shared=True)
    if os.path.lexists(user / ".migration-pending"):
        raise ValueError("迁移中断，请先独立恢复")
    initialized = os.path.lexists(marker) or os.path.lexists(root)
    if initialized:
        private(marker, file=True)
        if marker.read_bytes() != VERSION:
            raise ValueError("旧持久目录尚未迁移")
        validate(root)
    elif os.path.lexists(receipt) or os.path.lexists(user / "workspace"):
        raise ValueError("存在未确认的旧用户数据")
    if not app.exists():
        return "fresh"
    old = app / "Contents/Resources/runtime"
    release = old / "runtime-manifest.json"
    if release.is_symlink():
        raise ValueError("redirected release metadata")
    manifest = json.loads(release.read_bytes()) if release.is_file() else {}
    if manifest.get("persistentLayout") == 2:
        if any(os.path.lexists(old / name) for name in ("workspace", ".config", "logs", ".sugaragent", "app/.env")):
            raise ValueError("安装包内存在意外的用户数据")
        return "external"
    if not initialized or not os.path.lexists(receipt):
        raise ValueError("旧版用户数据尚未迁移，请先单独运行 migrate-mac.sh")
    private(receipt, file=True)
    record = json.loads(receipt.read_bytes())
    if (record["app"] != str(app) or record["sourceId"] != identity(app)
            or record["profileId"] != identity(root)
            or record["target"] != sha(candidate / "runtime-manifest.json")
            or record["source"] != inventory(old)
            or record["profile"] != inventory(root)):
        raise ValueError("一次性迁移后源、目标版本或用户数据已变化，未准许换包")
    return "migrated"


def private(path, *, file=False, shared=False):
    info = path.lstat()
    ok = (stat.S_ISREG(info.st_mode) and info.st_nlink == 1) if file else stat.S_ISDIR(info.st_mode)
    if (not ok or info.st_uid != os.getuid() or path.resolve(strict=True) != path
            or info.st_mode & (0o7022 if shared else 0o7077)):
        raise ValueError(f"unsafe profile path: {path}")


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(path, data):
    """Atomic publication. Parent must be a private directory."""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".publishing-", delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    sync_dir(path.parent)


@contextlib.contextmanager
def locked(user):
    import fcntl
    user.mkdir(mode=0o700, parents=True, exist_ok=True)
    private(user, shared=True)
    fd = os.open(user / ".profile-lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        private(user / ".profile-lock", file=True)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def prepare(root, *, previous=()):
    for name in DIRECTORIES:
        directory = root / name
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError(f"redirected data root: {directory}")
        directory.chmod(0o700)
    record = dict(version=2, previous=sorted(set(map(str, previous))))
    publish(root / LAYOUT, json.dumps(record).encode())
    return record


def validate(root):
    private(root)
    for name in DIRECTORIES:
        private(root / name)
    private(root / LAYOUT, file=True)
    data = json.loads((root / LAYOUT).read_bytes())
    if data["version"] != 2 or not isinstance(data["previous"], list):
        raise ValueError("unknown desktop data layout")
    for name in ("app/.env", "app/config.bin", "config.bin"):
        if os.path.lexists(root / name):
            private(root / name, file=True)
    return data


def initialize(user=USER):
    """A missing live directory must never silently replace a working profile."""
    root, flag = user / NAME, user / MARKER
    with locked(user):
        if os.path.lexists(user / ".migration-pending"):
            raise RuntimeError("未完成迁移，请使用独立迁移脚本恢复")
        if os.path.lexists(flag):
            private(flag, file=True)
            if flag.read_bytes() != VERSION:
                raise ValueError("旧持久目录需要通过 migrate-mac.sh 独立迁移")
        elif os.path.lexists(user / ".migration-completed") or os.path.lexists(user / "workspace") or any(os.path.lexists(CODE / name) for name in
                ("workspace", ".config", ".sugaragent", "app/.env")):
            raise ValueError("发现旧版数据，请使用 migrate-mac.sh 独立迁移")
        elif not os.path.lexists(root):
            stage = Path(tempfile.mkdtemp(prefix=".new-profile-", dir=user))
            prepare(stage)
            stage.rename(root)
            sync_dir(user)
        info = validate(root)
        if not flag.exists():
            # Resume an interrupted first install only with an intact v2 layout.
            if info["previous"]:
                raise ValueError("missing migrated profile marker")
            publish(flag, VERSION)
        return info


def data_root(root):
    return DATA if PACKAGED and Path(root).resolve() == CODE else Path(root)


def remap(path, *, root=DATA, previous=None):
    """Translate only documented old mutable locations. Never rewrite event facts."""
    path = Path(path)
    if not PACKAGED and previous is None:
        return path
    if not path.is_absolute():
        path = root / path
    path = Path(os.path.abspath(path))
    if previous is None:
        previous = _previous()
    for base in [CODE, *map(Path, previous)]:
        if not path.is_relative_to(base):
            continue
        rel = path.relative_to(base)
        if rel.parts[:2] == (".config", "python-site"):
            return root / "python-site" / Path(*rel.parts[2:])
        if rel.parts[:1] in [(d,) for d in (*DIRECTORIES, ".sugaragent", ".myagent", "tools", "outputs")]:
            return root / rel
    return path


@lru_cache(maxsize=1)
def _previous():
    return validate(DATA)["previous"]


def paths(root, code, previous, environ):
    """Resolve .env on the data side. Never let it select the profile or code."""
    values = dict(environ)
    source = root / "app/.env"
    if source.exists():
        from dotenv import dotenv_values
        config = {k.lstrip("\ufeff"): v for k, v in dotenv_values(source).items() if v is not None}
        values = {**values, **config} if values.get("MYAGENT_DOTENV_OVERRIDE", "1").lower() not in (
            "0", "false", "no", "off") else {**config, **values}
    def resolve(name, default, *, base=None):
        raw = Path(values.get(name, "").strip() or default).expanduser()
        candidate = remap(raw if raw.is_absolute() else (base or root) / raw,
                          root=root, previous=[code, *previous])
        actual = candidate.resolve()
        forbidden = [code.parents[2], *(p for p in map(Path, previous) if p != root.parent)]
        if actual != candidate or any(actual.is_relative_to(p) for p in forbidden):
            raise ValueError(f"unsafe or redirected {name}")
        if not actual.is_relative_to(root) and not actual.exists() and name not in {
                "SKILLS_DIR", "PLUGINS_STATE_PATH", "MCP_SERVERS_PATH", "HOOKS_CONFIG_PATH", "HOOKS_PATH"}:
            raise ValueError(f"missing external {name}")
        return str(actual)
    work = Path(resolve("WORK_DIR", root / "workspace"))
    if work != root / "workspace" and not work.is_dir():
        raise ValueError("missing configured workspace")
    result = dict(WORK_DIR=str(work), SKILLS_DIR=resolve("SKILLS_DIR", work / "skills"),
                  LOG_DIR=resolve("LOG_DIR", root / "logs"),
                  AGENT_HOST_SITE_DIR=resolve("AGENT_HOST_SITE_DIR", root / "python-site"))
    for key in ("MCP_SERVERS_PATH", "PLUGINS_STATE_PATH", "MYAGENT_SECURITY_HOME",
                "MYAGENT_SESSION_CONTROL_HOME", "HOOKS_PATH", "HOOKS_CONFIG_PATH",
                "PLUGIN_STORAGE_DIR", "MYAGENT_PLUGIN_STORAGE_DIR"):
        if values.get(key):
            result[key] = resolve(key, "", base=work if key.startswith("HOOK") or "STORAGE" in key else root)
    return result


def environment():
    info = initialize()
    return paths(DATA, CODE, info["previous"], os.environ)


def activate():
    if PACKAGED:
        sys.dont_write_bytecode = True
        os.umask(0o077)
        os.environ.update(environment())
        os.environ.update(PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
        os.chdir(DATA)


if __name__ == "__main__":
    if not PACKAGED or Path(sys.argv[1]) != USER:
        raise ValueError("desktop userData does not match runtime owner")
    resolved = environment()
    print(json.dumps(dict(cwd=str(DATA), workDir=resolved["WORK_DIR"], skillsDir=resolved["SKILLS_DIR"],
                          hostSite=resolved["AGENT_HOST_SITE_DIR"], logDir=resolved["LOG_DIR"])))
