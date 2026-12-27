# patches 目录索引（补丁归档）

本目录汇总对外交付及跨机移植所需的补丁包（通常包含 `full` / `source` 补丁、`numstat`、`SHA256SUMS.txt` 及各自说明文档）。

## 通用应用方式

在目标仓库目录内执行（非 git 仓库目录下 `git apply` 会静默跳过，需先执行一次 `git init`）：

```bash
git init -q && git add -A && git -c user.email=a@b -c user.name=t commit -qm base
git apply --check <patch 文件>
git apply         <patch 文件>
```

> 提示：
> - 若遇到 CRLF/LF 行尾差异，可追加 `--ignore-whitespace`。
> - 每个补丁目录内的 `BUILD-NOTES.md`、`README.md` 或 `应用说明.md` 记录了各自的基线提交、适用范围、叠加顺序与重放核验记录，应用前请以目录内说明为准。

## 当前保留补丁清单（2026-12）

| 目录 | 用途与说明 | 文件清单 |
|---|---|---|
| `patch_for_mac_20261205/` | SugarAgent 1.5.6 macOS（arm64）打包与载荷可移植性修复补丁及构建验证记录（修复 `packaging/electron-builder.config.cjs` 与 `packaging/scripts/prepare-payload-macos.mjs` 4 处 macOS 打包缺陷，不改动 `app/` 与 `frontend/`） | `macos-packaging-fixes.patch`、`BUILD-NOTES.md`（共 2 个文件） |
| `patch_20261226_im_task_delegation_kit/` | IM 助手插件「任务委派与子代理调度」改造学习包与双端补丁（宿主执行层写拦截/按身份 actor 隔离/后台完成分批唤醒 + `sugar-assistant` 提示词与 Skill 模板；与 `patch_20261226_subagent_approval_forwarding/` 双向正交无冲突可叠加） | `README.md`、`numstat.txt`、`SHA256SUMS.txt`、`patches/host_im_task_delegation_full.patch`、`patches/host_im_task_delegation_source.patch`、`patches/plugin_sugar_assistant_delegation_full.patch`、`patches/plugin_sugar_assistant_delegation_source.patch`、`templates/system_prompt_delegation_snippet.md`、`templates/skill_delegation_section.md`、`templates/interception_guidance_template.md`（共 10 个文件） |
| `patch_20261226_subagent_approval_forwarding/` | IM 后台子代理工具审批透传修复补丁（宿主事件总线补齐 `tool_approval_required` 祖先转发与 `source` 来源标注 + 插件后台监听放行及按 `host_session_id` 关闭待答卡片） | `应用说明.md`、`numstat_host.txt`、`numstat_plugin.txt`、`SHA256SUMS.txt`、`host_subagent_approval_forwarding_full.patch`、`host_subagent_approval_forwarding_source.patch`、`plugin_sugar_assistant_subagent_approval_full.patch`、`plugin_sugar_assistant_subagent_approval_source.patch`（共 8 个文件） |

## 当前补丁 SHA-256

| 文件 | 字节 | sha256 |
|---|---:|---|
| `patch_for_mac_20261205/macos-packaging-fixes.patch` | 4796 | `10906bbdeb44ad35adc82cd748228867704c028a7f99b3756ff2047189837d6a` |
| `patch_20261226_im_task_delegation_kit/patches/host_im_task_delegation_full.patch` | 93295 | `48d23d90501d714a072e407e2450e04db0184c7123fcb9db0e3f8a62f3a921fb` |
| `patch_20261226_im_task_delegation_kit/patches/host_im_task_delegation_source.patch` | 65064 | `af5c61c7beb1bb9cfaebe3fd9cc3f9f10ee81b53728d064283544acf5c55cc70` |
| `patch_20261226_im_task_delegation_kit/patches/plugin_sugar_assistant_delegation_full.patch` | 10695 | `b8abcb120e9fb245d1e0c539d326efa91b10b81bfa304bf009a8ef543422b3ab` |
| `patch_20261226_im_task_delegation_kit/patches/plugin_sugar_assistant_delegation_source.patch` | 9444 | `8021ce6113faf76b17ec1d94dddc19132c7bbabd42585f393a3017bda4f2bc41` |
| `patch_20261226_subagent_approval_forwarding/host_subagent_approval_forwarding_full.patch` | 9757 | `154ae2197259b52dc1743ccc9731318fafc0cfae50c2ca66df101a960d330246` |
| `patch_20261226_subagent_approval_forwarding/host_subagent_approval_forwarding_source.patch` | 3414 | `10336abb89a5054ec143f6cd3791f6551c4cc93c5e10e4e350c8b3b730ced33d` |
| `patch_20261226_subagent_approval_forwarding/plugin_sugar_assistant_subagent_approval_full.patch` | 8597 | `0daaab55befe6f3b7ff2732e5cad58cf1827da9aac62c3f56e9697bd7e3c5fd6` |
| `patch_20261226_subagent_approval_forwarding/plugin_sugar_assistant_subagent_approval_source.patch` | 3644 | `a0ae0579f0676f632c193affcf0001792ed8b5fe07231026936c460110642c6b` |

## 历史清理说明

- **2026-12-27**：2026-09~10 月的 9 组历史补丁包（`patch_20260921/`、`patch_20260922/`、`patch_20260930/`、`patch_20261005/`、`patch_20261005_bundle/`、`patch_20261013_from_20261012/`、`patch_20261014_from_20261013/`、`patch_20261019_from_20261014/`、`patch_20261020_from_20261019/`，均早已合入主线代码历史）已清理瘦身，释放约 24.4 MiB（25.6 MB）工作区体积。如需追溯，可从 git 历史检出对应目录（如 `git checkout 512a39b1 -- patches/<目录名>`）。
