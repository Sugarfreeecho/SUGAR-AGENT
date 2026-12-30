#!/usr/bin/env bash
# SugarAgent macOS 升级脚本：替换 .app 的同时保住用户态，对齐 Windows NSIS 的覆盖升级行为。
#
# 为什么需要它：桌面版把用户数据放在 app 包内部
#   Contents/Resources/runtime/{app/.env,.config,workspace,plugins,.sugaragent}
#   Contents/Resources/runtime/python/lib/python*/site-packages
# 直接替换 /Applications/SugarAgent.app 会把会话、模型档案、装在插件目录里的第三方插件代码，
# 以及用户额外 pip 安装的 Python 包一起删掉（2026-12-12 升级 1.5.8 时就是这么丢掉 sugar-assistant 的）。
#
# 用法：
#   bash upgrade-mac.sh /path/to/SugarAgent-1.5.9-arm64.zip
#   bash upgrade-mac.sh /path/to/xxx.zip --no-launch
#   bash upgrade-mac.sh /path/to/xxx.zip --no-launch --app /path/to/SugarAgent.app --backup-root /path/to/backups
#
# 也可用环境变量覆盖默认路径（测试 / 多实例用）：
#   SUGARAGENT_APP_PATH              默认 /Applications/SugarAgent.app
#   SUGARAGENT_UPGRADE_BACKUP_ROOT   默认 ~/Library/Application Support/SugarAgent-upgrade-backup
#
# 保留策略（与 Windows NSIS 对齐）：
#   · app/.env、.config（含 .config/python-site）、workspace、.sugaragent：旧包有就完整回填。
#   · plugins：同名插件仅按身份恢复数据，旧包独有插件整目录回填。
#   · Python：按发行包和 RECORD 识别旧版残留。共享命名空间补齐用户子模块。
#     不明冲突和 Python 版本目录变化均停止切换，保留旧包和备份。
#
set -euo pipefail

APP="${SUGARAGENT_APP_PATH:-/Applications/SugarAgent.app}"
BACKUP_ROOT="${SUGARAGENT_UPGRADE_BACKUP_ROOT:-$HOME/Library/Application Support/SugarAgent-upgrade-backup}"
LAUNCH=1
FULL_COPY=0
REQUIRE_SEALED=0
ZIP=""
STAGING=""
SWITCHING=0
COMMITTED=0
OLD_APP=""
BACKUP=""

usage() {
  cat <<'EOF'
用法: bash upgrade-mac.sh <SugarAgent-x.y.z-arm64.zip> [--no-launch] [--app PATH] [--backup-root DIR]

  --no-launch        升级完成后不启动 SugarAgent
  --full-copy        不请求文件系统克隆，备份与还原均执行普通复制
  --require-sealed   回填后再次严格验签，签名失效则保留旧安装并退出
  --app PATH         目标 app 路径（默认 /Applications/SugarAgent.app）
  --backup-root DIR  备份根目录（默认 ~/Library/Application Support/SugarAgent-upgrade-backup）

环境变量 SUGARAGENT_APP_PATH / SUGARAGENT_UPGRADE_BACKUP_ROOT 与对应参数等价。
EOF
}

log() { printf '%s\n' "$*"; }
warn() { printf '! %s\n' "$*" >&2; }
die() { printf '✖ %s\n' "$*" >&2; exit 1; }

