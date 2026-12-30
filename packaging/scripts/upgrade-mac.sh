#!/usr/bin/env bash
# Signed macOS upgrades. The shipped runtime is always read-only.
# All mutable content and recovery generations remain outside the new .app.
set -euo pipefail
umask 077
APP="${SUGARAGENT_APP_PATH:-/Applications/SugarAgent.app}"
BACKUP_ROOT="${SUGARAGENT_UPGRADE_BACKUP_ROOT:-$HOME/Library/Application Support/SugarAgent-upgrade-backup}"
LAUNCH=1
FULL_COPY=0
ACTION=upgrade
ZIP=""
STAGING=""
SWITCHING=0
COMMITTED=0
BACKUP=""

NONCE=""
BUNDLE_STORE=""
RUNNER=""
usage() {
  cat <<'EOF'
用法: bash upgrade-mac.sh <SugarAgent.zip> [--no-launch] [--app PATH] [--backup-root DIR]
  --no-launch        完成切换但不启动桌面
  --full-copy        对备份和数据目录执行完整复制
  --require-sealed   兼容旧参数。新版始终强制验证签名
  --recover          恢复中断前的应用与用户目录，不继续安装
  --rollback         回退最近一次完成的升级，单独保留升级后的写入
  --app PATH         目标 .app
  --backup-root DIR  每次使用新的独立备份目录
EOF
}

log() { printf '%s\n' "$*"; }
warn() { printf '! %s\n' "$*" >&2; }
die() { printf '✖ %s\n' "$*" >&2; exit 1; }

transaction() {
  "$RUNNER/python/bin/python3" -I -B "$RUNNER/app/mac_migrate.py" "$1" "$APP" \
    "$NONCE" "$NEW_APP" "$BACKUP" "$FULL_COPY"
}

cleanup() {
  local code=$?
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  if [ "$SWITCHING" = 1 ] && [ "$COMMITTED" = 0 ]; then
    [ "$code" != 0 ] || code=1
    if [ -d "$APP" ] && ! stop_running_app; then
      warn "应用仍在使用，请停写后执行 --recover"
      exit "$code"
    fi
    transaction abort || warn "未完成回滚，保留全部代次，请执行 --recover"
  fi
  # The directory contains only the freshly unpacked distribution and its
  # private runner. Never put the previous bundle or user files here.
  if [ -n "$STAGING" ] && [ -d "$STAGING" ]; then
    chmod -RP u+w "$STAGING" 2>/dev/null || true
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
    --require-sealed) : ;;
    --recover|--rollback)
      [ "$ACTION" = upgrade ] || die "不能同时执行恢复和回滚"
      ACTION="${1#--}"
      ;;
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
# before running a helper or stopping the working installation.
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
for component in mac_profile.py mac_migrate.py; do
  [ -f "$NEW_R/app/$component" ] && [ ! -L "$NEW_R/app/$component" ] ||
    die "升级包不支持只读应用和持久目录"
done
[ "$(plutil -extract persistentLayout raw -o - "$NEW_R/runtime-manifest.json" 2>/dev/null)" = 2 ] ||
  die "旧格式安装包不支持只读升级"
has_old_app=0
OLD_R=""
if [ -d "$APP" ]; then
  has_old_app=1
  OLD_R="$APP/Contents/Resources/runtime"
  [ -d "$OLD_R" ] || die "旧 app 缺少 Contents/Resources/runtime，拒绝继续（避免误删）：$OLD_R"
  check_roots "$APP"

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

# Never depend on an executable under the destination after moving it. The
# private runner is made only from the verified distribution, never the old site.
RUNNER="$STAGING/runner"
mkdir -m 700 -p "$RUNNER/app"
cp -p "$NEW_R/app/mac_profile.py" "$NEW_R/app/mac_migrate.py" "$RUNNER/app/"
cp -p "$NEW_R/runtime-manifest.json" "$RUNNER/"
ditto "$NEW_R/python" "$RUNNER/python" || die "无法准备已验证的迁移解释器"
NONCE="$("$RUNNER/python/bin/python3" -I -S -B -c 'import secrets;print(secrets.token_hex(16))')"
BUNDLE_STORE="$APP_PARENT/.sugaragent-release-$NONCE"
if [ "$ACTION" != recover ] && [ -e "$HOME/Library/Application Support/SugarAgent/.upgrade-pending" ]; then
  die "存在未完成的升级，停写后请先执行 --recover"
fi
if [ "$ACTION" != upgrade ]; then
  if [ -d "$APP" ]; then stop_running_app || die "无法安全关闭旧进程"; fi
  transaction "$ACTION" || die "无法确认恢复代次，已保留现场"
  exit 0
fi
# Validate the physical backup root before writing the first generation.
case "$BACKUP_ROOT/" in
  "$APP/"*|"$HOME/Library/Application Support/SugarAgent/"*) die "备份根目录与应用或用户目录重叠" ;;
esac
[ ! -L "$BACKUP_ROOT" ] || die "备份根目录重定向"
mkdir -p "$BACKUP_ROOT"
[ "$(cd "$BACKUP_ROOT" && pwd -P)" = "$BACKUP_ROOT" ] || die "请使用备份目录的真实绝对路径"
BACKUP="$(mktemp -d "$BACKUP_ROOT/$(date +%Y%m%d-%H%M%S).XXXXXX")"
if [ "$has_old_app" = 1 ]; then
  stop_running_app || die "无法安全停止旧版本，未执行替换"
fi
SWITCHING=1
transaction prepare || die "无法完成迁移校验，备份保留在 $BACKUP"
codesign --verify --deep --strict "$NEW_APP" || die "切换前签名无效"
remaining="$(app_pids)"
[ -z "$remaining" ] || die "备份期间应用重新启动，已取消替换"
if [ "$has_old_app" = 1 ]; then
  mv "$APP" "$BUNDLE_STORE/previous.app" || die "无法保留旧安装"
fi
mv "$NEW_APP" "$APP" || die "无法安装新 app"
transaction launch
codesign --verify --deep --strict "$APP" || die "安装后签名无效"
if [ "$LAUNCH" = 1 ]; then
  launch_log="$(mktemp "${TMPDIR:-/tmp}/sugaragent-launch.XXXXXX")"
  log "· 启动并等待新实例就绪，日志：$launch_log"
  (cd /tmp && exec env -u ELECTRON_RUN_AS_NODE SUGARAGENT_UPGRADE_NONCE="$NONCE" "$APP/Contents/MacOS/SugarAgent") >"$launch_log" 2>&1 &
  launch_pid=$!
  deadline=$((SECONDS + 190))
  until desktop_ready "$launch_pid" 2>>"$launch_log"; do
    kill -0 "$launch_pid" 2>/dev/null || die "新实例启动失败，日志：$launch_log"
    [ "$SECONDS" -lt "$deadline" ] || die "新实例未就绪，日志：$launch_log"
    sleep 1
  done
fi
codesign --verify --deep --strict "$APP" || die "就绪后签名无效"
transaction commit || die "无法完成提交"
COMMITTED=1
log "· 安装完成：$APP"
version="$(plutil -extract CFBundleShortVersionString raw -o - "$APP/Contents/Info.plist" 2>/dev/null)" && log "· 版本：$version"
if [ -n "$BACKUP" ]; then
  log "备份留在：${BACKUP}（保留用于回滚）"
fi
