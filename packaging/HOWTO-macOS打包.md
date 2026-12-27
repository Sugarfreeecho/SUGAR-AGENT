# macOS 安装包构建说明（SugarAgent 桌面版）

> 结论先说：**macOS 的 `.dmg` 只能在 Mac 上构建。** Windows 上 electron-builder 会在
> `packager.js` 直接抛 `Build for macOS is supported only on macOS`，而且 `.dmg` 依赖
> macOS 专属的 `hdiutil`、签名依赖 `codesign`。本仓库已经把 macOS 打包链补齐，
> 在 Mac 上一条命令即可出包。

## 1. 构建机要求

| 项目 | 要求 |
|---|---|
| 系统 | macOS 12+（Apple Silicon 出 arm64；Intel 出 x64） |
| 工具链 | `xcode-select --install`（提供 `codesign` / `hdiutil` / `ditto` / `tar`） |
| Node.js | ≥ 20（构建外壳用；安装包运行时不依赖它） |
| Python | 由 `uv` 自动准备 3.10（独立构建，可整体搬移） |
| 网络 | 首次需要 npm、PyPI、nodejs.org、Electron 下载 |

```bash
xcode-select --install
node -v                       # 需 >= 20
brew install uv               # 或：curl -LsSf https://astral.sh/uv/install.sh | sh
```

## 2. 一次准备

```bash
cd /path/to/SUGAR-AGENT/packaging
npm install                   # electron 44.5.1 + electron-builder 26.15.3
```

> 国内网络可加镜像：
> `ELECTRON_MIRROR=https://npmmirror.com/mirrors/electron/ npm install`
> `export SUGARAGENT_PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple`

## 3. 出包

```bash
npm run dist:mac                    # 当前架构（Apple Silicon 即 arm64）
npm run dist:mac -- --arch x64      # Intel 版
npm run dist:mac -- --arch both     # 两种架构各一份
```

内部流程（`scripts/build-mac.mjs`）：

1. `uv python install 3.10` → 复制 python-build-standalone 到载荷 `python/`
2. 用载荷解释器 `pip install --target ... -r requirements.desktop.txt`（darwin wheel）
3. 拷贝 `app/`、白名单技能、分级插件；下载锁定版 Node 24.15.0（darwin，SHA-256 校验）
4. 安装浏览器生产依赖、构建扩展，并跑一次 `BrowserEngine` 自检
5. `electron-builder --mac --dir` 只出 `SugarAgent.app`
6. `codesign --force --deep --sign -` 做 ad-hoc 签名（**Apple Silicon 必需**）
7. `hdiutil` 生成 `.dmg`，`ditto` 生成 `.zip`

产物（`packaging/build/dist-mac/`）：

```text
SugarAgent-1.5.6-arm64.dmg
SugarAgent-1.5.6-arm64.zip
```

常用变体：

```bash
node scripts/build-mac.mjs --skip-payload     # 只重打包（不重装 Python 依赖）
node scripts/prepare-payload-macos.mjs --arch arm64          # 只准备载荷
node scripts/prepare-payload-macos.mjs --skip-deps           # 只刷新 app/插件/技能
node scripts/prepare-payload-macos.mjs --python "$(uv python find 3.10)"
```

## 4. 安装与首次打开

1. 双击 dmg，把 `SugarAgent` 拖进「应用程序」。
2. 首次启动会被 Gatekeeper 拦一次（包未公证）：**右键 → 打开 → 打开**；
   或执行：

```bash
xattr -dr com.apple.quarantine /Applications/SugarAgent.app
```

3. 若提示“已损坏”，先确认签名：

```bash
codesign -dv --verbose=4 /Applications/SugarAgent.app   # 应看到 Signature=adhoc
```

### 覆盖升级（保留用户数据 / 插件 / 自装 Python 包）

dmg 是整包拖拽替换，不执行安装脚本；覆盖升级请用 zip 包 + 仓库里的升级脚本：

