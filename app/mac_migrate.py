"""One-time offline import. Never rename an application or import from its Python site."""
from __future__ import annotations

import csv
import secrets
import tempfile
import filecmp
import json
import os
import platform
import re
import shutil
import sqlite3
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


inventory = profile.inventory
sha = profile.sha


def _venv_launcher(item, workspace, legacy, candidate):
    """A venv may reference only the same installed, ABI-checked interpreter."""
    if (item.parent.name != "bin" or not item.is_relative_to(workspace)
            or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", item.name)):
        return False
    config = item.parent.parent / "pyvenv.cfg"
    if config.is_symlink() or not config.is_file():
        return False
    link = item
    seen = set()
    while link.is_symlink() and link not in seen:
        seen.add(link)
        name = os.readlink(link)
        if re.fullmatch(r"python(?:3(?:\.\d+)?)?", name):
            link = link.parent / name
            continue
        if not re.fullmatch(r"python3(?:\.\d+)?", Path(name).name):
            return False
        relative = Path("python/bin") / Path(name).name
        if name != str(legacy / relative):
            return False
        for base in (legacy, candidate):
            exe = (base / relative).resolve(strict=True)
            if (exe.parent != base / "python/bin" or not exe.is_file()
                    or not re.fullmatch(r"python3(?:\.\d+)?", exe.name)
                    or not os.access(exe, os.X_OK)):
                return False
        return True
    return False


def detach_browser_locks(stage):
    """Retain stale Chromium IPC links beside the staged profile, never activate them."""
    workspace = stage / "workspace"
    require_plain(workspace)
    saved = stage.parent / "retained-browser-links"
    for name in ("TempOutput", ".trash"):
        base = workspace / name
        require_plain(base)
        if not base.is_dir():
            continue
        for folder, _, files in os.walk(base, followlinks=False):
            directory = Path(folder)
            cookie, socket = directory / "SingletonCookie", directory / "SingletonSocket"
            if not (cookie.is_symlink() and socket.is_symlink()):
                continue
            if (not os.readlink(cookie).isdigit() or Path(os.readlink(socket)).name != "SingletonSocket"
                    or not any(p.startswith("com.google.") for p in Path(os.readlink(socket)).parts)):
                continue
            if name == "TempOutput" and not (
                    (directory / "Local State").is_file() and (directory / "Default").is_dir()):
                continue
            # Never follow a socket, even in a browser profile from another Mac.
            for leaf in ("SingletonCookie", "SingletonSocket", "SingletonLock", "RunningChromeVersion"):
                path = directory / leaf
                if path.is_symlink():
                    destination = saved / path.relative_to(stage)
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    move(path, destination)


def safe_tree(root, *, legacy=None, candidate=None):
    """Only internal relative links, except verified venv launchers in the workspace."""
    require_plain(root)
    if not root.is_dir():
        raise ValueError(f"missing state directory: {root}")
    for item in root.rglob("*"):
        info = item.lstat()
        if info.st_uid != os.getuid():
            raise ValueError(f"文件属主不匹配: {item}")
        if stat.S_ISLNK(info.st_mode):
            if legacy and candidate and _venv_launcher(item, root / "workspace", legacy, candidate):
                continue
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
    restored = set()
    if not old.exists():
        return restored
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
            if (entry.name not in {"state", ".state", "state.json", "data", ".data", "storage",
                                   "settings.json", "preferences.json", "credentials.json", ".env"}
                    and not re.fullmatch(r".+\.(db|sqlite|sqlite3)(-wal|-journal|-shm)?", entry.name)):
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
            if entry.name in (".env", "credentials.json"):
                (dest / entry.name).chmod(0o600)
            restored.add(identifier)
    return restored


def merge_site(old, new, output, old_info):
    """Split distributions at RECORD boundaries, including implicit namespaces."""
    require_plain(old)
    require_plain(new)
    if not new.is_dir():
        raise ValueError("Python ABI 目录变化")
    current = {name for name, *_ in distributions(new)}
    records = (old_info.get("pythonLayer") or {}).get("records", {})
    for relative, digest in records.items():
        path = old / relative
        if (len(Path(relative).parts) != 2 or not relative.endswith(".dist-info/RECORD")
                or not path.is_relative_to(old) or path.resolve() != path
                or not path.is_file() or sha(path) != digest):
            raise ValueError(f"旧版内置包登记信息已变更，需核对依赖: {relative}")
    declared = {re.sub(r"[-_.]+", "-", p.split("==")[0].lower()) for p in old_info.get("dependencies", [])}
    previous = list(distributions(old))
    owned, omitted, users, stale_roots = set(), set(), [], set()
    for name, meta, files, roots in previous:
        if name in declared or (not declared and name in current):
            if records and meta.name + "/RECORD" not in records:
                raise ValueError(f"旧版内置包有同名覆盖: {name}")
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

    def official_only(directory):
        for child in directory.rglob("*"):
            if child.name == ".DS_Store" or "__pycache__" in child.parts or child.suffix in {".pyc", ".pyo"}:
                continue
            rel = child.relative_to(old)
            if child.is_symlink() or (child.is_file() and rel not in owned):
                raise ValueError(f"普通包中存在未登记的用户文件: {rel}")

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
                        official_only(item)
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


def relocate_search_indexes(stage, source, destination):
    """Re-key only derived file references on the private copy, keeping FTS row IDs."""
    relative = Path("workspace/sessions")
    sessions = stage / relative
    if not sessions.exists():
        return
    if sessions.resolve() != sessions:
        raise ValueError("redirected session index")
    for name in (".history-search-global.sqlite3", ".history-search-global-v4.sqlite3"):
        db = sessions / name
        if not db.exists():
            continue
        for suffix in ("", "-wal", "-shm", "-journal"):
            part = sessions / (name + suffix)
            require_plain(part)
            if part.exists() and (not part.is_file() or part.stat().st_nlink != 1):
                raise ValueError("unsafe search index file")
        conn = sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
                raise ValueError("unexpected search index triggers")
            rows = conn.execute("SELECT path,size,mtime,ctime FROM files").fetchall()
            for key, size, mtime, ctime in rows:
                original = Path(key)
                if not original.is_relative_to(source / relative) or ".." in original.parts:
                    continue
                tail = original.relative_to(source)
                copy_path = stage / tail
                if copy_path.resolve() != copy_path or not copy_path.is_file():
                    continue
                replacement = str(destination / tail)
                if conn.execute("SELECT 1 FROM docs WHERE path=? LIMIT 1", (replacement,)).fetchone():
                    raise ValueError("existing search index destination")
                # Never mark stale projections fresh. A known-current file has
                # identical verified bytes, but cloning changes its inode ctime.
                new_ctime = ctime
                if original.resolve() == original and original.is_file():
                    old, new = original.stat(), copy_path.stat()
                    if ((old.st_size, old.st_mtime_ns, old.st_ctime_ns) == (size, mtime, ctime)
                            and (new.st_size, new.st_mtime_ns) == (size, mtime)):
                        new_ctime = new.st_ctime_ns
                conn.execute("UPDATE files SET path=?,ctime=? WHERE path=?", (replacement, new_ctime, key))
                conn.execute("UPDATE docs SET path=? WHERE path=?", (replacement, key))
            conn.commit()
        finally:
            conn.close()


def freeze_previous_hosts(legacy, stage, runtime):
    """Carry forward prior host code only on an explicit, exact, release-signed match."""
    approved = {}
    for name, pin in profile.host_pins(runtime).items():
        src, dst = legacy / "plugins" / name, stage / "plugins" / name
        if not src.exists():
            continue
        if (plugin_id(src) != name or profile.host_digest(src, readonly=False) != pin
                or profile.host_digest(dst, readonly=False) != pin):
            raise ValueError("旧版宿主插件与签名的代码摘要不匹配")
        declaration = json.loads((src / ".myagent-plugin/plugin.json").read_bytes())
        if not declaration.get("capabilities", {}).get("trusted_host", {}).get("entry"):
            raise ValueError("不是原有宿主插件")
        for directory, _, files in os.walk(dst, topdown=False):
            for path in [*(Path(directory) / f for f in files), Path(directory)]:
                path.chmod(stat.S_IMODE(path.lstat().st_mode) & ~0o222)
        if profile.host_digest(dst, readonly=True) != pin:
            raise ValueError("迁移后的宿主插件摘要不匹配")
        approved[name] = pin
    return approved


def migrate(backup, stage, source, runtime, user, full):
    old = backup / "legacy"
    saved = backup / "desktop-profile" / profile.NAME
    info = release(old)
    target = release(runtime)
    check_release(runtime)
    check_release(old)
    previous = []
    restored = set()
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
            if part.name == "outputs" and part.is_dir():
                # The downloadable extension is a release asset. Keep any
                # other outputs (including files in that subdirectory).
                browser = old / "browser-bundle.json"
                require_plain(browser)
                assets = json.loads(browser.read_bytes()).get("files", []) if browser.is_file() else []
                checksums = {a["path"]: a["sha256"] for a in assets}
                for item in part.iterdir():
                    require_plain(item)
                    if item.name == "browser-extension" and item.is_dir():
                        for child in item.iterdir():
                            require_plain(child)
                            expected = checksums.get(child.relative_to(old).as_posix())
                            if expected and child.is_file() and sha(child) == expected:
                                continue
                            copy(child, stage / child.relative_to(old), full)
                    else:
                        copy(item, stage / item.relative_to(old), full)
                continue
            copy(part, stage / part.name, full)
        for name in (".env", "config.bin", "model_profiles.json", "mcp_servers.json", "hooks.json",
                     "tool_search.json", "skill_states.json", "mcp_tools_state.json"):
            path = old / "app" / name
            require_plain(path)
            if path.is_file():
                copy(path, stage / "app" / name, full)
        # Old dotenv discovery could walk up to runtime/.env only when
        # app/.env was absent. Never merge, parse and re-serialize secrets.
        if (stage / ".env").exists() and not (stage / "app/.env").exists():
            (stage / "app").mkdir(mode=0o700, exist_ok=True)
            (stage / ".env").rename(stage / "app/.env")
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
        detach_browser_locks(stage)
        safe_tree(stage, legacy=source, candidate=runtime)
        relocate_search_indexes(stage, source, user / profile.NAME)
        restored = plugin_state(old / "plugins", runtime, stage, info, full)
        for site in (old / "python/lib").glob("python*/site-packages"):
            merge_site(site, runtime / site.relative_to(old), stage / "python-overlay", info)
        for name in ("app/.env", ".env", "app/config.bin", "config.bin"):
            if (stage / name).exists():
                require_plain(stage / name)
                if not (stage / name).is_file():
                    raise ValueError(f"未知凭据类型: {name}")
                (stage / name).chmod(0o600)
    layout = profile.prepare(stage, previous=previous, runtime=runtime)
    if old.exists() and info.get("persistentLayout") != 2:
        pins = freeze_previous_hosts(old, stage, runtime)
        if pins:
            store(stage / profile.LAYOUT, dict(layout, previousHostPins=pins))
    safe_tree(stage, legacy=source, candidate=runtime)
    check_user_layers(stage, runtime, info, target)
    profile.validate(stage)
    return previous, restored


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
    for name in ("security", "session-control", "plugins", "browser-use"):
        location = state / name
        if os.path.lexists(location):
            if location.resolve() != location:
                raise ValueError("XDG 用户数据路径重定向")
            save(location, "external/" + name)
    profile.publish(backup / "copy-methods.tsv",
                    "".join(f"{v}\t{k}\n" for k,v in methods.items()).encode())
    return roots


class Import:
    """Journal only the data hand-off. Application replacement is a separate operation."""
    def __init__(self, app, user, nonce):
        if not re.fullmatch(r"[0-9a-f]{32}", nonce):
            raise ValueError("invalid generation id")
        self.app, self.user, self.nonce = app, user, nonce
        self.pending = user / ".migration-pending"
        self.receipt = user / ".migration-completed"
        self.live = user / profile.NAME
        self.flag = user / profile.MARKER
        self.saved = user / (".profile-generation-" + nonce)

    def run(self, runtime, backup, full):
        profile.private(backup)
        self.saved.mkdir(mode=0o700)
        original = self.app / RUNTIME
        roots = take_snapshot(self.app, backup, self.user, full)
        stage = self.saved / "staged"
        previous, restored = migrate(backup, stage, original, runtime, self.user, full)
        record = dict(format=2, nonce=self.nonce, app=str(self.app),
                      previousHostPins=profile.validate(stage).get("previousHostPins", {}),
                      sourceId=profile.identity(self.app), source=roots["legacy"], roots=roots,
                      target=sha(runtime / "runtime-manifest.json"),
                      oldProfile=profile.identity(self.live), profileId=profile.identity(stage),
                      profile=inventory(stage), oldMarker=self.flag.read_text() if self.flag.exists() else None,
                      backup=str(backup))
        def release_info(path):
            manifest = path / "runtime-manifest.json"
            return dict(manifestSha256=sha(manifest)) if manifest.exists() else None
        store(backup / "backup-manifest.json", dict(format=2, generation=backup.name, transaction=self.nonce,
              source=release_info(original), target=release_info(runtime),
              previousProfile=str(self.saved / "previous"), roots=roots, stagedSha256=record["profile"]))
        store(self.saved / "record", record)
        # Detect source changes throughout copying, including WAL/SHM churn.
        for label, path in [("legacy", original), ("desktop-profile/" + profile.NAME, self.live),
                            ("fallback-workspace", self.user / "workspace")]:
            if label in roots and inventory(path) != roots[label]:
                raise ValueError(f"数据源正在变化: {label}")
        if profile.identity(self.app) != record["sourceId"]:
            raise ValueError("迁移期间程序已改变")
        store(self.pending, record)
        try:
            if record["oldProfile"]:
                move(self.live, self.saved / "previous")
            move(stage, self.live)
            profile.publish(self.flag, profile.VERSION)
            profile.validate(self.live)
            settings = profile.paths(self.live, original, previous, os.environ)
            if restored:
                storage = settings.get("PLUGIN_STORAGE_DIR") or settings.get("MYAGENT_PLUGIN_STORAGE_DIR")
                destination = Path(storage) if storage else Path(settings["WORK_DIR"]) / ".config/plugins"
                if destination != self.live / "workspace/.config/plugins":
                    raise ValueError("自定义插件状态路径需要先核对旧版插件数据")
            if inventory(self.live) != record["profile"] or inventory(original) != record["source"]:
                raise ValueError("迁移后内容变化")
            move(self.pending, self.receipt)
        except BaseException:
            if self.pending.exists():
                self.restore(record)
            raise
        print(f"· 一次性迁移已完成，原应用未修改。独立备份 {backup}")

    def restore(self, record, manual=False):
        if record["app"] != str(self.app) or record["sourceId"] != profile.identity(self.app):
            raise ValueError("原应用已被替换，请先恢复原应用，禁止覆盖现有用户数据")
        profile.private(self.saved)
        previous, saved = self.saved / "previous", self.saved / "retained-profile"
        current = profile.identity(self.live)
        old, new = record["oldProfile"], record["profileId"]
        if (current not in (old, new, None) or (current == new and os.path.lexists(saved))
                or (current != old and profile.identity(previous) != old)
                or (current == old and os.path.lexists(previous))):
            raise ValueError("无法确认用户目录代次，已保留现场")
        if manual:
            if current != new:
                raise ValueError("用户目录代次不匹配")
            move(self.receipt, self.pending)
        if current == new:
            move(self.live, saved)
        if previous.exists():
            move(previous, self.live)
        if record["oldMarker"]:
            profile.publish(self.flag, record["oldMarker"].encode())
        elif os.path.lexists(self.flag):
            move(self.flag, self.saved / "retained-marker")
        move(self.pending, self.saved / "rolled-back")
        print(f"已恢复原目录。新数据保留在 {self.saved}")


def main():
    if sys.platform != "darwin":
        raise RuntimeError("仅支持 macOS")
    action, target, parent, full = sys.argv[1:]
    app, user, runtime = Path(target), profile.USER, Path(__file__).resolve().parents[1]
    os.umask(0o077)
    if (not app.is_absolute() or app.resolve() != app or app.suffix != ".app" or user.is_relative_to(app)
            or app.is_relative_to(user) or not (app / RUNTIME).is_dir()):
        raise ValueError("缺少旧应用或安装路径冲突")
    if release(runtime).get("persistentLayout") != 2:
        raise ValueError("需要支持外置用户目录的版本")
    for directory in (app / "Contents", app / "Contents/Resources", app / RUNTIME):
        profile.identity(directory)
    for rel in ("app", "plugins", "workspace", ".config", ".sugaragent", "python", "python/lib"):
        profile.identity(app / RUNTIME / rel)
    for secret in ("app/.env", ".env", "app/config.bin", "config.bin"):
        path = app / RUNTIME / secret
        require_plain(path)
        if path.exists() and not path.is_file():
            raise ValueError(f"凭据必须是普通文件: {secret}")
    pending = user / ".migration-pending"
    receipt = user / ".migration-completed"
    if action == "verify":
        if profile.check_replacement(app, runtime, user) != "migrated":
            raise ValueError("当前程序已经使用外置数据目录")
        print("旧包和外置用户数据均通过校验")
        return
    with profile.locked(user):
        if action in ("recover", "rollback"):
            if action == "rollback" and os.path.lexists(pending):
                raise ValueError("请先恢复未完成的迁移")
            path = receipt if action == "rollback" else pending
            profile.private(path, file=True)
            record = json.loads(path.read_bytes())
            Import(app, user, record["nonce"]).restore(record, action == "rollback")
            return
        if action != "migrate" or os.path.lexists(pending):
            raise ValueError("存在未完成的迁移，请先执行 migrate-mac.sh --recover")
        if release(app / RUNTIME).get("persistentLayout") == 2 or os.path.lexists(receipt):
            profile.check_replacement(app, runtime, user)
            print("当前数据已外置，无需重复迁移")
            return
        parent = Path(parent)
        if (parent.resolve() != parent or parent.is_relative_to(app) or parent.is_relative_to(user)
                or parent.is_relative_to(Path.home() / ".local/state/sugaragent")):
            raise ValueError("备份根目录与数据或程序重叠")
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        profile.private(parent, shared=True)
        backup = Path(tempfile.mkdtemp(dir=parent, prefix="migration-"))
        Import(app, user, secrets.token_hex(16)).run(runtime, backup, full == "1")


if __name__ == "__main__":
    main()
