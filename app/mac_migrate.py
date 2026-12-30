"""Signed, offline macOS upgrade helper. Never import code from the old bundle."""
from __future__ import annotations

import csv
import filecmp
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from email.parser import BytesHeaderParser
from pathlib import Path

if __name__ == "__main__":
    # -I excludes cwd, PYTHONPATH and user packages.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import mac_profile as profile

RUNTIME = Path("Contents/Resources/runtime")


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


def safe_tree(root):
    """Accept relative links only inside their own namespace. Never follow external aliases."""
    require_plain(root)
    if not root.is_dir():
        raise ValueError(f"missing state directory: {root}")
    for item in root.rglob("*"):
        info = item.lstat()
        if info.st_uid != os.getuid():
            raise ValueError(f"文件属主不匹配: {item}")
        if stat.S_ISLNK(info.st_mode):
            if os.path.isabs(os.readlink(item)) or not item.resolve(strict=True).is_relative_to(root):
                raise ValueError(f"指向外部的链接: {item}")
        elif not stat.S_ISDIR(info.st_mode) and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"未知状态文件: {item}")
        if info.st_mode & 0o6000:
            raise ValueError(f"拒绝保留特权位: {item}")
        if item.name.endswith(("-wal", "-shm", "-journal")):
            original = item.with_name(item.name.rsplit("-", 1)[0])
            if original.suffix in (".db", ".sqlite", ".sqlite3") and not original.is_file():
                raise ValueError(f"数据库伴随文件缺少原库: {item}")


def copy(source, target, full):
    if os.path.lexists(target):
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    method = "copy"
    if not full and source.stat().st_dev == target.parent.stat().st_dev:
        # Clone into a disposable sibling. Even a partial copy never replaces
        # an earlier generation or becomes a recovery point.
        import tempfile
        with tempfile.TemporaryDirectory(dir=target.parent) as work:
            tmp = Path(work) / "copy"
            if subprocess.call(["cp", "-cRpP", source, tmp]) == 0:
                # macOS may require owner write on the copied directory to
                # relink ".." to a new parent. Never chmod the source.
                mode = stat.S_IMODE(tmp.lstat().st_mode)
                if tmp.is_dir():
                    tmp.chmod(mode | 0o700)
                tmp.rename(target)
                if target.is_dir():
                    target.chmod(mode)
                method = "clone-requested"
    if method == "copy":
        subprocess.run(["cp", "-RpP", source, target], check=True)
    if source.is_dir():
        if inventory(source) != inventory(target):
            raise ValueError(f"备份内容变化: {source}")
    elif sha(source) != sha(target) or source.samefile(target):
        raise ValueError(f"备份文件不匹配: {source}")
    return method


def require_plain(path):
    if path.is_symlink():
        raise RuntimeError(f"拒绝沿符号链接合并 {path}")
    if path.exists() and not (path.is_dir() or path.is_file()):
        raise RuntimeError(f"未知文件类型 {path}")


def check_release(base):
    path = base / "runtime-manifest.json"
    require_plain(path)
    if not path.exists():
        return
    info = json.loads(path.read_bytes())
    layer = info.get("pythonLayer") or {}
    machine = platform.machine()
    arch = "x64" if machine == "x86_64" else machine
    if (info.get("arch", arch) != arch
            or layer.get("machine", machine) != machine
            or layer.get("abi", sys.implementation.cache_tag) != sys.implementation.cache_tag):
        raise RuntimeError("架构或 Python ABI 变化，保留旧安装以便重新准备原生依赖")


def check_native(root):
    # Inspect the file header. Do not import third-party code in the upgrader.
    for path in [root] if not root.is_dir() else root.rglob("*"):
        if path.suffix.lower() not in {".so", ".dylib", ".node"} or path.is_dir():
            continue
        if path.is_symlink() and path.resolve(strict=True).is_relative_to(root):
            continue
        require_plain(path)
        tag = re.search(r"\.(cpython-\d+[a-z]*)-", path.name)
        if tag and tag[1] != sys.implementation.cache_tag:
            raise RuntimeError(f"用户原生包 Python ABI 不匹配：{path}")
        result = subprocess.run(["/usr/bin/lipo", "-archs", path], text=True, capture_output=True)
        if result.returncode or platform.machine() not in result.stdout.split():
            raise RuntimeError(f"用户原生包架构无法确认：{path}")