```bash
bash packaging/scripts/upgrade-mac.sh /path/to/SugarAgent-1.5.9-arm64.zip
bash packaging/scripts/upgrade-mac.sh /path/to/SugarAgent-1.5.9-arm64.zip --no-launch
```

脚本先在应用同级的临时目录解压，检查桌面入口、内置 Python、Node、运行时清单和签名。校验通过后，
脚本按可执行文件路径停止目标实例。若仍有进程占用应用，升级会中止。

用户数据先备份到 `~/Library/Application Support/SugarAgent-upgrade-backup/<时间戳>.<随机后缀>/`，
再回填到临时目录中的新应用。备份可能包含密钥，请妥善保管。

- `app/.env` 保留原文件权限。`.config`（含 `.config/python-site`）、`workspace`、`.sugaragent` 完整回填。
- `plugins` 保留新包自带的插件，补回旧版独有的第三方插件。
- `python/lib/python*/site-packages` 只补新包缺少的顶层路径和用户包元数据。
  同名发行包以新版为准，不回填旧版本遗留的模块。同名目录内部不合并，使用共享命名空间（如 `google.*`）
  的用户包可能需要重新安装。新版本整体移除的官方包会作为旧包独有的包保留。

回填完成才替换应用。默认启动新版本，按 `desktop-status.json` 记录的进程和实际端口检查服务就绪状态。
替换或启动失败时脚本会尝试恢复旧版。若无法安全回滚，脚本保留临时目录并打印路径。
`--no-launch` 跳过启动和就绪检查，适合只安装不运行的场景。

支持 `--app PATH` / `--backup-root DIR`（或 `SUGARAGENT_APP_PATH` / `SUGARAGENT_UPGRADE_BACKUP_ROOT`）
覆盖默认路径，便于测试或多实例使用。请将备份目录设在应用包外。

## 5. 数据位置

| 内容 | 路径 |
|---|---|
| 桌面壳状态与日志 | `~/Library/Application Support/SugarAgent/`（`logs/desktop.log`、`backend-*.log`） |
| 工作区 | `<App>/Contents/Resources/runtime/workspace`（不可写时回退到 `~/Library/Application Support/SugarAgent/workspace`） |
| 模型/插件配置 | `<App>/Contents/Resources/runtime/.config` |
| 环境变量配置 | `<App>/Contents/Resources/runtime/app/.env` |
| 内置运行时 | `<App>/Contents/Resources/runtime/{python,node,app,plugins}` |

内置后端仍监听 `127.0.0.1:8192`，被占用时顺延到 8199。

## 6. 签名与公证（对外分发，可选）

```bash
export SUGARAGENT_MAC_IDENTITY="Developer ID Application: Your Name (TEAMID)"
npm run dist:mac
xcrun notarytool submit build/dist-mac/SugarAgent-1.5.6-arm64.dmg \
  --apple-id "you@example.com" --team-id TEAMID --password "app-specific-password" --wait
xcrun stapler staple build/dist-mac/SugarAgent-1.5.6-arm64.dmg
```

注意：`electron-builder.config.cjs` 里 `mac.hardenedRuntime` 目前是 `false`（`identity: null`
时 electron-builder 会完全跳过签名，所以由 `build-mac.mjs` 补 ad-hoc）。要公证需打开
`hardenedRuntime: true` 并补充 entitlements（麦克风、JIT 等），再重跑。

## 7. 与 Windows 版的差异

