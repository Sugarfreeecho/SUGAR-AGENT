#!/usr/bin/env bash
# SugarAgent macOS 一键构建（由迁移包提供）
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd)"

# 包内已带构建好的浏览器扩展；需要改扩展源码时用 SUGARAGENT_SKIP_BROWSER_BUILD=0
export SUGARAGENT_SKIP_BROWSER_BUILD="${SUGARAGENT_SKIP_BROWSER_BUILD:-1}"

# zip 不保留可执行位时补一下（egress helper 的 shell 启动器）
chmod +x "$ROOT/app/native/sugaragent-egress-helper" 2>/dev/null || true

cd "$ROOT/packaging"
if [ ! -d node_modules ]; then
  echo "· 安装构建依赖（首次会下载 Electron darwin）…"
  npm install
fi
exec npm run dist:mac -- "$@"