def plugin_id(root):
    meta = root / ".myagent-plugin"
    path = meta / "plugin.json"
    require_plain(meta)
    require_plain(path)
    if not path.exists():
        return root.name
    value = json.loads(path.read_text(encoding="utf-8")).get("id")
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"无法确认插件身份 {root.name}")
    return value


# Limit old-to-new overlays to data. Never copy a worker, hook, plugin
# declaration or executable into a new trusted plugin.
def restore_state(src, dst):
    require_plain(src)
    require_plain(dst)
    if src.is_dir():
        if not dst.exists():
            dst.mkdir(mode=stat.S_IMODE(src.stat().st_mode))
        if not dst.is_dir():
            raise RuntimeError(f"插件状态目录冲突 {src}")
        for item in src.iterdir():
            restore_state(item, dst / item.name)
        return
    if (src.stat().st_mode & 0o111 or src.suffix.lower() not in {
            "", ".json", ".jsonl", ".txt", ".log", ".sqlite", ".sqlite3", ".db",
            ".db-wal", ".db-shm", ".sqlite-wal", ".sqlite-shm", ".sqlite3-wal", ".sqlite3-shm",
            ".db-journal", ".sqlite-journal", ".sqlite3-journal"}):
        raise RuntimeError(f"插件状态中存在未知格式或可执行文件，保留旧安装以便核对 {src}")
    if dst.exists():
        if not dst.is_file() or not filecmp.cmp(src, dst, shallow=False):
            raise RuntimeError(f"插件状态文件冲突 {dst}")
        dst.chmod(stat.S_IMODE(src.stat().st_mode) & stat.S_IMODE(dst.stat().st_mode))
    else:
        shutil.copy2(src, dst)


def distributions(site):
    for meta in site.iterdir():
        if not meta.name.endswith((".dist-info", ".egg-info")):
            continue
        require_plain(meta)
        header = meta / ("METADATA" if meta.suffix == ".dist-info" else "PKG-INFO") if meta.is_dir() else meta
        require_plain(header)
        name = None
        if header.is_file():
            with header.open("rb") as stream:
                name = BytesHeaderParser().parse(stream).get("Name")
        name = re.sub(r"[-_.]+", "-", (name or meta.stem.rsplit("-", 1)[0]).lower())
        record, top = meta / "RECORD", meta / "top_level.txt"
        if meta.is_dir():
            require_plain(record)
            require_plain(top)
        files = set()
        if record.is_file():
            with record.open(encoding="utf-8", newline="") as stream:
                for row in csv.reader(stream, strict=True):
                    if not row or not row[0]:
                        continue
                    path = Path(row[0])
                    # pip --target relocates scripts into site-packages/bin.
                    # Map this one wheel layout without following "..".
                    if (len(path.parts) == 4 and path.parts[:3] == ("..", "..", "bin")
                            and path.name != ".." and os.path.lexists(site / "bin" / path.name)):
                        path = Path("bin") / path.name
                    if (not path.parts or path.is_absolute() or ".." in path.parts
                            or path.parts[0] == meta.name or "__pycache__" in path.parts):
                        continue
                    files.add(path)
        roots = {path.parts[0] for path in files}
        if not roots and top.is_file():
            roots.update(top.read_text(encoding="utf-8").split())
        if not roots:
            roots = {name, name.replace("-", "_")}
        yield name, meta, files, roots


def release(root):
    path = root / "runtime-manifest.json"
    require_plain(path)
    if not path.exists():
        return {}
    return json.loads(path.read_bytes())


