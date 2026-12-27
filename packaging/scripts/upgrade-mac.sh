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
#   · plugins：新包已有的同名插件用新包（不混入旧文件）；旧包独有的第三方插件整目录回填。
#   · python/lib/python*/site-packages：只补新包没有的包，不覆盖新包自带的官方包 / 版本：
#       - 新包已有的 distribution（按 dist-info / egg-info 的 Name 归一化判断）整个跳过，
#         包括旧版遗留、新包已不再提供的顶层文件（依据旧 dist-info 的 RECORD / top_level.txt）；
#       - 其余旧包顶层条目，只有新 site-packages 里同名路径不存在才整份复制；
#       - 旧包独有 distribution 的 dist-info / egg-info 一并回填，方便 pip 识别；
#         若它的顶层模块与新包同名冲突，则跳过旧元数据并提示（新包优先）。
#     风险：按顶层路径合并，不合并同名目录内部；命名空间包（如 google.*）共享顶层目录时，
#     若新包已有该顶层目录，旧包里同命名空间的用户包不会被回填；新版本已删除的官方包会作为
#     “旧包独有”保留下来（与 Windows 跳过 site-packages 删除的行为一致）。
#
set -euo pipefail

APP="${SUGARAGENT_APP_PATH:-/Applications/SugarAgent.app}"
BACKUP_ROOT="${SUGARAGENT_UPGRADE_BACKUP_ROOT:-$HOME/Library/Application Support/SugarAgent-upgrade-backup}"
LAUNCH=1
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
  *) die "目前只支持 .zip 安装包（dmg 请手动拖拽替换）：$ZIP" ;;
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

has_old_app=0
OLD_R=""
if [ -d "$APP" ]; then
  has_old_app=1
  OLD_R="$APP/Contents/Resources/runtime"
  [ -d "$OLD_R" ] || die "旧 app 缺少 Contents/Resources/runtime，拒绝继续（避免误删）：$OLD_R"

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

backup_user_data() {
  local R="$1"
  local src dst label
  cp_backup_part() {
    src="$1"; dst="$2"; label="$3"
    if ! cp -R "$src" "$dst"; then
      die "备份 ${label} 失败：${src} → ${dst}（磁盘空间或权限不足？）。旧 app 未被修改；未完成的备份目录 ${BACKUP} 可删"
    fi
  }

  log "· 备份用户态 → $BACKUP"
  if [ -f "$R/app/.env" ]; then
    mkdir -p "$BACKUP/app"
    cp -p "$R/app/.env" "$BACKUP/app/.env" || die "备份 app/.env 失败"
  fi
  for part in .config workspace plugins .sugaragent; do
    if [ -d "$R/$part" ]; then
      cp_backup_part "$R/$part" "$BACKUP/$part" "$part"
      log "  + $part"
    fi
  done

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

normalize_dist_name() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | sed -E 's/[-_.]+/-/g'
}

metadata_dist_name() {
  local entry="$1"
  local meta=""
  local raw=""
  case "$entry" in
    *.dist-info)
      [ -f "$entry/METADATA" ] && meta="$entry/METADATA"
      ;;
    *.egg-info)
      if [ -d "$entry" ] && [ -f "$entry/PKG-INFO" ]; then
        meta="$entry/PKG-INFO"
      elif [ -f "$entry" ]; then
        meta="$entry"
      fi
      ;;
  esac
  if [ -n "$meta" ]; then
    raw="$(awk -F': *' 'tolower($1)=="name" {print $2; exit}' "$meta" 2>/dev/null | tr -d '\r' || true)"
  fi
  if [ -z "$raw" ]; then
    raw="$(basename "$entry")"
    raw="${raw%.dist-info}"
    raw="${raw%.egg-info}"
    case "$raw" in
      *-*) raw="${raw%-*}" ;;
    esac
  fi
  [ -n "$raw" ] && normalize_dist_name "$raw"
}

