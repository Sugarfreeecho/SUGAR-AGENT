# SugarAgent 1.5.6 macOS 构建记录

构建时间：2026-12-02 21:04–22:05（Asia/Shanghai）
主机：Mac mini（arm64，macOS 27.2.1 build 26B131）

## 1. 输入包校验

| 文件 | 结果 |
|---|---|
| `SugarAgent-mac-build-kit-1.5.6.zip` | 15,330,359 字节 |
| 期望 SHA-256 | `ab41b6286d5a92d20313841005b98d9b4cd8eb028265a74aadaa7bbddd7c704f` |
| 实际 SHA-256 | `ab41b6286d5a92d20313841005b98d9b4cd8eb028265a74aadaa7bbddd7c704f` ✅ 一致 |
| 解压结果 | 1219 个条目（1072 文件 + 147 目录），已解压到 `SugarAgent-mac-build-kit-1.5.6/` |

解压注意：`unzip` 处理包内中文文件名（`packaging/HOWTO-macOS打包.md`）会报 “write error (disk full?)” 并中断（其实是错误编码导致的 open 失败，与磁盘无关）。用 `ditto -x -k` 或 `bsdtar` 可正常解压。

## 2. 构建环境补齐

主机原本没有 Homebrew / Node / npm / uv（只有 CLT Python 3.9.6），补了这些：

| 工具 | 版本 | 位置 |
|---|---|---|
| Node + npm | 24.15.0 / 11.12.1 | `~/.local/share/sugaragent-build/node-v24.15.0`（与载荷锁定的 Node 同版本） |
| uv | 0.13.12 | `~/.local/bin/uv`（`curl -LsSf https://astral.sh/uv/install.sh | sh`） |
| Python（可搬移） | 3.10.22（python-build-standalone） | `uv python install 3.10` |

`packaging/node_modules` 用 `npm install` 装好（284 包），Electron 44.5.1 darwin-arm64 发行版（`node_modules/electron/dist`，307MB）经 npmmirror 镜像补齐（默认的 `npm install` 没有触发 electron 的下载脚本）。

## 3. 实际执行的命令

```bash
export PATH="$HOME/.local/share/sugaragent-build/node-v24.15.0/bin:$HOME/.local/bin:$PATH"

# 载荷（Python 3.10 + 依赖 + 技能 + 插件 + 内置 Node + 浏览器组件）
export SUGARAGENT_PIP_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple   # PyPI 直连只有 ~25KB/s
export SUGARAGENT_SKIP_BROWSER_BUILD=1                                # 复用包内已构建的扩展
cd packaging
node scripts/prepare-payload-macos.mjs --arch arm64

# 打包 + ad-hoc 签名 + dmg/zip
export ELECTRON_MIRROR=https://npmmirror.com/mirrors/electron/
export ELECTRON_CACHE="$HOME/Library/Caches/electron"
node scripts/build-mac.mjs --arch arm64 --skip-payload
```

载荷结果：6796 文件 / 340.9MB / Python 3.10.22 / Node 24.15.0 / 12 个插件 / 6 个技能，`IMPORT_CLEAN`。

## 4. 迁移包在 macOS 上的 4 个 bug（已就地修复）

迁移包的 macOS 链路没在这台机器/新版 macOS 上跑通过，以下 3 处必须修，否则出不了 dmg。

### 4.1 `packaging/electron-builder.config.cjs` — beforePack 套用了 Windows 断言

`beforePack` 无条件调用 `assertRuntimeArchives()` 和 `assertBrowserBundle()`，两者都是 Windows 载荷布局的检查：
`runtime-archives.json`（飞书 SDK / PPT 图标归档）只由 Windows 的 `prepare-payload.mjs` 生成，
`assertBrowserBundle` 里写死了 `node/node.exe`。macOS 载荷必然被拒。

```js
beforePack: async () => {
  // assertRuntimeArchives / assertBrowserBundle 都以 Windows 载荷布局为准
  // （runtime-archives.json、node/node.exe）；macOS 载荷由
  // prepare-payload-macos.mjs 生成并在 afterPack 的 isMac 分支里校验。
  if (process.platform !== 'darwin') {
    assertRuntimeArchives(path.join(__dirname, 'build', 'payload'))
    assertBrowserBundle(path.join(__dirname, 'build', 'payload'), { repo: path.resolve(__dirname, '..') })
  }
},
```

### 4.2 `packaging/scripts/prepare-payload-macos.mjs` — Python 基座被复制成指向构建机的符号链接

uv 用的是「`cpython-3.10.22-...` 真实目录 + `cpython-3.10-...` 符号链接」两层布局，`uv python find`
返回短名那一层，于是 `info.base_prefix` 是符号链接；`fs.cpSync(..., {dereference:false})`
把这个链接原样搬进载荷 → `.app` 里的 `runtime/python` 指向构建机绝对路径，
`codesign` 报 `invalid destination for symbolic link in bundle`，装到别的机器也会断。

```js
const basePrefix = fs.realpathSync(info.base_prefix)   // 始终按真实目录复制
fs.cpSync(basePrefix, destination, { ... })
```

### 4.3 `packaging/scripts/prepare-payload-macos.mjs` — cpSync 把相对符号链接改成了绝对链接

Node 的 `fs.cpSync` 会把 `bin/python3 -> python3.10` 这类相对链接解析成
`/Users/.../build/python-base/.../bin/python3.10` 绝对链接（已单独验证是 cpSync 的行为）。
载荷里 30+ 个链接全部指向构建机，`.app` 搬到别处就断，且会触发 codesign 报错。