def plugin_state(old, code, stage, old_info, full):
    shipped = {p["id"] for p in old_info.get("plugins", [])}
    bundled = code / "plugins"
    identities = {plugin_id(x) for x in bundled.iterdir() if x.is_dir()}
    users = stage / "plugins"
    users.mkdir(mode=0o700, exist_ok=True)
    if not old.exists():
        return
    for source in old.iterdir():
        if source.name in {"__pycache__", ".DS_Store"}:
            continue
        require_plain(source)
        if not source.is_dir():
            continue  # non-package files remain in the complete original
        new = bundled / source.name
        identifier = plugin_id(source)
        if not re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._-]*", identifier):
            raise ValueError("invalid plugin identifier")
        if not os.path.lexists(new) and source.name not in shipped:
            if identifier in identities:
                raise ValueError(f"同标识插件冲突: {identifier}")
            safe_tree(source)
            check_native(source)
            copy(source, users / source.name, full)
            continue
        require_plain(new)
        if new.exists() and (not new.is_dir() or plugin_id(new) != identifier
                             or ("plugins" in old_info and source.name not in shipped)):
            raise ValueError(f"同名插件冲突: {identifier}")
        # Only move state into the existing host data API. No worker, host,
        # manifest, executable or registration is promoted to bundled trust.
        dest = stage / "workspace/.config/plugins" / identifier / "data"
        for entry in source.iterdir():
            if (entry.name not in {"state", ".state", "state.json", "data", ".data", "storage"}
                    and not re.fullmatch(r"state\.(db|sqlite|sqlite3)(-wal|-journal|-shm)?", entry.name)):
                continue
            if os.path.lexists(new / entry.name):
                raise ValueError(f"新版插件自带同名状态: {identifier}/{entry.name}")
            if entry.name.endswith(("-wal", "-shm", "-journal")) and not (
                    source / entry.name.rsplit("-", 1)[0]).is_file():
                raise ValueError(f"数据库伴随文件缺少原库: {entry.name}")
            if dest.resolve() != dest:
                raise ValueError("redirected plugin data")
            dest.mkdir(parents=True, mode=0o700, exist_ok=True)
            restore_state(entry, dest if entry.name == "data" and entry.is_dir() else dest / entry.name)


def merge_site(old, new, output, old_info):
    """Split distributions at RECORD boundaries, including implicit namespaces."""
    require_plain(old)
    require_plain(new)
    if not new.is_dir():
        raise ValueError("Python ABI 目录变化")
    current = {name for name, *_ in distributions(new)}
    declared = {re.sub(r"[-_.]+", "-", p.split("==")[0].lower()) for p in old_info.get("dependencies", [])}
    previous = list(distributions(old))
    owned, omitted, users, stale_roots = set(), set(), [], set()
    for name, meta, files, roots in previous:
        if name in declared or (not declared and name in current):
            owned.update(files)
            omitted.add(meta.name)
            stale_roots.update(roots)
            owned.add(Path(name.replace("-", "_") + ".py"))
        else:
            if name in current or any(p in owned for p in files):
                raise ValueError(f"发行包覆盖冲突: {name}")
            users.append((name, files))
    required = {path for _, files in users for path in files}
    if required & owned:
        raise ValueError("用户包与内置包声明了相同文件")
    for path in old.rglob("*"):
        if path.is_symlink() and not path.resolve(strict=True).is_relative_to(old.parent.parent.parent):
            raise ValueError(f"Python 链接越界: {path}")

    def merge(src):
        for item in src.iterdir():
            rel = item.relative_to(old)
            dst, builtin = output / rel, new / rel
            if (rel.parts[0] in omitted or item.name in {"__pycache__", ".DS_Store"}
                    or rel in owned or item.suffix in {".pyc", ".pyo"}):
                continue
            if builtin.is_symlink() and item.is_symlink() and os.readlink(builtin) == os.readlink(item):
                continue
            require_plain(item)
            require_plain(builtin)
            require_plain(dst)
            if item.is_dir():
                if builtin.exists() and (not builtin.is_dir() or (builtin / "__init__.py").exists()
                                         or (item / "__init__.py").exists()):
                    if rel.parts[0] in stale_roots and not any(p.is_relative_to(rel) for p in required):
                        continue
                    raise ValueError(f"普通包冲突: {rel}")
                if dst.exists() and (not dst.is_dir() or (dst / "__init__.py").exists()
                                     or (item / "__init__.py").exists()):
                    raise ValueError(f"机主依赖目录冲突: {rel}")
                merge(item)
                continue
            if builtin.exists():
                if builtin.is_file() and sha(item) == sha(builtin):
                    continue
                raise ValueError(f"用户依赖与内置文件冲突: {rel}")
            if dst.exists():
                if not dst.is_file() or sha(dst) != sha(item):
                    raise ValueError(f"机主依赖覆盖冲突: {rel}")
                continue
            if item.suffix == ".pth":
                raise ValueError(f"未登记 Python 启动钩子需要人工核对: {rel}")
            check_native(item)
            dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(item, dst)
    merge(old)
    for name, files in users:
        for path in files:
            if (old / path).is_file() and not (output / path).is_file():
                raise ValueError(f"缺失用户包文件: {name}/{path}")