cleanup() {
  local code=$?
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  # Never clean up the only copy of the old bundle on an unexpected exit.
  if [ "$SWITCHING" = 1 ] && [ "$COMMITTED" = 0 ]; then
    [ "$code" != 0 ] || code=1
    if [ -d "$OLD_APP" ] || [ "$has_old_app" = 0 ]; then
      if [ -d "$APP" ] && { ! stop_running_app || ! mv "$APP" "$STAGING/failed.app"; }; then
        warn "无法安全移走新版本，已保留临时目录：$STAGING"
        exit "$code"
      fi
      if [ -d "$OLD_APP" ]; then
        if ! mv "$OLD_APP" "$APP"; then
          warn "回滚失败，旧版本保留在：$OLD_APP"
          exit "$code"
        fi
        warn "已回滚到旧版本：$APP"
      fi
      # The failed process may have accepted work before the health check.
      # Never discard its runtime or fold those writes into the old generation.
      if [ -d "$STAGING/failed.app" ]; then
        if [ -z "$BACKUP" ] || [ -e "$BACKUP/failed-runtime" ] ||
           ! mv "$STAGING/failed.app/Contents/Resources/runtime" "$BACKUP/failed-runtime"; then
          warn "启动失败，保留新实例目录供恢复：$STAGING/failed.app"
          exit "$code"
        fi
        warn "新实例运行目录已保留：$BACKUP/failed-runtime"
      fi
    fi
  fi
  if [ -n "$STAGING" ] && [ -d "$STAGING" ]; then
    rm -rf "$STAGING" 2>/dev/null || true
  fi
  exit "$code"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

while [ $# -gt 0 ]; do
  case "$1" in
    --no-launch) LAUNCH=0 ;;
    --full-copy) FULL_COPY=1 ;;
    --require-sealed) REQUIRE_SEALED=1 ;;
    --app)
      [ $# -ge 2 ] || die "--app 需要路径参数"
      APP="$2"
      shift
      ;;
    --backup-root)
      [ $# -ge 2 ] || die "--backup-root 需要目录参数"
      BACKUP_ROOT="$2"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      die "未知参数：${1}（用法见 --help）"
      ;;
    *)
      [ -z "$ZIP" ] || die "多余参数：$1"
      ZIP="$1"
      ;;
  esac
  shift
done

[ -n "$ZIP" ] || { usage >&2; die "缺少安装包路径"; }
ZIP_LOWER="$(printf '%s' "$ZIP" | tr '[:upper:]' '[:lower:]')"
case "$ZIP_LOWER" in
  *.zip) ;;
  *) die "目前只支持 .zip 安装包（请勿直接拖拽覆盖含有用户数据的旧安装）：$ZIP" ;;
esac
[ -f "$ZIP" ] || die "找不到安装包：$ZIP"

[ -n "$APP" ] && [ -n "$BACKUP_ROOT" ] || die "应用路径和备份目录不能为空"
APP_PARENT="$(dirname "$APP")"
mkdir -p "$APP_PARENT" || die "无法创建目录：$APP_PARENT"
APP_PARENT="$(cd "$APP_PARENT" && pwd -P)"
APP="$APP_PARENT/$(basename "$APP")"
[ ! -L "$APP" ] || die "目标是符号链接，请指定真实应用路径：$APP"
[ ! -e "$APP" ] || [ -d "$APP" ] || die "目标不是应用目录：$APP"
STAGING="$(mktemp -d "$APP_PARENT/.sugaragent-upgrade.XXXXXX")" || die "无法创建临时目录：$APP_PARENT"

log "· 解包 $(basename "$ZIP")（先解到临时目录校验）"
if ! ditto -x -k "$ZIP" "$STAGING/unpacked"; then
  die "解包失败：${ZIP}（文件损坏或不是 zip）；旧 app 未改动"
fi
NEW_APP="$STAGING/unpacked/SugarAgent.app"
NEW_R="$NEW_APP/Contents/Resources/runtime"
[ -d "$NEW_APP" ] && [ ! -L "$NEW_APP" ] || die "安装包里没有 SugarAgent.app：${ZIP}；旧 app 未改动"
[ -d "$NEW_R" ] || die "安装包缺少 Contents/Resources/runtime：${ZIP}；旧 app 未改动"
[ -s "$NEW_R/app/main.py" ] || die "安装包 runtime 不完整（缺少 app/main.py）：${ZIP}；旧 app 未改动"
[ -s "$NEW_R/runtime-manifest.json" ] || die "安装包缺少 runtime-manifest.json"
for exe in "$NEW_APP/Contents/MacOS/SugarAgent" "$NEW_R/python/bin/python3" "$NEW_R/node/node"; do
  [ -f "$exe" ] && [ -x "$exe" ] || die "安装包缺少可执行程序：$exe"