dist_owned_toplevel() {
  local entry="$1"
  local name="$2"
  if [ -d "$entry" ] && [ -f "$entry/RECORD" ]; then
    awk -F',' '
      {
        p = $1
        gsub(/^"/, "", p)
        gsub(/"$/, "", p)
        sub(/^\.\//, "", p)
        if (p == "" || p ~ /^\.\.\// || p ~ /^\//) next
        split(p, parts, "/")
        if (parts[1] != "" && parts[1] != ".") print parts[1]
      }
    ' "$entry/RECORD"
  elif [ -d "$entry" ] && [ -f "$entry/top_level.txt" ]; then
    awk '
      NF {
        p = $1
        sub(/^\.\//, "", p)
        split(p, parts, "/")
        if (parts[1] != "" && parts[1] != ".") print parts[1]
      }
    ' "$entry/top_level.txt"
  elif [ -n "$name" ]; then
    printf '%s\n' "$name"
    printf '%s\n' "${name//-/_}"
  fi
}

merge_site_packages() {
  local old_site="$1"
  local new_site="$2"
  local work="$STAGING/site-work"
  local meta name entry base top conflict owned_file
  local copied=0 skipped_existing=0 skipped_stale=0

  rm -rf "$work"
  mkdir -p "$work" || die "无法创建临时目录：$work"
  : > "$work/new_dists.txt"
  : > "$work/superseded_toplevel.txt"
  : > "$work/new_original.txt"
  # Capture find failures here. Process substitution would hide the exit
  # status and could silently leave a partial set of packages behind.
  find "$new_site" -mindepth 1 -maxdepth 1 -print0 > "$work/new.entries"
  find "$old_site" -mindepth 1 -maxdepth 1 -print0 > "$work/old.entries"
  find "$new_site" -mindepth 1 -maxdepth 1 \( -name '*.dist-info' -o -name '*.egg-info' \) -print0 > "$work/new.meta"
  find "$old_site" -mindepth 1 -maxdepth 1 \( -name '*.dist-info' -o -name '*.egg-info' \) -print0 > "$work/old.meta"

  # 记录合并前新包已有的顶层路径，后面判断“旧包独有包是否与新包冲突”要用原始名单
  while IFS= read -r -d '' entry; do
    basename "$entry" >> "$work/new_original.txt"
  done < "$work/new.entries"

  # 新包已有的 distribution 名单（PEP 503 归一化名称）
  while IFS= read -r -d '' meta; do
    name="$(metadata_dist_name "$meta" || true)"
    [ -n "$name" ] && printf '%s\n' "$name" >> "$work/new_dists.txt"
  done < "$work/new.meta"
  if [ -s "$work/new_dists.txt" ]; then
    sort -u "$work/new_dists.txt" > "$work/new_dists.sorted"
    mv "$work/new_dists.sorted" "$work/new_dists.txt"
  fi

  # 旧包中与新包同名的 distribution：不覆盖，并收集其旧版遗留的顶层路径
  while IFS= read -r -d '' meta; do
    name="$(metadata_dist_name "$meta" || true)"
    [ -n "$name" ] || name="$(basename "$meta")"
    if grep -Fqx "$name" "$work/new_dists.txt"; then
      dist_owned_toplevel "$meta" "$name" >> "$work/superseded_toplevel.txt" 2>/dev/null || true
    fi
  done < "$work/old.meta"
  if [ -s "$work/superseded_toplevel.txt" ]; then
    sort -u "$work/superseded_toplevel.txt" > "$work/superseded_toplevel.sorted"
    mv "$work/superseded_toplevel.sorted" "$work/superseded_toplevel.txt"
  fi

  # 先合并普通顶层条目：目标不存在才复制；新包已有或旧版官方遗留都跳过
  while IFS= read -r -d '' entry; do
    base="$(basename "$entry")"
    case "$base" in
      __pycache__|.DS_Store) continue ;;
      *.dist-info|*.egg-info) continue ;;
    esac
    if [ -e "$new_site/$base" ] || [ -L "$new_site/$base" ]; then
      skipped_existing=$((skipped_existing + 1))
      continue
    fi
    if grep -Fqx "$base" "$work/superseded_toplevel.txt"; then
      skipped_stale=$((skipped_stale + 1))
      echo "  - ${base}（旧版官方包遗留，新包已不含，跳过）"
      continue
    fi
    if ! cp -R "$entry" "$new_site/$base"; then
      die "回填 Python 包 ${base} 失败：${entry} → ${new_site}/${base}"
    fi
    copied=$((copied + 1))
    echo "  + ${base}（Python 包）"
  done < "$work/old.entries"

  # 再处理旧包独有的 dist-info / egg-info 元数据
  owned_file="$work/owned.tmp"
  while IFS= read -r -d '' meta; do
    name="$(metadata_dist_name "$meta" || true)"
    [ -n "$name" ] || name="$(basename "$meta")"
    if grep -Fqx "$name" "$work/new_dists.txt"; then
      continue
    fi
    dist_owned_toplevel "$meta" "$name" > "$owned_file" 2>/dev/null || true
    conflict=0
    while IFS= read -r top; do
      [ -n "$top" ] || continue
      if grep -Fqx "$top" "$work/new_original.txt"; then
        conflict=1
        break
      fi
    done < "$owned_file"
    if [ "$conflict" = "1" ]; then
      warn "Python 包 ${name} 与新包顶层模块同名，跳过旧元数据（新包优先）"
      continue
    fi
    base="$(basename "$meta")"
    if [ -e "$new_site/$base" ] || [ -L "$new_site/$base" ]; then
      continue
    fi
    if ! cp -R "$meta" "$new_site/$base"; then
      die "回填 Python 包元数据 ${base} 失败：${meta} → ${new_site}/${base}"
    fi
    echo "  + ${base}（Python 包元数据）"
  done < "$work/old.meta"

  log "  · Python 包合并：新增 ${copied} 项，新包已有同名路径跳过 ${skipped_existing} 项，旧版官方遗留跳过 ${skipped_stale} 项"
}

restore_user_data() {
  local R="$1"
  local part entry name

  log "· 还原用户数据"
  if [ -f "$BACKUP/app/.env" ]; then
    cp -p "$BACKUP/app/.env" "$R/app/.env" || die "还原 app/.env 失败"
  fi
  for part in .config workspace .sugaragent; do
    if [ -d "$BACKUP/$part" ]; then
      rm -rf "$R/$part" || die "清理新包 ${part} 失败"
      mkdir -p "$R" || die "创建 runtime 目录失败：$R"
      cp -R "$BACKUP/$part" "$R/$part" || die "还原 ${part} 失败：${BACKUP}/${part} → ${R}/${part}"
      log "  + $part"
    fi
  done

  if [ -d "$BACKUP/plugins" ]; then
    log "· 回填插件（同名用新包，旧包独有才补）"
    mkdir -p "$R/plugins" || die "创建 plugins 目录失败：$R/plugins"
    find "$BACKUP/plugins" -mindepth 1 -maxdepth 1 -print0 > "$STAGING/plugins.entries"
    while IFS= read -r -d '' entry; do
      name="$(basename "$entry")"
      case "$name" in
        __pycache__|.DS_Store) continue ;;
      esac
      if [ -e "$R/plugins/$name" ] || [ -L "$R/plugins/$name" ]; then
        echo "  = ${name}（新包已自带，跳过）"
      else
        if ! cp -R "$entry" "$R/plugins/$name"; then
          die "回填插件 ${name} 失败：${entry} → ${R}/plugins/${name}"
        fi
        echo "  + ${name}"
      fi
    done < "$STAGING/plugins.entries"
  fi

  local old_site pyver new_site candidate
  local found_new
  shopt -s nullglob
  for old_site in "$BACKUP"/python/lib/python*/site-packages; do
    [ -d "$old_site" ] || continue
    pyver="$(basename "$(dirname "$old_site")")"
    new_site="$R/python/lib/$pyver/site-packages"
    if [ ! -d "$new_site" ]; then
      found_new=""
      for candidate in "$R"/python/lib/python*/site-packages; do
        [ -d "$candidate" ] || continue
        found_new="$candidate"
        break
      done
      if [ -z "$found_new" ]; then
        warn "新包没有 python/lib/python*/site-packages，跳过 Python 包回填（旧包备份在 ${old_site}）"
        continue
      fi
      new_site="$found_new"
      warn "Python 版本目录不同（旧 ${pyver} → 新 $(basename "$(dirname "$new_site")")）：已尝试回填，含 C 扩展的旧包可能不兼容，必要时重装"
    fi
    merge_site_packages "$old_site" "$new_site"
  done
  shopt -u nullglob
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
  log "备份留在：${BACKUP}（确认无误后可删）"
fi