def check_user_layers(root, code, old_info, new_info):
    site = root / "python-overlay"
    plugins = root / "plugins"
    for folder in (plugins, site, root / "python-site"):
        safe_tree(folder)
        check_native(folder)
        if (any(folder.rglob("*.node")) and old_info.get("browser", {}).get("node") !=
                new_info.get("browser", {}).get("node")):
            raise ValueError("Node 版本变化，需要复核原生插件")
    for item in plugins.iterdir():
        if item.is_dir() and not item.name.startswith("."):
            if item.is_symlink() or (code / "plugins" / item.name).exists():
                raise ValueError(f"第三方插件覆盖冲突: {item.name}")
            if plugin_id(item) in {plugin_id(d) for d in (code / "plugins").iterdir() if d.is_dir()}:
                raise ValueError(f"插件身份冲突: {item.name}")
    for builtin in (code / "python/lib").glob("python*/site-packages"):
        current = {n for n, *_ in distributions(builtin)}
        for name, *_ in distributions(site):
            if name in current:
                raise ValueError(f"机主与新版 Python 发行包同名: {name}")


def migrate(backup, stage, source, runtime, user, full):
    old = backup / "legacy"
    saved = backup / "desktop-profile" / profile.NAME
    info = release(old)
    target = release(runtime)
    check_release(runtime)
    check_release(old)
    previous = []
    if saved.is_dir():
        copy(saved, stage, full)
        if (stage / profile.LAYOUT).exists():
            previous = profile.validate(stage)["previous"]
    else:
        stage.mkdir(mode=0o700)
    if info.get("persistentLayout") == 2:
        if not saved.is_dir() or not (stage / profile.LAYOUT).exists():
            raise ValueError("已安装外置版但缺少有效用户数据")
        for name in ("workspace", "app/.env", ".config", ".sugaragent", "logs"):
            if os.path.lexists(old / name):
                raise ValueError(f"以只读方式安装的包中出现第二套数据: {name}")
    elif old.exists():
        previous.append(str(source))
        # Never trust the old application as a source of new official code.
        for part in old.iterdir():
            if part.name in {"app", "plugins", "python", "node", "workspace-template", "browser-extension",
                             "runtime-manifest.json", "browser-bundle.json", ".DS_Store", "__pycache__"}:
                continue
            require_plain(part)
            copy(part, stage / part.name, full)
        for name in (".env", "config.bin", "model_profiles.json", "mcp_servers.json", "hooks.json",
                     "tool_search.json", "skill_states.json", "mcp_tools_state.json"):
            path = old / "app" / name
            require_plain(path)
            if path.is_file():
                copy(path, stage / "app" / name, full)
        for base in (".config", ".sugaragent"):
            host = stage / base / "python-site"
            require_plain(host)
            if host.exists():
                if (stage / "python-site").exists():
                    raise ValueError("机主依赖来源冲突")
                host.rename(stage / "python-site")
        if (backup / "fallback-workspace").is_dir():
            copy(backup / "fallback-workspace", stage / "workspace", full)
            previous.append(str(user))
        (stage / "python-overlay").mkdir(mode=0o700)
        safe_tree(stage)
        plugin_state(old / "plugins", runtime, stage, info, full)
        for site in (old / "python/lib").glob("python*/site-packages"):
            merge_site(site, runtime / site.relative_to(old), stage / "python-overlay", info)
        for name in ("app/.env", "app/config.bin", "config.bin"):
            if (stage / name).exists():
                (stage / name).chmod(0o600)
    profile.prepare(stage, previous=previous)
    safe_tree(stage)
    check_user_layers(stage, runtime, info, target)
    profile.validate(stage)
    return previous


def ident(path):
    if not os.path.lexists(path):
        return None
    require_plain(path)
    if not path.is_dir():
        raise ValueError(f"expected directory: {path}")
    info = path.lstat()
    return [info.st_dev, info.st_ino]


def move(src, dst):
    if os.path.lexists(dst):
        raise FileExistsError(dst)
    src.rename(dst)
    profile.sync_dir(src.parent)
    profile.sync_dir(dst.parent)


def store(path, value):
    profile.publish(path, (json.dumps(value, indent=2) + "\n").encode())


