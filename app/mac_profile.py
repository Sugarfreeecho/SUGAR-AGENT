"""Shared data layout for the signed macOS runtime. No imports from user sites."""
from __future__ import annotations

import contextlib
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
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
LEGACY_MUTABLE = ("workspace", ".config", ".sugaragent", ".myagent", "logs", "app/.env",
                  ".env", "config.bin", "app/config.bin", "app/model_profiles.json")


@lru_cache(maxsize=1)
def protected_paths():
    if not PACKAGED:
        return ()
    # Keep credentials, recovery data, layout metadata and executable sites
    # out of normal tool access even with a broader directory grant.
    backups = [USER.parent / "SugarAgent-upgrade-backup"]
    completed = USER / ".migration-completed"
    if os.path.lexists(completed):
        private(completed, file=True)
        backups.append(Path(json.loads(completed.read_bytes())["backup"]))
    return (
        *(DATA / name for name in ("app", ".config", ".sugaragent", ".myagent",
                                    ".env", "config.bin", "python-site", "python-overlay", LAYOUT)),
        *(DATA / "plugins" / name for name in host_pins(CODE)),
        *(USER / name for name in (MARKER, ".migration-pending", ".migration-completed", ".profile-lock")),
        *backups,
        CODE.parents[3] / ("." + CODE.parents[2].name + ".releases"),
        *USER.glob(".profile-generation-*"),
    )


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


def host_pins(runtime):
    """Optional, build-time pins in the signed program. No user-configured trust list."""
    path = runtime / "runtime-manifest.json"
    if not path.is_file():
        return {}
    pins = json.loads(path.read_bytes()).get("previousHostPins", {})
    if not isinstance(pins, dict) or any(
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", key)
            or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
            for key, value in pins.items()):
        raise ValueError("invalid Mac host code pins")
    return pins


@lru_cache(maxsize=4096)
def _host_file_sha(path, stamp):
    return sha(path)


def host_digest(root, *, readonly):
    """Bind every code, asset and dependency byte. Reject aliases and writable copies."""
    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("redirected host extension")
    def fail(error):
        raise error
    digest = hashlib.sha256()
    for directory, folders, names in os.walk(root, onerror=fail, followlinks=False):
        folders.sort()
        for name in ([""] if directory == str(root) else []) + sorted(folders + names):
            path = Path(directory) / name
            info = path.lstat()
            mode = info.st_mode
            if (info.st_uid != os.getuid() or mode & (0o6022 if not readonly else 0o6222)
                    or not (stat.S_ISDIR(mode) or (stat.S_ISREG(mode) and info.st_nlink == 1))):
                raise ValueError("unsafe host extension member")
            stamp = (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns)
            content = _host_file_sha(path, stamp) if stat.S_ISREG(mode) else None
            digest.update(json.dumps([str(path.relative_to(root)), mode & ~0o222, content]).encode() + b"\n")
    return digest.hexdigest()


def migrated_host(plugin_id, directory):
    """Only the exact previously bundled version approved for this signed release."""
    if not PACKAGED or not plugin_id or Path(directory) != DATA / "plugins" / plugin_id:
        return False
    try:
        pin = host_pins(CODE).get(plugin_id)
        if not pin or not _previous() or (CODE / "plugins" / plugin_id).exists():
            return False
        receipt = USER / ".migration-completed"
        private(receipt, file=True)
        record = json.loads(receipt.read_bytes())
        if (record["profileId"] != identity(DATA) or record.get("previousHostPins", {}).get(plugin_id) != pin):
            return False
        return host_digest(Path(directory), readonly=True) == pin
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        return False


def compatibility(runtime):
    if any(os.path.lexists(runtime / name) for name in LEGACY_MUTABLE):
        raise ValueError("程序包内含可变数据，请先核对旧版迁移状态")
    path = runtime / "runtime-manifest.json"
    release = json.loads(path.read_bytes()) if path.exists() else {}
    layer = release.get("pythonLayer") or {}
    return dict(arch=release.get("arch"), abi=layer.get("abi"),
                node=(release.get("browser") or {}).get("node"))