done
[ -s "$NEW_APP/Contents/Resources/app.asar" ] || die "安装包缺少桌面入口 app.asar"
[ "$(plutil -extract CFBundleExecutable raw -o - "$NEW_APP/Contents/Info.plist" 2>/dev/null)" = SugarAgent ] ||
  die "安装包的 Info.plist 无效"
# build-mac.mjs verifies even ad-hoc signatures. Check the pristine bundle
# before inserting any user files, and before stopping the working installation.
codesign --verify --deep --strict "$NEW_APP" || die "安装包签名校验失败，旧 app 未改动"

check_roots() {
  local bundle="$1" base="$1/Contents/Resources/runtime" part
  for part in "$bundle/Contents" "$bundle/Contents/Resources" "$base" "$base/app" \
              "$base/.config" "$base/.config/python-site" "$base/workspace" "$base/logs" \
              "$base/plugins" "$base/.sugaragent" "$base/python" "$base/python/lib" \
              "$base"/python/lib/python* "$base"/python/lib/python*/site-packages; do
    if [ -L "$part" ] || { [ -e "$part" ] && [ ! -d "$part" ]; }; then
      die "升级路径类型不明或重定向：$part"
    fi
  done
  if [ -L "$base/app/.env" ] || { [ -e "$base/app/.env" ] && [ ! -f "$base/app/.env" ]; }; then
    die "配置文件缺失或重定向：$base/app/.env"
  fi
}
check_roots "$NEW_APP"
has_old_app=0
OLD_R=""
if [ -d "$APP" ]; then
  has_old_app=1
  OLD_R="$APP/Contents/Resources/runtime"
  [ -d "$OLD_R" ] || die "旧 app 缺少 Contents/Resources/runtime，拒绝继续（避免误删）：$OLD_R"
  check_roots "$APP"

  mkdir -p "$BACKUP_ROOT" || die "无法创建备份目录：$BACKUP_ROOT"
  BACKUP_ROOT="$(cd "$BACKUP_ROOT" && pwd -P)"
  case "$BACKUP_ROOT/" in "$APP/"*) die "备份目录不能位于被替换的应用内" ;; esac
  BACKUP="$(mktemp -d "$BACKUP_ROOT/$(date +%Y%m%d-%H%M%S).XXXXXX")" || die "无法创建备份目录：$BACKUP_ROOT"
else
  log "· 没有已安装的 app（${APP}），按全新安装处理"
fi

# macOS ps comm reports the executable path without argv. An editor may have
# a workspace file open without belonging to this instance.
app_pids() {
  ps -axww -o pid=,comm= | UPGRADE_APP="$APP" awk '
    {
      pid = $1
      sub(/^[[:space:]]*[0-9]+[[:space:]]+/, "")
      if (index($0, ENVIRON["UPGRADE_APP"] "/Contents/") == 1) print pid
    }'
}

stop_running_app() {
  local pids pid exe attempt
  pids="$(app_pids)" || { warn "无法确认运行进程"; return 1; }
  [ -n "$pids" ] || return 0
  log "· 停止正在运行的 SugarAgent"
  # Electron handles SIGTERM and shuts down its backend. The same bundled
  # Python or Node binary may also be running an independent user task.
  while IFS= read -r pid; do
    exe="$(ps -p "$pid" -o comm= 2>/dev/null)" || continue
    if [ "$exe" = "$APP/Contents/MacOS/SugarAgent" ]; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done <<< "$pids"
  for ((attempt=0; attempt<15; attempt++)); do
    sleep 1
    pids="$(app_pids)" || { warn "无法确认运行进程"; return 1; }
    [ -n "$pids" ] || return 0
  done
  warn "仍有进程占用 ${APP}，已停止升级（PID: $(echo "$pids" | tr '\n' ' ')）"
  return 1
}