def take_snapshot(app, backup, user, full):
    old = app / RUNTIME
    live, marker = user / profile.NAME, user / profile.MARKER
    roots, methods = {}, {}
    def save(src, label):
        require_plain(src)
        if src.is_dir():
            if backup.is_relative_to(src) or src.is_relative_to(backup):
                raise ValueError("备份与来源重叠")
            roots[label] = inventory(src)
        methods[label] = copy(src, backup / label, full)
    if old.exists():
        save(old, "legacy")
    if os.path.lexists(live) or os.path.lexists(marker):
        profile.private(marker, file=True)
        profile.private(live)
        version = marker.read_bytes()
        if version == profile.VERSION:
            profile.validate(live)
        elif version == b"v1\n":
            for name in ("workspace", "python-site"):
                profile.private(live / name)
        else:
            raise ValueError("未知持久目录标记")
        if any(os.path.lexists(p) for p in (old / "workspace", old / ".config/python-site", user / "workspace")):
            raise ValueError("检测到两套工作区或机主依赖")
        save(live, "desktop-profile/" + profile.NAME)
        save(marker, "desktop-profile/" + profile.MARKER)
    elif os.path.lexists(user / "workspace"):
        if os.path.lexists(old / "workspace") or not old.exists():
            raise ValueError("遗留工作区来源不明")
        save(user / "workspace", "fallback-workspace")
    # These stores already live outside the app. Snapshot, never relocate,
    # combine or grant authority by restoring a previous policy over a new one.
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "sugaragent"
    for name in ("security", "session-control", "plugins"):
        location = state / name
        if os.path.lexists(location):
            if location.resolve() != location:
                raise ValueError("XDG 用户数据路径重定向")
            save(location, "external/" + name)
    profile.publish(backup / "copy-methods.tsv",
                    "".join(f"{v}\t{k}\n" for k,v in methods.items()).encode())
    return roots


class Transaction:
    """The journal precedes all renames. Each stored identity tolerates a crash on either side."""
    def __init__(self, app, user, nonce):
        if not re.fullmatch(r"[0-9a-f]{32}", nonce):
            raise ValueError("invalid generation id")
        self.app, self.user, self.nonce = app, user, nonce
        self.pending = user / ".upgrade-pending"
        self.last = user / ".upgrade-last"
        self.live = user / profile.NAME
        self.flag = user / profile.MARKER
        self.saved = user / (".profile-generation-" + nonce)
        self.bundles = app.parent / (".sugaragent-release-" + nonce)

    def begin(self, candidate, backup, full):
        if os.path.lexists(self.pending):
            raise ValueError("存在未完成的升级，请先执行 --recover")
        profile.private(backup)
        self.saved.mkdir(mode=0o700)
        self.bundles.mkdir(mode=0o700)
        original = self.app / RUNTIME
        runtime = candidate / RUNTIME
        roots = take_snapshot(self.app, backup, self.user, full)
        stage = self.saved / "staged"
        previous = migrate(backup, stage, original, runtime, self.user, full)
        new_id = ident(stage)
        record = dict(format=2, nonce=self.nonce, app=str(self.app), phase="prepare",
                      oldApp=ident(self.app), newApp=ident(candidate), oldProfile=ident(self.live),
                      newProfile=new_id, oldMarker=self.flag.read_text() if self.flag.exists() else None,
                      backup=str(backup), owner=os.getppid())
        if os.path.lexists(self.last):
            profile.private(self.last, file=True)
            profile.publish(self.saved / "prior", self.last.read_bytes())
        def release_info(path):
            manifest = path / "runtime-manifest.json"
            return dict(manifestSha256=sha(manifest)) if manifest.exists() else None
        # All copies and manifests are private and versioned. Preserve original
        # on-disk names and keep the previous executable bundle as a whole.
        details = dict(format=2, generation=backup.name, transaction=self.nonce,
                       source=release_info(original), target=release_info(runtime),
                       previousBundle=str(self.bundles / "previous.app"),
                       previousProfile=str(self.saved / "previous"), roots=roots,
                       stagedSha256=inventory(stage))
        store(backup / "backup-manifest.json", details)
        store(self.saved / "record", record)
        # Detect source changes throughout copying, including WAL/SHM churn.
        for label, path in [("legacy", original), ("desktop-profile/" + profile.NAME, self.live),
                            ("fallback-workspace", self.user / "workspace")]:
            if label in roots and inventory(path) != roots[label]:
                raise ValueError(f"数据源正在变化: {label}")
        store(self.pending, record)
        if record["oldProfile"]:
            move(self.live, self.saved / "previous")
        move(stage, self.live)
        profile.publish(self.flag, profile.VERSION)
        # Only parse .env with the verified interpreter and its shipped dotenv.
        # No import of packages from the profile in the migration process.
        profile.paths(self.live, original, previous, os.environ)
        if inventory(self.live) != details["stagedSha256"]:
            raise ValueError("发布内容与迁移清单不一致")
        print(f"· 用户数据备份 {backup}")

    def launch(self, record):
        if (record["phase"] != "prepare" or ident(self.app) != record["newApp"]
                or ident(self.bundles / "previous.app") != record["oldApp"]
                or ident(self.live) != record["newProfile"]):
            raise ValueError("升级代次不一致")
        profile.sync_dir(self.app.parent)
        profile.sync_dir(self.bundles)
        record["phase"] = "launch"
        store(self.pending, record)

    def commit(self, record):
        if (record["phase"] != "launch" or ident(self.app) != record["newApp"]
                or ident(self.live) != record["newProfile"]):
            raise ValueError("提交前代次不一致")
        profile.validate(self.live)
        if self.flag.read_bytes() != profile.VERSION:
            raise ValueError("持久目录标记已变化")
        self.pending.replace(self.last)
        profile.sync_dir(self.user)

    def restore(self, record, manual=False):
        if manual:
            if os.path.lexists(self.pending):
                raise ValueError("存在未完成的升级，请先执行 --recover")
            if not record["oldApp"]:
                raise ValueError("首次安装没有可退回的旧版")
            if ident(self.app) != record["newApp"] or ident(self.live) != record["newProfile"]:
                raise ValueError("当前代次与恢复记录不符")
            record["manual"] = True
            record["owner"] = os.getppid()
            store(self.pending, record)
        record["phase"] = "rollback"
        store(self.pending, record)
        # Validate BOTH sets before moving either. On interruption already
        # restored originals are left alone. Never replace a failed generation.
        pairs = [(self.app, self.bundles / "previous.app", self.bundles / "failed.app", "App"),
                 (self.live, self.saved / "previous", self.saved / "failed-profile", "Profile")]
        for current, previous, failed, kind in pairs:
            old, new = record["old"+kind], record["new"+kind]
            now, saved, moved = ident(current), ident(previous), ident(failed)
            if (now not in (old, new, None) or moved not in (None, new)
                    or (now == new and moved) or (now != old and saved != old)
                    or (now == old and saved is not None)):
                raise ValueError(f"代次来源不明，保留现场: {current}")
        for current, previous, failed, kind in pairs:
            if ident(current) == record["new"+kind]:
                move(current, failed)
            if ident(previous):
                move(previous, current)
        if record["oldMarker"]:
            profile.publish(self.flag, record["oldMarker"].encode())
        elif os.path.lexists(self.flag):
            move(self.flag, self.saved / "failed-marker")
        if record.get("manual"):
            prior = self.saved / "prior"
            if prior.exists():
                profile.publish(self.last, prior.read_bytes())
            elif self.last.exists():
                move(self.last, self.saved / "completed")
        move(self.pending, self.saved / "rolled-back")
        print(f"已回滚到旧版本，保留失败代次 {self.saved} 和 {self.bundles}", file=sys.stderr)