def check_compatibility(root, info, runtime):
    # Fail before either an upgrade or a direct-replacement launch can load
    # an incompatible native library. Never reinstall a dependency here.
    before = info["compatibility"]
    after = compatibility(runtime)
    if info.get("previousHostPins"):
        allowed = host_pins(runtime)
        for name, pin in info["previousHostPins"].items():
            if allowed.get(name) != pin or host_digest(root / "plugins" / name, readonly=True) != pin:
                raise ValueError("升级包缺少旧版宿主插件校验信息或插件已变更")
    if any(before[k] != after[k] for k in ("arch", "abi")):
        raise ValueError("目标架构或 Python ABI 变化，请先独立验证用户依赖")
    if before["node"] != after["node"] and any(
            file.is_file() for file in (root / "plugins").rglob("*.node")):
        raise ValueError("Node 版本变化，请先独立验证原生插件")
    for plugin in (root / "plugins").iterdir():
        if plugin.is_dir() and (runtime / "plugins" / plugin.name).exists():
            raise ValueError(f"用户插件与新版本重名: {plugin.name}")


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
        check_compatibility(root, validate(root), candidate)
    elif os.path.lexists(receipt) or os.path.lexists(user / "workspace"):
        raise ValueError("存在未确认的旧用户数据")
    if not initialized:
        compatibility(candidate)
    if not app.exists():
        return "fresh"
    old = app / "Contents/Resources/runtime"
    release = old / "runtime-manifest.json"
    if release.is_symlink():
        raise ValueError("redirected release metadata")
    manifest = json.loads(release.read_bytes()) if release.is_file() else {}
    if manifest.get("persistentLayout") == 2:
        if any(os.path.lexists(old / name) for name in LEGACY_MUTABLE):
            raise ValueError("安装包内存在意外的用户数据")
        return "external"
    if not initialized or not os.path.lexists(receipt):
        raise ValueError("旧版用户数据尚未迁移，请先单独运行 migrate-mac.sh")
    private(receipt, file=True)
    record = json.loads(receipt.read_bytes())
    backup = Path(record["backup"])
    private(backup)
    private(backup / "backup-manifest.json", file=True)
    saved = json.loads((backup / "backup-manifest.json").read_bytes())
    if (saved["transaction"] != record["nonce"] or saved["roots"] != record["roots"]
            or saved["stagedSha256"] != record["profile"] or saved["roots"]["legacy"] != record["source"]):
        raise ValueError("迁移备份记录与当前代次不符")
    for label, digest in saved["roots"].items():
        path = backup / label
        if (label not in {"legacy", "desktop-profile/" + NAME, "fallback-workspace", "external/plugins",
                          "external/security", "external/session-control", "external/browser-use"}
                or not path.is_relative_to(backup) or path.resolve(strict=True) != path
                or inventory(path) != digest):
            raise ValueError("独立备份已变化，请先核对")
    if ("fallback-workspace" in record["roots"]
            and inventory(user / "workspace") != record["roots"]["fallback-workspace"]):
        raise ValueError("旧外置工作区已变化")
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


def prepare(root, *, previous=(), runtime=None):
    for name in DIRECTORIES:
        directory = root / name
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.getuid():
            raise ValueError(f"redirected data root: {directory}")
        directory.chmod(0o700)
    record = dict(version=2, previous=sorted(set(map(str, previous))),
                  compatibility=compatibility(runtime or CODE))
    publish(root / LAYOUT, json.dumps(record).encode())
    return record


def validate(root):
    private(root)
    for name in DIRECTORIES:
        private(root / name)
    private(root / LAYOUT, file=True)
    data = json.loads((root / LAYOUT).read_bytes())
    if (data["version"] != 2 or not isinstance(data["previous"], list)
            or not isinstance(data.get("compatibility"), dict)):
        raise ValueError("unknown desktop data layout")
    for raw in data["previous"]:
        location = Path(raw)
        if location == USER:
            continue  # The early read-only fallback used USER/workspace.
        if (not location.is_absolute() or ".." in location.parts or
                location.parts[-3:] != ("Contents", "Resources", "runtime")
                or location.parents[2].suffix != ".app"):
            raise ValueError("invalid legacy application path")
    for name in ("app/.env", ".env", "app/config.bin", "config.bin"):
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
        elif (os.path.lexists(user / ".migration-completed") or os.path.lexists(user / "workspace")
              or any(os.path.lexists(CODE / name) for name in LEGACY_MUTABLE)):
            raise ValueError("发现旧版数据，请使用 migrate-mac.sh 独立迁移")
        elif not os.path.lexists(root):
            stage = Path(tempfile.mkdtemp(prefix=".new-profile-", dir=user))
            prepare(stage)
            stage.rename(root)
            sync_dir(user)
        info = validate(root)
        check_compatibility(root, info, CODE)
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
        if base == USER and rel.parts[:1] != ("workspace",):
            continue
        if rel.parts[:2] in ((".config", "python-site"), (".sugaragent", "python-site")):
            return root / "python-site" / Path(*rel.parts[2:])
        if rel.parts[:1] in [(d,) for d in (*DIRECTORIES, ".sugaragent", ".myagent", "tools", "outputs")]:
            return root / rel
    return path


