# SugarAgent macOS 构建包（v1.5.8）

这是一个「在 Mac 上打出 SugarAgent 桌面版 dmg」的完整迁移包：解压后按下面三步执行即可。
包内范围与 Windows 安装包一致（app 源码 + 已构建前端 + 白名单技能 + 分级插件 + 浏览器组件 + 打包工程）。

## 0. 前置（只需一次）

- macOS 12 及以上（Apple Silicon 出 arm64，Intel 出 x64）
- Xcode 命令行工具：`xcode-select --install`
- Node.js ≥ 20：`node -v` 确认
- uv（用来准备可搬移的 Python 3.10）：`brew install uv`
- 网络：首次 `npm install` 要下载 Electron darwin（约 100MB），pip 要装 darwin wheel

## 1. 构建

```bash
bash build.sh                 # 当前架构
bash build.sh --arch x64      # Intel
bash build.sh --arch both     # 两种架构各一份
```

等价的手动步骤：

```bash
cd packaging
npm install
export SUGARAGENT_SKIP_BROWSER_BUILD=1   # 复用包内已构建的扩展；想重建就设 0
npm run dist:mac
```

## 2. 产物

`packaging/build/dist-mac/` 下：

- `SugarAgent-1.5.8-arm64.dmg` / `.zip`
- 若打 x64：`SugarAgent-1.5.8-x64.dmg`

## 3. 安装与首次打开

把 `SugarAgent.app` 拖进「应用程序」，首次启动右键 →「打开」（未公证的包会被 Gatekeeper 拦一次），
或执行 `xattr -dr com.apple.quarantine /Applications/SugarAgent.app`。

## 包内有什么 / 没有什么

| 收录 | 不收录（会在 Mac 上生成或不需要） |
|---|---|
| `app/`（含 `app/templates/dist` 已构建前端） | `node_modules`（Mac 上 `npm install`） |
| `workspace/skills/`（白名单技能） | 仓库根的 `python/`（Windows 嵌入式解释器，约 100MB） |
| `plugins/`（system / system-external / extension 分级） | `packaging/build/` 中间产物 |
| `browser-extension/`（源码 + 已构建 dist） | 用户配置、workspace 会话、日志 |
| `outputs/browser-extension/`（当前版本 zip） | `.git`、缓存目录 |
| `python/` 由 uv 安装，Node 由官方包下载 |  |

包内 Python 依赖不预装：`scripts/prepare-payload-macos.mjs` 会用 uv 的 3.10 解释器
`pip install --target` 安装 `requirements.desktop.txt`（需联网）。

## 出问题看哪里

- 详细步骤与排错：`packaging/HOWTO-macOS-build.md`
- 构建脚本：`packaging/scripts/build-mac.mjs`、`prepare-payload-macos.mjs`
- 后端日志：`~/Library/Application Support/SugarAgent/logs/`

> 解压提示：macOS 自带 `unzip` 对非 ASCII 文件名不友好（会报 “write error”）。
> 本包内文件名已全部改为 ASCII；若仍异常，用 `ditto -x -k <zip> <目标目录>` 解压。