# Never update an existing recovery point. The new generation stays usable
# independently even after either side writes to an APFS clone.
copy_tree() {
  local src="$1" dst="$2" scratch
  COPY_METHOD=copy
  [ ! -e "$dst" ] && [ ! -L "$dst" ] || die "目标路径已存在：$dst"
  if [ "$FULL_COPY" = 0 ] && [ "$(stat -f %d "$src")" = "$(stat -f %d "$(dirname "$dst")")" ]; then
    scratch="$(mktemp -d "$(dirname "$dst")/.clone.XXXXXXXX")" || die "无法创建复制暂存目录"
    if cp -cRpP "$src" "$scratch/content"; then
      mv "$scratch/content" "$dst" || die "无法发布克隆副本：$dst"
      rmdir "$scratch" || die "无法清理复制暂存目录"
      COPY_METHOD=clone-requested
      return
    fi
    # Only our failed, uncommitted clone attempt may be removed.
    rm -rf "$scratch" || die "无法清理未完成的克隆"
    warn "克隆不可用，改为完整复制"
  fi
  cp -RpP "$src" "$dst"
}

backup_user_data() {
  local R="$1"
  local src dst label
  cp_backup_part() {
    src="$1"; dst="$2"; label="$3"
    if ! copy_tree "$src" "$dst"; then
      die "备份 ${label} 失败：${src} → ${dst}（磁盘空间或权限不足？）。旧 app 未被修改；未完成的备份目录 ${BACKUP} 可删"
    fi
    printf '%s\t%s\n' "$COPY_METHOD" "$label" >> "$BACKUP/copy-methods.tsv"
  }

  log "· 备份用户态 → $BACKUP"
  if [ -f "$R/app/.env" ]; then
    mkdir -p "$BACKUP/app"
    cp -p "$R/app/.env" "$BACKUP/app/.env" || die "备份 app/.env 失败"
  fi
  for part in .config workspace plugins .sugaragent logs; do
    if [ -d "$R/$part" ]; then
      cp_backup_part "$R/$part" "$BACKUP/$part" "$part"
      log "  + $part"
    fi
  done

  # A fresh desktop pilot keeps these two mutable roots outside the .app.
  # Include them in recovery generations, never copy them back into runtime.
  local home="$HOME/Library/Application Support/SugarAgent"
  local profile="$home/runtime-data-v1" marker="$home/.sugaragent-profile" dir
  if [ -e "$marker" ] || [ -L "$marker" ] || [ -e "$profile" ] || [ -L "$profile" ]; then
    [ ! -L "$home" ] && [ ! -L "$marker" ] && [ -f "$marker" ] &&
      [ "$(stat -f '%u:%Lp:%l:%z' "$marker")" = "$UID:600:1:3" ] &&
      [ "$(cat "$marker")" = v1 ] || die "用户目录标记无效，未修改旧安装"
    for dir in "$profile" "$profile/workspace" "$profile/python-site"; do
      [ -d "$dir" ] && [ ! -L "$dir" ] && [ "$(stat -f '%u:%Lp' "$dir")" = "$UID:700" ] ||
        die "持久目录缺失或权限不符，未修改旧安装"
    done
    case "$BACKUP_ROOT/" in "$(cd "$profile" && pwd -P)/"*) die "备份目录不能位于持久目录内" ;; esac
    for dir in "$R/workspace" "$R/.config/python-site" "$home/workspace"; do
      if [ -e "$dir" ] || [ -L "$dir" ]; then die "检测到两套工作区或机主依赖，未修改旧安装"; fi
    done
    mkdir -m 700 "$BACKUP/desktop-profile"
    cp -p "$marker" "$BACKUP/desktop-profile/.sugaragent-profile"
    cp_backup_part "$profile" "$BACKUP/desktop-profile/runtime-data-v1" desktop-profile
  fi

  local site pyver
  local had_site=0
  shopt -s nullglob
  for site in "$R"/python/lib/python*/site-packages; do
    [ -d "$site" ] || continue
    pyver="$(basename "$(dirname "$site")")"
    mkdir -p "$BACKUP/python/lib/$pyver" || die "无法创建备份目录：$BACKUP/python/lib/$pyver"
    cp_backup_part "$site" "$BACKUP/python/lib/$pyver/site-packages" "python/$pyver/site-packages"
    log "  + python/lib/$pyver/site-packages"
    had_site=1
  done
  shopt -u nullglob
  if [ "$had_site" = "0" ]; then
    log "  （旧包没有 python/lib/python*/site-packages，跳过）"
  fi
}

