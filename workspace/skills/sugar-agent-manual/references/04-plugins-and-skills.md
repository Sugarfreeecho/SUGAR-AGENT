# 04 · 插件与技能

## 1. 插件是什么

插件是**可执行扩展包**：一个目录 + `.myagent-plugin/plugin.json`，可以携带：

- Python / Node 工具（在独立持久 Worker 中运行）
- Hook（生命周期自动化）
- Slash Command（`/命令`）
- 技能（`skills/<name>/SKILL.md`）
- MCP Server 声明、子代理定义、提示词

插件与“技能”不同：技能只是说明与资源，插件能注册可执行能力。

## 2. 内置插件一览

| 插件 ID | 名称 | 作用 |
|---|---|---|
| `agent-goal` | Goal Workflow | 持久目标：创建/续跑/预算/独立完成评审 |
| `agent-team` | Agent Team | 可选的多会话协作（队长派活、成员领取、汇报） |
| `execution-tools` | Execution Tools | 后台作业 `job_*` 与持久终端 `terminal_*`（含用户 PTY） |
| `computer-use` | Computer Use | 可选桌面操作（Cua Driver 原生 SDK / MCP），默认关闭 |
| `change-review` | Change Review | 按行审查文件改动并安全撤销 |
| `session-todo` | Session Todo | 会话待办计划 UI（扩展状态驱动） |
| `desktop-notifications` | Desktop Notifications | 无人值守会话完成/失败的系统通知 |
| `voice-input` | 语音输入与朗读 | 语音转写（API 或本地 SenseVoice）+ Final 卡片朗读 |
| `web-search-providers` | Web Search Providers | DuckDuckGo/Brave/Tavily/SearXNG/Jina 搜索传输与 `web_search` 工具 |
| `chatgpt-subscription` | ChatGPT Subscription | 用 ChatGPT 订阅账号登录，本地 Responses 适配器 |
| `acp-agents` | ACP Agents | 标准 ACP v1 双向接入：对外提供本地 Agent / 对外委派 |
| `feishu-transport` | Feishu Remote Transport | 飞书远程控制传输（鉴权、白名单、群聊@） |
| `sugar-bili-scroll` | 刷B站（值班） | B 站多账号值班、入站回复、直播工作流 |
| `game-arena` | Game Arena | 五子棋 / 围棋对战（两个会话用阻塞工具对弈） |
| `thread-monitor` | Thread Monitor | 只读采样线程数与并发，排查线程池泄漏 |
| `repo-engineering` | Repo Engineering | 声明式 Skill 插件示例，会被真实发现：代码审查/测试/changelog/发布检查 |

`examples/plugins/hello-python` 是可执行插件写法示例，**不会被实际加载**。

## 3. 安装与管理

入口：**设置 → 插件**（`/setup/extensions` 也可）。

| 操作 | 说明 |
|---|---|
| 安装 | 从本地目录、压缩包或 Git URL 安装/更新；支持私有 Python/Node 依赖准备 |
| 启用/停用 | 即时生效；停用会卸载其工具、Hook、页面 |
| 重新发现 / 热重载 | 改完插件代码或清单后刷新，无需重启后端 |
| 设置 | 插件可声明配置项（`plugin.json` → settings schema），在插件卡片“设置”里填 |
| 移除 | 可恢复卸载（进回收目录），不会删用户数据 |
| 诊断 | 卡片显示兼容性、错误与警告；日志含插件 ID |

信任与审批：
- `EXTENSION_REGISTRATION_APPROVAL_ENABLED=0`（默认）时直接注册；设为 `1` 后，可执行插件首次启用或内容摘要变化需用户确认。
- 注册确认只授权“加载/连接/发现能力”，**具体工具调用仍按当前权限模式审批**。
- 插件页面以同源 iframe 嵌入，属于“受信任网页模型”，不是第三方沙箱；只安装可信来源。

## 4. 兼容性

支持原生 Plugin API v1，并对 Claude Code、Codex、Hermes Agent、OpenCode 的插件做兼容发现与适配诊断。诊断结果分为：原生、兼容、部分兼容、不支持。**不要承诺任意第三方插件都能直接运行**，先看诊断。

参考：`docs/plugin_api_v1.md`、`docs/hooks_plugins.md`。

## 5. 技能（Skill）

### 5.1 是什么

技能是给 Agent 的**说明书 + 资源包**：一个目录，含 `SKILL.md`（frontmatter：`name`、`description`）和可选脚本/模板/参考文档。Agent 通过 `activate_skill` 加载正文，再按需读 `references/`。

技能不会自动执行代码；需要执行时用工具、插件或 MCP。

### 5.2 位置与发现

- 用户技能：`workspace/skills/<name>/SKILL.md`（可用 `SKILLS_DIR` 覆盖）。
- 插件技能：`plugins/<id>/skills/<name>/SKILL.md`，以 `plugin:name` 区分来源。
- 发现规则：目录下有 `SKILL.md` 且 frontmatter 同时有 `name` 与 `description` 才会被列出。
- 打包白名单：`packaging/skills.allowlist.txt` 决定哪些技能进安装包。

### 5.3 启用与停用

**设置 → 技能**：开关即时生效；关掉后 Agent 不再看到该技能。是否可用只取决于开关与发现结果。

### 5.4 写作要点（给维护者）

1. `description` 写清“什么时候用”，包含中英触发词，避免过窄或过泛。
2. `SKILL.md` 只放路由与核心规则，细节拆到 `references/*.md`，按需读取。
3. 命令、路径、配置键要能在当前仓库/环境中验证；不要写不存在的开关。
4. 需要固定输出格式时给模板；需要脚本时放 `scripts/` 并在正文写调用方式。
5. 用 `skill-creator` 技能做新建、评测与描述优化。

### 5.5 技能 / 插件 / MCP 怎么选

| 需求 | 选 |
|---|---|
| 让 Agent 按固定流程做事、带参考资料 | 技能 |
| 需要新的可执行工具、Hook、命令、页面 | 插件 |
| 接入现成的外部工具服务（文件系统、数据库、浏览器、企业 API） | MCP |
| 打包分发整套能力 | 插件（可携带技能与 MCP 声明） |

组合顺序：先用 MCP/插件提供“能力”，再用技能规定“流程”，用 Hook 做“检查”，用 Goal 负责“持续完成”，最后用插件打包分发。

## 6. 插件故障速查

| 现象 | 先看 |
|---|---|
| 插件卡片显示“不兼容” | 兼容性诊断给出的缺失字段/API 版本 |
| 启用后工具没出现 | 是否启用成功、是否需要“重新发现”、工具是否被按需披露（`tool_search` 找） |
| 插件页面空白 | 插件 `web/index.html` 是否存在、CSP/资源路径、日志中的插件错误 |
| 改代码不生效 | 点“重新发现 / 热重载”；Python 依赖变更需重启 |
| 插件设置保存失败 | 必填项是否齐全、schema 校验错误文本 |
