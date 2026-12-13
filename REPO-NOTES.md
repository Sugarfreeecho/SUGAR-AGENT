# 仓库说明

SugarAgent 1.5.8 的**源码快照仓库**（来自 `SugarAgent-mac-build-kit-1.5.8.zip`，迁移包本身不带 `.git`，所以这里没有上游提交历史，只有按版本切的快照）。

## 目录

| 路径 | 内容 |
|---|---|
| `app/` | Python 后端（FastAPI + agent 运行时）。`app/templates/dist/` 是已构建好的前端产物 |
| `frontend/` | 前端源码（Vite） |
| `browser-extension/` | 浏览器扩展源码 + 已构建的 `dist/` |
| `plugins/` | 12 个内置插件 |
| `packaging/` | Electron 外壳 + electron-builder 打包工程（**不含** `node_modules`、`build/`） |
| `workspace/skills/` | 6 个技能模板 |
| `outputs/` | 发布用的扩展分发包 |
| `build.sh` | 迁移包的原始构建入口（先 `npm install` 再 `npm run dist:mac`） |
| `tools/rebuild.sh` | 本机（macOS arm64）可用的重建脚本，见下 |
| `tools/upgrade.sh` | 升级 `/Applications/SugarAgent.app` 并保留用户态 |

## 版本与提交约定

- 一个大版本一个 tag：`v1.5.8` 就是本次导入
- 上游新迁移包到了之后：把新快照的源码覆盖进来，提交并打 tag，然后用 `git diff v1.5.8..v1.5.9` 追踪上游改了什么
- 自己打的补丁（例如 macOS 打包适配）单独提交，便于以后 rebase

```bash
# 导入下个版本
rsync -a --exclude node_modules --exclude packaging/build \
  "/path/to/SugarAgent-mac-build-kit-1.5.9/" ./
git add -A && git commit -m "chore: import SugarAgent 1.5.9 build kit"
git tag -a v1.5.9 -m "SugarAgent 1.5.9"
```

## 被排除的东西（`.gitignore`）

- `node_modules/`、`packaging/build/`、`__pycache__/`、`*.pyc`：全部可重建
- `dist/`：构建脚本产出的安装包副本
- `.env*`、`**/.config/`、`**/credentials.json`、`*.log`：**机密与用户数据**。
  注意运行中的安装体里 `runtime/.config` 有模型档案的明文 API key、`runtime/workspace/.config/plugins/*/data` 有飞书/QQ 的 cookies 与凭据，这些东西绝不能提交

## 构建（macOS arm64）

```bash
bash tools/rebuild.sh                 # 载荷 + dmg/zip
bash tools/rebuild.sh --skip-payload  # 只重打包
```

依赖（本机已就绪）：Node 24.15.0（`~/.local/share/sugaragent-build/node-v24.15.0`）、uv（`~/.local/bin/uv`）、Xcode CLT。
脚本会自动用清华 pip 镜像、npmmirror 的 Electron 镜像，并把产物放到 `packaging/build/dist-mac/`（已 gitignore）。

**已验证**：2026-12-13 在全新 clone 状态下跑通全流程——载荷 6798 文件 / 341.4 MB、`IMPORT_CLEAN`，
出包 dmg 304.7 MB + zip 233.6 MB，`hdiutil verify` 通过、`.app` ad-hoc 签名校验通过、版本 1.5.8。

## 升级已安装的应用

```bash
bash tools/upgrade.sh /path/to/SugarAgent-1.5.9-arm64.zip
```

会备份并回填 `runtime/{.config,workspace,plugins}`——第三方插件代码装在 app 包内的 `runtime/plugins` 下，直接覆盖安装会丢（1.5.8 升级时踩过这个坑）。

## 与上游 GitHub 仓库的关系

本仓库**不是**上游，是「1.5.8 迁移包」的源码快照。上游是公开仓库
[`Sugarfreeecho/SUGAR-AGENT`](https://github.com/Sugarfreeecho/SUGAR-AGENT)（默认分支 `master`）。

已配置为只读的对比基线：

```bash
git remote -v          # origin → https://github.com/Sugarfreeecho/SUGAR-AGENT.git
git fetch origin       # 当前是 --depth=1 浅克隆，只看最新提交
git updiff --stat      # 忽略行尾/空白的差异统计（alias 已配）
git updown -- app/     # 后者不存在，别用；用 git diff -w origin/master -- app/
git uplog              # 上游最近 5 条提交
```

**不要往上游推送**：两边没有共同祖先，`git push origin main:master` 会被拒；
强推会覆盖上游历史，而内容其实是重复的——2026-12-13 对比 `origin/master`（`2f2bf2d chore(release): bump desktop version 1.5.7 -> 1.5.8`）：

- `app/**.py` 源码**内容一致**，差异全部来自行尾：迁移包里的文件是 CRLF，上游是 LF
  （`git diff -w --ignore-blank-lines HEAD origin/master -- app/` 为空）
- 上游比快照多 1289 个文件：`tests/`、`docs/`、`examples/`、`scripts/`、`patches/`、`SPEC.md`、`RUN.sh` 等，迁移包不收录
- 快照比上游多 426 个：已构建产物（`app/templates/dist`、`browser-extension/dist` 的哈希文件名）、
  `workspace/skills` 技能模板 286 个、`app/.requirements.installed`、`README-FIRST.md`

所以这个仓库的定位是：**在这台机器上可复现地构建 macOS 安装包**；要开发/提 PR 请用上游仓库。
