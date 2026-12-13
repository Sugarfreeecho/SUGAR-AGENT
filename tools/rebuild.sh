#!/usr/bin/env bash
# SugarAgent macOS 一键重建（载荷 → dmg + zip），基于 2026-12-02 的构建环境。
# 用法：
#   bash rebuild.sh                  # arm64：重做载荷 + 打包
#   bash rebuild.sh --skip-payload   # 只重打包（跳过 Python/依赖，改了 electron/ 或图标时用）
#   bash rebuild.sh --arch x64       # Intel（需要先 arch -x86_64 uv python install 3.10）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# 仓库根即构建包；也兼容"工作区里放多个 kit 快照"的布局（取版本号最高的那个）
if [ -n "${SUGARAGENT_KIT:-}" ]; then
  KIT="$SUGARAGENT_KIT"
elif [ -f "$ROOT/packaging/package.json" ]; then
  KIT="$ROOT"
else
  KIT="$(ls -d "$ROOT"/SugarAgent-mac-build-kit-* 2>/dev/null | grep -v '\.zip' | sort -V | tail -1)"
fi
[ -d "$KIT/packaging" ] || { echo "找不到构建包目录（SUGARAGENT_KIT=$KIT）"; exit 1; }
echo "· 使用构建包：$(basename "$KIT")"
NODE_DIR="${SUGARAGENT_BUILD_NODE:-$HOME/.local/share/sugaragent-build/node-v24.15.0}"

[ -x "$NODE_DIR/bin/node" ] || { echo "缺少 Node 构建工具链：$NODE_DIR"; exit 1; }
command -v uv >/dev/null || [ -x "$HOME/.local/bin/uv" ] || { echo "缺少 uv：curl -LsSf https://astral.sh/uv/install.sh | sh"; exit 1; }

export PATH="$NODE_DIR/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export SUGARAGENT_PIP_INDEX="${SUGARAGENT_PIP_INDEX:-https://pypi.tuna.tsinghua.edu.cn/simple}"
export SUGARAGENT_SKIP_BROWSER_BUILD="${SUGARAGENT_SKIP_BROWSER_BUILD:-1}"
export ELECTRON_MIRROR="${ELECTRON_MIRROR:-https://npmmirror.com/mirrors/electron/}"
export ELECTRON_CACHE="${ELECTRON_CACHE:-$HOME/Library/Caches/electron}"

ARCH=arm64
SKIP_PAYLOAD=0
while [ $# -gt 0 ]; do
  case "$1" in
    --skip-payload) SKIP_PAYLOAD=1 ;;
    --arch) shift; ARCH="${1:?--arch 需要 arm64 或 x64}" ;;
    *) echo "未知参数：$1"; exit 1 ;;
  esac
  shift
done

cd "$KIT/packaging"
[ -d node_modules/electron-builder ] || npm install --no-audit --no-fund
# 全新 clone 时 npm 不会自动下载 Electron 发行版，这里补一下（走上面配的镜像与缓存）
if [ ! -f node_modules/electron/dist/version ]; then
  echo "· 补下 Electron 发行版"
  ( cd node_modules/electron && node install.js )
fi

if [ "$SKIP_PAYLOAD" = "0" ]; then
  node scripts/prepare-payload-macos.mjs --arch "$ARCH"
else
  [ -d build/payload ] || { echo "没有现成载荷，去掉 --skip-payload"; exit 1; }
fi

node scripts/build-mac.mjs --arch "$ARCH" --skip-payload

VERSION="$(node -p "require(process.argv[1] + '/package.json').version" "$KIT/packaging")"
echo
echo "产物（v${VERSION}）："
ls -lh "$KIT/packaging/build/dist-mac/SugarAgent-$VERSION-$ARCH.dmg" "$KIT/packaging/build/dist-mac/SugarAgent-$VERSION-$ARCH.zip"