# Keep this script standalone. Use the signed, staged interpreter, never site hooks
# or modules from the old package. Only write to staging and the new backup.
restore_overlaps() {
  "$NEW_R/python/bin/python3" -I -S -B - "$BACKUP" "$NEW_R" "$STAGING/merge.ok" "$OLD_R" <<'PY_MERGE'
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

backup, runtime, marker, previous_runtime = map(Path, sys.argv[1:])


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


check_release(previous_runtime)
check_release(runtime)
for layer in (backup / ".config/python-site", backup / "desktop-profile/runtime-data-v1/python-site"):
    if layer.exists():
        check_native(layer)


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


old_plugins, new_plugins = backup / "plugins", runtime / "plugins"
require_plain(old_plugins)
require_plain(new_plugins)
if old_plugins.is_dir():
    for old in old_plugins.iterdir():
        new = new_plugins / old.name
        if not os.path.lexists(new):
            if old.is_dir() and not old.is_symlink():
                check_native(old)
            continue
        require_plain(old)
        require_plain(new)
        if not old.is_dir() or not new.is_dir() or plugin_id(old) != plugin_id(new):
            raise RuntimeError(f"同名插件标识或类型不同，停止迁移 {old.name}")
        state = ["state", ".state", "state.json", "data", ".data", "storage"]
        for db in ("state.db", "state.sqlite", "state.sqlite3"):
            state.append(db)
            for suffix in ("-wal", "-shm", "-journal"):
                if os.path.lexists(old / (db + suffix)) and not (old / db).is_file():
                    raise RuntimeError(f"数据库伴随文件缺少原库 {old.name}/{db}")
                state.append(db + suffix)
        for name in state:
            source = old / name
            if not os.path.lexists(source):
                continue
            restore_state(source, new / name)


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


def merge_site(old, new):
    require_plain(old)
    require_plain(new)
    if not new.is_dir():
        raise RuntimeError(f"Python ABI 目录变化，停止自动回填 {old.parent.name}")
    bundled = {name for name, *_ in distributions(new)}
    previous = list(distributions(old))
    obsolete, stale_roots = set(), set()
    for name, _, files, roots in previous:
        if name in bundled:
            obsolete.update(files)
            stale_roots.update(roots)
            obsolete.add(Path(name.replace("-", "_") + ".py"))
    restored = set()
    copied_roots = set()

    def merge_dir(src, dst):
        for entry in src.iterdir():
            if entry.name in ("__pycache__", ".DS_Store") or entry.name.endswith((".dist-info", ".egg-info")):
                continue
            rel = entry.relative_to(old)
            target = dst / entry.name
            if rel in obsolete:
                continue
            if os.path.lexists(target):
                # Only PEP 420 namespace directories permit merging. Replacing
                # pieces of an ordinary package can silently mix two versions.
                if (not entry.is_symlink() and not target.is_symlink()
                        and entry.is_dir() and target.is_dir()
                        and not any(os.path.lexists(d / "__init__.py") for d in (entry, target))):
                    merge_dir(entry, target)
                elif (not (src == old and entry.name in stale_roots)
                      and not (entry.is_file() and target.is_file()
                               and not entry.is_symlink() and not target.is_symlink()
                               and filecmp.cmp(entry, target, shallow=False))):
                    raise RuntimeError(f"用户依赖与新包冲突：{entry}")
                continue
            if src == old and entry.name in stale_roots:
                continue
            if src != old:
                require_plain(entry)
                if entry.name.endswith((".pyc", ".pth")):
                    continue
            if entry.is_symlink():
                target.symlink_to(os.readlink(entry))
            elif entry.is_dir():
                # An old distribution may own a subset of a shared namespace.
                if src != old:
                    target.mkdir(mode=stat.S_IMODE(entry.stat().st_mode))
                    merge_dir(entry, target)
                else:
                    check_native(entry)
                    shutil.copytree(entry, target, symlinks=True)
            elif entry.is_file():
                check_native(entry)
                shutil.copy2(entry, target)
            else:
                raise RuntimeError(f"未知 Python 依赖文件 {entry}")
            if src == old:
                copied_roots.add(entry.name)
            restored.add(rel)

    merge_dir(old, new)
    for name, meta, files, roots in previous:
        target = new / meta.name
        if name in bundled or os.path.lexists(target):
            continue
        if files:
            complete = all(p.parts[0] in copied_roots or p in restored for p in files)
        else:
            complete = not any(os.path.lexists(new / root) and root not in copied_roots for root in roots)
        if not complete:
            raise RuntimeError(f"无法完整保留 Python 包 {name}，旧安装未替换")
        if meta.is_dir():
            shutil.copytree(meta, target, symlinks=True)
        else:
            shutil.copy2(meta, target)


for site in (backup / "python/lib").glob("python*/site-packages"):
    target = runtime / site.relative_to(backup)
    for directory in (runtime / "python", runtime / "python/lib", target.parent):
        require_plain(directory)
    merge_site(site, target)
# A generation is self-contained. Clones never require another directory to
# remain available. Record release manifest digests, not user file contents.
def release(base):
    path = base / "runtime-manifest.json"
    require_plain(path)
    if not path.is_file():
        return None
    data = path.read_bytes()
    return {"manifestSha256": hashlib.sha256(data).hexdigest()}


roots = {}
for entry in sorted(backup.iterdir()):
    info = entry.lstat()
    roots[entry.name] = {"mode": format(stat.S_IMODE(info.st_mode), "04o"),
                         "uid": info.st_uid, "gid": info.st_gid}
with (backup / "backup-manifest.json").open("x", encoding="utf8") as handle:
    json.dump({"format": 1, "generation": backup.name, "roots": roots,
               "source": release(previous_runtime), "target": release(runtime)}, handle)
    handle.flush()
    os.fsync(handle.fileno())
marker.touch(exist_ok=False)
PY_MERGE
  [ -f "$STAGING/merge.ok" ] || die "未完成用户态校验，旧安装未替换"
}

