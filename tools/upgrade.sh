#!/usr/bin/env bash
# SugarAgent macOS 升级脚本：换 .app 的同时保住用户态。
#
# 为什么需要它：桌面版把用户数据放在 app 包内部
#   Contents/Resources/runtime/{.config,workspace,plugins}
# 直接替换 /Applications/SugarAgent.app 会把会话、模型档案、以及**装在插件目录里的
# 第三方插件代码**一起删掉（2026-12-12 升级 1.5.8 时就是这么丢掉 sugar-assistant 的）。
#
# 用法：
#   bash upgrade.sh /path/to/SugarAgent-1.5.9-arm64.zip
#   bash upgrade.sh /path/to/xxx.zip --no-launch
set -euo pipefail

APP="/Applications/SugarAgent.app"
ZIP="${1:?用法: bash upgrade.sh <SugarAgent-x.y.z-arm64.zip> [--no-launch]}"
LAUNCH=1
[ "${2:-}" = "--no-launch" ] && LAUNCH=0

[ -f "$ZIP" ] || { echo "找不到安装包：$ZIP"; exit 1; }
STAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP="$HOME/Library/Application Support/SugarAgent-upgrade-backup/$STAMP"
mkdir -p "$BACKUP"

echo "· 停止正在运行的 SugarAgent"
pkill -TERM -f "$APP/Contents/MacOS/SugarAgent" 2>/dev/null || true
sleep 4
pkill -f "$APP" 2>/dev/null || true
sleep 2

if [ -d "$APP" ]; then
  R="$APP/Contents/Resources/runtime"
  echo "· 备份用户态 → $BACKUP"
  for part in .config workspace plugins; do
    [ -d "$R/$part" ] && cp -R "$R/$part" "$BACKUP/$part"
  done
  du -sh "$BACKUP"/* 2>/dev/null || true
else
  echo "· 没有已安装的 app，按全新安装处理"
fi

echo "· 解包 $(basename "$ZIP") → /Applications"
rm -rf "$APP"
ditto -x -k "$ZIP" /Applications/
codesign --verify --deep --strict "$APP" >/dev/null 2>&1 && echo "  · 签名校验通过" || echo "  ! 签名校验未通过（未公证属正常，仍可运行）"

R="$APP/Contents/Resources/runtime"
if [ -d "$BACKUP/.config" ]; then
  echo "· 还原 .config / workspace"
  mkdir -p "$R/.config"
  cp -R "$BACKUP/.config/." "$R/.config/"
  [ -d "$BACKUP/workspace" ] && cp -R "$BACKUP/workspace" "$R/workspace" 2>/dev/null || true
fi

# 只回填「新包里不存在」的插件目录，避免覆盖新版本自带的插件
if [ -d "$BACKUP/plugins" ]; then
  echo "· 回填第三方插件"
  for d in "$BACKUP/plugins"/*/; do
    name="$(basename "$d")"
    case "$name" in __pycache__) continue ;; esac
    if [ -e "$R/plugins/$name" ]; then
      echo "  = $name（新包已自带，跳过）"
    else
      cp -R "$d" "$R/plugins/$name"
      echo "  + $name"
    fi
  done
fi

echo "· 版本：$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP/Contents/Info.plist")"

if [ "$LAUNCH" = "1" ]; then
  echo "· 启动（清掉 ELECTRON_RUN_AS_NODE，避免退化成纯 Node 模式）"
  ( cd /tmp && env -u ELECTRON_RUN_AS_NODE "$APP/Contents/MacOS/SugarAgent" >/tmp/sugaragent-launch.log 2>&1 & )
  sleep 25
  curl -sS -m 8 -o /dev/null -w "  · 后端 /api/ready → %{http_code}\n" http://127.0.0.1:8192/api/ready || echo "  ! 后端未就绪，看 /tmp/sugaragent-launch.log"
fi

echo
echo "备份留在：$BACKUP（确认无误后可删）"