| 主题 | macOS 版现状 |
|---|---|
| Python 基座 | `python/bin/python3`（python-build-standalone 3.10，由 uv 提供） |
| 内置 Node | `node/node`（24.15.0 darwin arm64/x64，SHA-256 固定） |
| 托盘 | `trayTemplate.png` 单色模板图，系统自动适配深浅色 |
| 应用菜单 | 保留 appMenu / editMenu / windowMenu（否则 Cmd+C/V/Q 失效） |
| 后台日志 | 用「控制台」App 打开当前日志（无 PowerShell 彩色查看器） |
| 启动器 | 无 `SugarAgent.exe` 那套原生启动反馈，直接由 Electron 启动 |
| 体积优化 | 未做飞书 SDK / PPT 图标归档，载荷比 Windows 略大 |
| 常驻 | 关闭窗口＝隐藏到菜单栏；退出 Electron 即结束内置后端 |
| 签名后校验 | 应用会把工作区写到 `.app` 内 `runtime/workspace`，首次运行后 `codesign --verify` 会报 sealed resource 变化，属既有设计，不影响启动 |
| 命令行启动 | 如果 shell 里带 `ELECTRON_RUN_AS_NODE=1`，直接执行 `.app/Contents/MacOS/SugarAgent` 会以纯 Node 模式闪退；用 `env -u ELECTRON_RUN_AS_NODE …` 或从 Finder 启动 |

## 8. 故障排查

| 现象 | 处理 |
|---|---|
| `未找到可打包的 Python 3.10–3.12` | `brew install uv && uv python install 3.10` |
| 提示解释器来自 Homebrew、拒绝打包 | 正常：框架构建不能搬进 `.app`，改用 uv 的解释器 |
| `目标架构 x64 需要 x86_64 的 Python` | Apple Silicon 上 `arch -x86_64 uv python install 3.10`，或换 Intel Mac |
| Electron 下载慢/失败 | `export ELECTRON_MIRROR=https://npmmirror.com/mirrors/electron/` 后重跑 `npm install` |
| 浏览器组件自检失败 | 删 `build/browser-cache` 重试；确认 `npm ci` 可执行 |
| dmg 里 app 打不开 | `codesign --verify --deep --strict <app>`；必要时重新 `codesign --force --deep --sign - <app>` |
| 页面空白/后端没起来 | 看 `~/Library/Application Support/SugarAgent/logs/backend-*.log` |
| `unzip` 报 write error / 中文名乱码 | macOS 自带 `unzip` 不支持非 ASCII 名，改用 `ditto -x -k <zip> <dir>` |
| 写 `invalid destination for symbolic link in bundle` | 载荷里混入了指向构建机的绝对符号链接；检查 `prepare-payload-macos.mjs` 的 `relativizeSymlinks` 是否生效（应为 0 个绝对链接） |

## 10. 已修的 macOS 构建坑（2026-12-05 真机验证）

1. `beforePack` 原先把 Windows 载荷断言（`assertRuntimeArchives` / `assertBrowserBundle`，写死 `node/node.exe`）也用在 macOS 上 → 改为仅非 darwin 执行。
2. uv 的 Python 是「真实目录 + 版本短名符号链接」两层，`sys.base_prefix` 可能指向链接 → 复制前统一 `fs.realpathSync`。
3. `fs.cpSync` 会把相对符号链接解析成构建机绝对路径 → 复制后用 `relativizeSymlinks()` 改回相对链接。
4. npm 在 macOS 生成的 `node_modules/.bin` 是符号链接，发布清单拒绝符号链接 → 安装后删除 `.bin`（运行时只用 `node` 直接跑 `server.mjs`/`engine.mjs`）。

## 9. 相关文件

- `electron-builder.config.cjs`：`mac` 段（icon、category、`dir` 目标、Info.plist 权限文案）
- `scripts/prepare-payload-macos.mjs`：macOS 载荷（Python/Node/浏览器组件）
- `scripts/build-mac.mjs`：一键出包（签名 + dmg/zip）
- `scripts/upgrade-mac.sh`：覆盖升级（备份/回填用户数据、第三方插件与 site-packages 用户包）
- `scripts/make-mac-kit.mjs`：把 Mac 构建所需的全部文件打成一个迁移 zip（`npm run kit:mac`）
- `scripts/make-icons.py`：同时产出 `app.icns`、`trayTemplate*.png`
- `browser-runtime-darwin.lock.json`：macOS 内置 Node 的固定版本与 SHA-256（与 Windows 的 `browser-runtime.lock.json` 分开，避免改变后者参与的载荷摘要）
- `electron/main.js`：`PYTHON_EXE`、`TRAY_ICON`、日志查看器、应用菜单的平台分支