def main():
    action, target, nonce, staged, backup, full = sys.argv[1:]
    app, user = Path(target), profile.USER
    os.umask(0o077)
    if not app.is_absolute() or app.resolve() != app or user.is_relative_to(app):
        raise ValueError("invalid app location")
    if release(Path(__file__).resolve().parents[1]).get("persistentLayout") != 2:
        raise ValueError("需要支持外置用户目录的版本")
    with profile.locked(user):
        if action == "prepare":
            Transaction(app, user, nonce).begin(Path(staged), Path(backup), full == "1")
            return
        path = user / (".upgrade-last" if action == "rollback" else ".upgrade-pending")
        if action == "abort" and not os.path.lexists(path):
            return
        profile.private(path, file=True)
        record = json.loads(path.read_bytes())
        if record["format"] != 2 or record["app"] != str(app):
            raise ValueError("升级记录与应用不匹配")
        tx = Transaction(app, user, record["nonce"])
        profile.private(tx.saved)
        profile.private(tx.bundles)
        if action == "recover":
            try:
                os.kill(record["owner"], 0)
            except ProcessLookupError:
                pass
            else:
                raise ValueError("原升级进程可能仍在运行")
        elif action != "rollback" and tx.nonce != nonce:
            raise ValueError("升级事务已被更换")
        if action in ("recover", "abort", "rollback"):
            tx.restore(record, action == "rollback")
        elif action == "launch":
            tx.launch(record)
        elif action == "commit":
            tx.commit(record)
        else:
            raise ValueError("未知操作")


if __name__ == "__main__":
    main()
