---
name: sugar-agent-manual
description: "SugarAgent 产品手册：面向用户讲清每个功能在哪、怎么用、报错怎么办；也面向 Agent 说明自己的能力边界、工具/插件/技能/设置与安全规则。用户询问 SugarAgent 的界面、设置页、内置工具、内置插件、技能、MCP、Hooks、Goal、子代理、语音、用量统计、通知、桌面版，或遇到启动失败、模型报错、流式中断、工具被拒、插件/MCP 不生效等问题时使用；Agent 需要介绍自己、选择合适能力或核对配置路径时也使用。Use when users ask what SugarAgent can do, where a setting lives, how to use a feature, or how to troubleshoot an error."
---

# SugarAgent 产品手册

SugarAgent 是一个**本地运行的通用 Agent 平台**：FastAPI 后端驱动 ReAct 循环，浏览器 Web UI 负责交互，桌面安装包提供托盘与原生能力，插件 / 技能 / MCP 负责扩展。

这份手册有两个读者：

- **用户**：想知道某个功能在哪、怎么开、怎么用、出错怎么办。
- **Agent（你自己）**：需要准确介绍自己的能力、边界、权限与排障入口，不能臆造功能。

## 一页速览

| 维度 | 事实 |
|---|---|
| 主界面 | 浏览器打开本地地址（默认 `http://127.0.0.1:<port>`），或桌面版窗口 |
| 设置中心 | `/settings`，聊天页齿轮按钮以浮层打开；共 10 个分区 |
| 权限模式 | 请求批准 / 替我审批 / 完全访问权限，全局持久，切换立即生效 |
| 工具 | 20+ 内置工具 + 插件工具 + MCP 工具；非白名单工具按需披露（`tool_search`） |
| 扩展 | 技能（SKILL.md）、插件（Plugin API v1）、MCP Server、Hooks |
| 长任务 | Goal（服务端续跑）、子代理 `task`、后台任务 `job_*`、持久终端 `terminal_*` |
| 数据 | `workspace/`（会话/技能/附件）、`.config/`（配置与缓存）、`logs/`、`TempOutput/` |
| 版本 | 桌面安装包 `packaging/package.json`；前端运行戳 `v5.YYYYMMDD` |

## 先判断问题类型，再读对应参考

| 用户问的是 | 读取 |
|---|---|
| 这是什么、怎么装、怎么启动、数据在哪、术语（会话/轮/Run） | [references/01-overview.md](references/01-overview.md) |
| 界面某块是干什么的：侧栏、详情栏、插件页、浏览器页、附件、Todo、子代理、通知、主题字号 | [references/02-frontend.md](references/02-frontend.md) |
| 有哪些工具、参数怎么填、为什么被拒、结果被截断/超时 | [references/03-tools.md](references/03-tools.md) |
| 内置插件各干什么、怎么装/启停/热重载、技能怎么用和怎么做 | [references/04-plugins-and-skills.md](references/04-plugins-and-skills.md) |
| 设置页每一项在哪、默认值、要不要重启、环境变量含义 | [references/05-settings.md](references/05-settings.md) |
| Goal 怎么建、Hooks 怎么写、MCP 怎么接 | [references/06-goal-hooks-mcp.md](references/06-goal-hooks-mcp.md) |
| 报错、卡住、连不上、模型 401/429、插件不生效、会话打不开 | [references/07-troubleshooting.md](references/07-troubleshooting.md) |
| “你能做什么/不能做什么”、如何诚实自述、如何选能力 | [references/08-agent-self.md](references/08-agent-self.md) |
| 会话权限分级：机主/白名单/私聊/群聊/陌生各能做什么、能碰哪些目录、工具到哪一档 | [references/09-session-permissions.md](references/09-session-permissions.md) |

## 回答规则

1. **先结论后步骤**：一句话说清在哪、做什么，再给编号步骤。
2. **用界面真实标签**：中文界面写“设置 → 插件”，英文界面写对应 English label；环境变量、事件名、工具名、配置键保持原文。
3. **不臆造**：不确定某个开关是否存在时，先看设置页或读 `app/.env.example`；不要凭印象编选项名。
4. **给验证与回滚**：改完怎么确认生效、失败怎么恢复（关开关 / 删配置 / 重启）。
5. **风险显式**：涉及启动外部进程、发送数据到外部服务、写入外部系统时，说明来源、权限、数据范围与审批点。
6. **区分“能用”和“已启用”**：插件、技能、MCP 都可能已安装但未启用；先看开关与发现结果。

## 安全与边界（必须准确表述）

- 权限模式是**应用层防护**，不是操作系统沙箱；`app_restricted` 以当前系统用户运行。
- 三档之外的硬红线始终生效：格式化/磁盘写入/关机等非删除高危命令必须一次性人工确认；终止 Agent、沿父进程链杀进程、删除控制器运行文件一律拒绝。
- 插件与 MCP 都可能启动外部进程或访问外部服务；注册确认只授权加载与发现，具体调用仍按当前权限模式审批。
- 技能只是给 Agent 的说明与资源，**不等于自动执行代码**；需要执行能力时配合工具、插件或 MCP。
- Hook 修改工具参数后仍要走正常审批，不能借 Hook 绕过权限。
- 不要声称所有 Claude / Codex / 第三方插件都能直接运行；按兼容性诊断区分原生、兼容、部分兼容、不支持。

## 常用入口速查

| 想做的事 | 去哪 |
|---|---|
| 换模型 / 加模型档案 | 设置 → 模型（列表第一项是新会话默认） |
| 开关技能 | 设置 → 技能 |
| 装插件、启停、热重载 | 设置 → 插件 |
| 接外部工具服务 | 设置 → MCP |
| 加生命周期自动化 | 设置 → Hooks |
| 改权限、加规则、信任扩展 | 设置 → 安全与权限 |
| 改端口、超时、并发、日志等进阶项 | 设置 → 环境变量（保存后多需重启） |
| 改工作区 / 技能目录 / 日志目录 | 设置 → 目录与路径（改工作区需重启） |
| 看 token 用量 | 设置 → 用量统计 |
| 语音输入与朗读 | 设置 → 插件 → 语音输入与朗读（插件设置）；详见 `docs/speech_input.md` |
| 后台任务与终端 | 聊天页任务面板 / `job_*`、`terminal_*` 工具 |

修改配置后若行为没变：先确认保存成功 → 看该分区是否标注“需重启” → 必要时重启后端或桌面应用。