restore_user_data() {
  local R="$1"
  local part entry name

  log "· 还原用户数据"
  if [ -f "$BACKUP/app/.env" ]; then
    cp -p "$BACKUP/app/.env" "$R/app/.env" || die "还原 app/.env 失败"
  fi
  for part in .config workspace .sugaragent logs; do
    if [ -d "$BACKUP/$part" ]; then
      rm -rf "$R/$part" || die "清理新包 ${part} 失败"
      mkdir -p "$R" || die "创建 runtime 目录失败：$R"
      copy_tree "$BACKUP/$part" "$R/$part" || die "还原 ${part} 失败：${BACKUP}/${part} → ${R}/${part}"
      log "  + $part"
    fi
  done

  restore_overlaps
  if [ -d "$BACKUP/plugins" ]; then
    log "· 回填插件（同名插件已核验状态，补齐独有插件）"
    mkdir -p "$R/plugins" || die "创建 plugins 目录失败：$R/plugins"
    find "$BACKUP/plugins" -mindepth 1 -maxdepth 1 -print0 | sort -z > "$STAGING/plugins.entries"
    while IFS= read -r -d '' entry; do
      name="$(basename "$entry")"
      case "$name" in
        __pycache__|.DS_Store) continue ;;
      esac
      if [ -e "$R/plugins/$name" ] || [ -L "$R/plugins/$name" ]; then
        echo "  = ${name}（新包已自带，跳过）"
      else
        if ! copy_tree "$entry" "$R/plugins/$name"; then
          die "回填插件 ${name} 失败：${entry} → ${R}/plugins/${name}"
        fi
        echo "  + ${name}"
      fi
    done < "$STAGING/plugins.entries"
  fi

}

