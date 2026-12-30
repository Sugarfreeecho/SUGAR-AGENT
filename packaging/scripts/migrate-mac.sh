#!/usr/bin/env bash
# Standalone one-time data import. Does not install, replace, start or stop SugarAgent.
set -euo pipefail
umask 077
APP="${SUGARAGENT_APP_PATH:-/Applications/SugarAgent.app}"
BACKUP_ROOT="${SUGARAGENT_UPGRADE_BACKUP_ROOT:-$HOME/Library/Application Support/SugarAgent-upgrade-backup}"
ACTION=migrate
FULL_COPY=0
ZIP=""
STAGING=""
die() { printf '%s\n' "$*" >&2; exit 1; }
cleanup() {
  if [ -n "$STAGING" ] && [ -d "$STAGING" ]; then
    # Only the unpacked, pristine release lives here. No user content.
    chmod -RP u+w "$STAGING" 2>/dev/null || true
    rm -rf "$STAGING"
  fi
}
trap cleanup EXIT
while [ $# -gt 0 ]; do
  case "$1" in
    --app) APP="${2:?缺少应用路径}"; shift ;;
    --backup-root) BACKUP_ROOT="${2:?缺少备份路径}"; shift ;;
    --full-copy) FULL_COPY=1 ;;
    --verify|--recover|--rollback)
      [ "$ACTION" = migrate ] || die "只能指定一个迁移动作"
      ACTION="${1#--}" ;;
    --help|-h)
      echo "用法: bash migrate-mac.sh <新版 ZIP> [--app 旧版路径] [--backup-root 备份目录] [--full-copy] [--verify|--recover|--rollback]"
      exit 0 ;;
    -*) die "未知参数 $1" ;;
    *) [ -z "$ZIP" ] || die "多余参数"; ZIP="$1" ;;
  esac
  shift
done
[ -f "$ZIP" ] && [ -d "$APP" ] && [ ! -L "$APP" ] || die "请提供新版 ZIP 和真实旧版 .app 路径"
APP="$(cd "$APP" && pwd -P)"
case "$APP" in *.app) ;; *) die "不是 macOS 应用目录" ;; esac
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


running="$(app_pids)" || die "无法确认旧版已停止"
[ -z "$running" ] || die "请先退出旧版及相关进程，再执行离线迁移"
STAGING="$(mktemp -d "${TMPDIR:-/tmp}/sugaragent-import.XXXXXXXX")"
ditto -x -k "$ZIP" "$STAGING"
CANDIDATE="$STAGING/SugarAgent.app"
RUNTIME="$CANDIDATE/Contents/Resources/runtime"
[ -d "$CANDIDATE" ] && [ ! -L "$CANDIDATE" ] || die "缺少 SugarAgent.app"
codesign --verify --deep --strict "$CANDIDATE" || die "新版程序签名无效"
for path in "$CANDIDATE/Contents" "$CANDIDATE/Contents/Resources" "$RUNTIME" "$RUNTIME/app" \
            "$RUNTIME/python" "$RUNTIME/python/bin" "$RUNTIME/app/mac_migrate.py" "$RUNTIME/app/mac_profile.py"; do
  [ -e "$path" ] && [ ! -L "$path" ] || die "缺少迁移组件或路径被重定向"
done
"$RUNTIME/python/bin/python3" -I -B "$RUNTIME/app/mac_migrate.py" "$ACTION" "$APP" "$BACKUP_ROOT" "$FULL_COPY"
codesign --verify --deep --strict "$CANDIDATE"