修复：在 `copyPythonBase` 里新增 `relativizeSymlinks(root, origin)`，复制后把落在 origin 内的
绝对链接改写回相对链接，并打印修正数量。修复后 `build/payload/python` 内绝对符号链接 = 0。

### 4.4 `packaging/scripts/prepare-payload-macos.mjs` — npm 生成的 `.bin` 符号链接被发布清单拒绝

npm 在 macOS 上会给 `node_modules/.bin` 建符号链接，而 `assertBrowserBundle` 走
`filesUnder()` 时遇到任何符号链接都直接抛 `浏览器发布资源不允许符号链接`。
Windows 上 npm 生成的是 `.cmd` 垫片，没有这个问题，所以迁移包没暴露。

修复：`productionDependencies()` 里 `npm ci` 之后删掉 `node_modules/.bin`
（运行时是 `node` 直接执行 `server.mjs` / `engine.mjs`，不依赖 `.bin`）：

```js
fs.rmSync(path.join(cache, 'node_modules', '.bin'), { recursive: true, force: true })
```

> 这四处只改了 `packaging/` 下的配置与脚本，没有动 `app/`（应用本体）和 `frontend/`。
> 全部改动见 [macos-packaging-fixes.patch](macos-packaging-fixes.patch)（2 个文件、4 处 hunk，`git apply` / `patch -p1` 均可）。

## 5. 产物

| 文件 | 大小 | SHA-256 |
|---|---|---|
| `dist/SugarAgent-1.5.6-arm64.dmg` | 301.5 MB | `a9edca95f92783c247281747754de981398266488bb2d7aab4f44af56fe343d4` |
| `dist/SugarAgent-1.5.6-arm64.zip` | 233.5 MB | `2446922a63143bde7f9b89a17a8e5330ec9067e8d00217ddd128b84ca9a76419` |

原始产物在 `SugarAgent-mac-build-kit-1.5.6/packaging/build/dist-mac/`，`dist/` 下是同内容的副本，
`SHA256SUMS.txt` 可直接 `shasum -a 256 -c` 校验。体积里 Python 运行时 190MB、内置 Node 128MB。

## 6. 验证记录

- `shasum -a 256` 校验输入包与产物：全部一致
- `hdiutil verify`：dmg 校验通过（CRC32 VALID）
- `codesign --verify --deep --strict`：zip 解出的 `.app` 签名有效（ad-hoc）
- 安装到 `/Applications/SugarAgent.app`（`ditto -x -k` 解 zip），签名校验通过，`CFBundleShortVersionString=1.5.6`
- 启动测试：Electron 主进程 + 4 个 Helper + `lifecycle_supervisor.py` + `app/main.py` 正常起来，
  后端监听 `127.0.0.1:8192`，`GET /setup` 返回 200，`desktop-status.json` 记录 `backendState=ready`、`configured=false`
- 首次运行写入 `runtime/workspace/skills` 后再启动一次，仍然 200（二次启动正常）
- 测试产生的 `~/Library/Application Support/SugarAgent` 已删除，用户首次打开是干净的首启流程

## 7. 使用与注意事项

- **首次打开**：未公证。Finder 里右键 →「打开」，或 `xattr -dr com.apple.quarantine /Applications/SugarAgent.app`
- **从命令行启动时**：本环境的 shell 里带着 `ELECTRON_RUN_AS_NODE=1`，直接执行
  `SugarAgent.app/Contents/MacOS/SugarAgent` 会以纯 Node 模式跑然后闪退
  （日志里是 `codesign_util.cc:79 task_name_for_pid`）。命令行启动请用
  `env -u ELECTRON_RUN_AS_NODE ...`；从 Finder/Launchpad 双击不受影响。
- **签名**：ad-hoc（`codesign -s -`）。每次首次运行应用会往 `.app` 内写 `runtime/workspace`，
  之后 `codesign --verify` 会报 sealed resource 变化，这是该应用的既有设计（工作目录在包内），
  不影响启动；要上架/分发需要 Developer ID + 公证。
- **升级**：dmg 直接覆盖安装即可，用户数据在 `~/Library/Application Support/SugarAgent`。
- 打 Intel 版：`arch -x86_64 uv python install 3.10` 后 `node scripts/build-mac.mjs --arch x64`。

## 8. 重新构建

工作区根目录的 [rebuild.sh](rebuild.sh) 一键复现（载荷 + dmg/zip）：

```bash
bash rebuild.sh              # arm64
bash rebuild.sh --skip-payload   # 只重打包（改了 electron/ 或图标时）
```

修完 4 处 bug 后已用 `rebuild.sh` 从空载荷 + 空浏览器依赖缓存完整重建过一次（不再需要任何手工步骤）：
日志里出现 `· 修正符号链接为相对路径 8 个`、载荷 `6796 文件 / 340.9 MB`、`IMPORT_CLEAN`，
`build/payload/python` 内绝对符号链接 0 个，`plugins/browser-use/node/node_modules/.bin` 已自动删除。

## 9. 把改动带回项目

```bash
cd <你的 SugarAgent 仓库>
git apply --check /path/to/macos-packaging-fixes.patch   # 先 dry-run
git apply /path/to/macos-packaging-fixes.patch
# 或者：patch -p1 < /path/to/macos-packaging-fixes.patch
```

涉及文件只有 `packaging/electron-builder.config.cjs` 和 `packaging/scripts/prepare-payload-macos.mjs`，
基线是迁移包里的 1.5.6 版本（`build-mac.mjs`、`afterPack` 等未改动）。行号是补丁基线的行号，
若上游这两个文件已经改过，`git apply` 会报冲突，按 4.1–4.4 的文字描述手工合入即可。