def workspace_reference(path):
    """Only translate old workspace descendants, never a broader set of grants."""
    path = Path(path)
    if not PACKAGED or not path.is_absolute():
        return path
    path = Path(os.path.abspath(path))
    for old in map(Path, _previous()):
        base = old / "workspace"
        if path.is_relative_to(base):
            target = DATA / "workspace" / path.relative_to(base)
            if target.resolve() != target:
                raise ValueError("redirected workspace reference")
            return target
    return path


def saved_workspace(value):
    """Project an existing absolute path. Leave relative arguments and spelling intact."""
    if not PACKAGED or not isinstance(value, str) or not os.path.isabs(value):
        return value
    for previous in _previous():
        base = Path(previous) / "workspace"
        if Path(value).is_relative_to(base):
            if ".." in Path(value).parts:
                raise ValueError("ambiguous saved workspace path")
            return str(workspace_reference(value))
    return value


def saved_policy(policy):
    if not PACKAGED or not isinstance(policy, dict):
        return policy
    result = dict(policy)
    if "workspace" in policy:
        result["workspace"] = saved_workspace(policy["workspace"])
    if isinstance(policy.get("workspaces"), list):
        result["workspaces"] = [saved_workspace(p) for p in policy["workspaces"]]
    return result


def saved_automation(task):
    """Translate structured control fields only, preserving the original document."""
    if not PACKAGED or not task:
        return task
    result = dict(task)
    if "workspace" in result:
        result["workspace"] = saved_workspace(result["workspace"])
    if "policy" in result:
        result["policy"] = saved_policy(result["policy"])
    if isinstance(task.get("_principal"), dict):
        origin = result["_principal"] = dict(task["_principal"])
        if "policy" in origin:
            origin["policy"] = saved_policy(origin["policy"])
        if "delegated_policies" in origin:
            origin["delegated_policies"] = [saved_policy(p) for p in origin["delegated_policies"]]
    return result


def instruction_paths(text):
    """Render path tokens in live, stored instructions only. Never process event history."""
    if not PACKAGED or not text:
        return text
    for previous in _previous():
        prefix = str(Path(previous) / "workspace")
        if prefix not in text:
            continue
        # Application Support contains a space. Respect existing quoting and
        # quote bare, whitespace-delimited paths when substituting them.
        token = re.escape(prefix) + r"""(?:/[^\s"'<>|\x60;，。；]*)?"""
        def project(match):
            value = match["path"]
            target = saved_workspace(value)
            if not match["quote"] and " " in target and target != value:
                return '"' + target + '"'
            return match["quote"] + target
        text = re.sub(r"""(?P<quote>["'\x60]|(?<!\S))(?P<path>""" + token +
                      r""")(?=$|[\s"'\x60<;，。；])""", project, text)
    return text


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
        forbidden = [code.parents[2], *(p.parents[2] for p in map(Path, previous) if p != root.parent)]
        if actual != candidate or any(actual.is_relative_to(p) for p in forbidden):
            raise ValueError(f"unsafe or redirected {name}")
        if actual == root or root.is_relative_to(actual):
            raise ValueError(f"{name} contains the private profile")
        if name in ("WORK_DIR", "SKILLS_DIR") and any(actual.is_relative_to(root / folder)
                for folder in ("app", "plugins", "python-site", "python-overlay", ".config", ".sugaragent", ".myagent")):
            raise ValueError(f"{name} overlaps private state")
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
                "PLUGIN_STORAGE_DIR", "MYAGENT_PLUGIN_STORAGE_DIR", "XDG_STATE_HOME"):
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