desktop_ready() {
  local pid="$1" status="$HOME/Library/Application Support/SugarAgent/desktop-status.json"
  local port backend instance reply="$STAGING/ready.json"
  [ -s "$status" ] || return 1
  # Electron writes "ready" only after matching the backend lifecycle instance.
  # Bind that report to our launch and the actual socket, even if 8192 is busy.
  cp "$status" "$STAGING/desktop.json" || return 1
  status="$STAGING/desktop.json"
  [ "$(plutil -extract desktopPid raw -o - "$status")" = "$pid" ] || return 1
  [ "$(plutil -extract runtimeDir raw -o - "$status")" = "$APP/Contents/Resources/runtime" ] || return 1
  [ "$(plutil -extract backendState raw -o - "$status")" = ready ] || return 1
  port="$(plutil -extract port raw -o - "$status")" || return 1
  backend="$(plutil -extract backendPid raw -o - "$status")" || return 1
  [[ "$port" =~ ^[1-9][0-9]{0,4}$ && "$backend" =~ ^[1-9][0-9]*$ ]] || return 1
  lsof -nP -a -p "$backend" -iTCP:"$port" -sTCP:LISTEN -t >/dev/null || return 1
  [ "$(curl --noproxy '*' -fsS -m 3 -o "$reply" -w '%{http_code}' "http://127.0.0.1:$port/api/ready")" = 200 ] || return 1
  [ "$(plutil -extract ok raw -o - "$reply")" = true ] || return 1
  [ "$(plutil -extract protocol raw -o - "$reply")" = myagent-lifecycle-v1 ] || return 1
  instance="$(plutil -extract instance_id raw -o - "$reply")" || return 1
  [ -n "$instance" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  log "· 新实例已就绪（端口 ${port}）"
}

if [ "$has_old_app" = 1 ]; then
  stop_running_app || die "无法安全停止旧版本，未执行替换"
  backup_user_data "$OLD_R"
  restore_user_data "$NEW_R"
  # The distributed artifact must always pass the pristine check above.
  # Never sign user plugins or dependencies on behalf of the distributor.
  if ! codesign --verify --deep --strict "$NEW_APP"; then
    if [ "$REQUIRE_SEALED" = 1 ]; then
      die "回填后签名校验失败，未切换旧安装。备份保留在：$BACKUP"
    fi
    warn "回填用户文件后不再满足严格签名校验。未重签，备份保留在：$BACKUP"
  fi
  remaining="$(app_pids)"
  [ -z "$remaining" ] || die "备份期间应用重新启动，已取消替换"
fi

log "· 替换 $APP"
OLD_APP="$STAGING/previous.app"
SWITCHING=1
if [ "$has_old_app" = 1 ]; then
  mv "$APP" "$OLD_APP" || die "无法移走旧 app：$APP"
fi
mv "$NEW_APP" "$APP" || die "无法安装新 app：$APP"

if [ "$LAUNCH" = 1 ]; then
  launch_log="$(mktemp "${TMPDIR:-/tmp}/sugaragent-launch.XXXXXX")"
  log "· 启动并等待新实例就绪，日志：$launch_log"
  (cd /tmp && exec env -u ELECTRON_RUN_AS_NODE "$APP/Contents/MacOS/SugarAgent") >"$launch_log" 2>&1 &
  launch_pid=$!
  deadline=$((SECONDS + 190))
  until desktop_ready "$launch_pid" 2>>"$launch_log"; do
    kill -0 "$launch_pid" 2>/dev/null || die "新实例启动失败，日志：$launch_log"
    [ "$SECONDS" -lt "$deadline" ] || die "新实例未就绪，日志：$launch_log"
    sleep 1
  done
fi
COMMITTED=1
log "· 安装完成：$APP"
version="$(plutil -extract CFBundleShortVersionString raw -o - "$APP/Contents/Info.plist" 2>/dev/null)" && log "· 版本：$version"
if [ -n "$BACKUP" ]; then
  log "备份留在：${BACKUP}（保留用于回滚）"
fi
