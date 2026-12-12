# 05 · 设置中心详解

入口：聊天页齿轮按钮（浮层）或 `/settings`。共 10 个分区，分“即时生效”和“显式保存”两类。

## 1. 常规（instant）

| 项 | 取值 | 说明 |
|---|---|---|
| 界面风格 | 浅色 / 紫色 / 深色 | 立即生效，浏览器本地记忆 |
| 字号 | 12–20 px | 步进按钮 + 数字输入 |
| 会话列表 | 紧凑 / 详细 | 影响侧栏行高与信息密度 |
| 会话分组 | 按时间 / 按工作目录 | 侧栏分组方式 |
| 语言 | 中文 / English | 界面文案与 Agent 回复语言 |
| 新会话默认权限 | 三档权限 | 只影响以后新建的会话 |
| 新会话默认模型 | 模型档案列表第一项 / 指定 | 与聊天页选择共享 |

## 2. 模型（instant）

- **模型档案列表**：每项含 API 类型、方案名称、API 地址、API Key、模型名称、模型总窗口、上下文长度（压缩阈值）、输出上限、温度、推理强度、Responses 隐私（`store=false`）。HTTP 超时用环境变量 `OPENAI_HTTP_TIMEOUT`。
- **列表第一项 = 新会话默认**；聊天页输入区的模型选择器可临时切换。
- **探测连通性**：保存前可测 Base URL/Key/模型是否可用；失败会给出状态码与原因。
- 凭据保存在本地配置；界面不回显完整 Key。
- 兼容 OpenAI 风格接口与本地模型（`LOCAL_LLM_HOST` / `LOCAL_LLM`）。

## 3. 技能（instant）

- 列出用户技能与插件技能，来源标注 `project` / `plugin`。
- 开关即启用/停用；关掉后 Agent 不再看到该技能。
- 迁移/新增技能后点刷新；技能目录位置见“目录与路径”。

## 4. 插件（instant）

| 区域 | 能力 |
|---|---|
| 安装 | 选择目录 / 压缩包 / Git URL；支持私有依赖准备 |
| 已安装列表 | 启用开关、版本、来源、兼容性（正常/不兼容/警告） |
| 设置 | 插件声明的配置项（必填校验、默认值提示） |
| 重新发现 / 热重载 | 改代码或清单后刷新，不必重启 |
| 移除 | 可恢复卸载 |
| 插件页面 | 插件贡献的独立界面，随启用状态出现 |

## 5. Hooks（instant）

- 按事件分组展示：会话、工具、子代理、上下文、运行、Goal。
- 每条显示来源（用户 `hooks.json` / 插件）、matcher、命令、超时、失败策略、启用状态。
- 详见 [06-goal-hooks-mcp.md](06-goal-hooks-mcp.md)。

## 6. MCP（instant）

- 服务器列表：名称、传输方式（stdio / SSE / Streamable HTTP）、命令或 URL、状态、工具数。
- 每台服务器可配置 `tools.include` / `tools.exclude`（增量过滤，旧开关仍生效）。
- “工具按需披露”卡片：写回 `.config/tool_search.json`（`on` / `auto` / `off`、阈值、pin）。
- 注册确认：`EXTENSION_REGISTRATION_APPROVAL_ENABLED=1` 时，新服务器或配置摘要变化需确认。
- 诊断：连接失败原因、握手错误、工具发现数量。

## 7. 安全与权限（instant）

| 项 | 说明 |
|---|---|
| 权限模式 | 三档全局模式；切换立即影响新任务、子代理、后台任务 |
| 规则 | 会话级 allow / ask / deny 规则，可按工具或路径添加 |
| 扩展信任 | 待确认/已信任的插件与 MCP 注册；可撤销 |
| 低风险自动审查 | 让审查 Agent 先核对意图，减少打断 |
| 工作区外操作自动放行 | 默认关闭；开启后工作区外读写不再逐次询问 |
| 网页抓取白名单 / 免审批域名 | 收紧或放宽 `web_fetch` 与 egress |
| 其它安全项 | 出口控制、敏感文件策略等 |

## 8. 环境变量（explicit，保存后多需重启）

- 以键值表格编辑，敏感值脱敏显示；保存写入 `.env`。
- 改端口、并发、超时、压缩、Runtime V2 等进阶项都在这里。
- 保存后按提示重启后端；仅前端相关项刷新页面即可。

常见键分组：

| 分组 | 代表键 |
|---|---|
| 模型连接 | `OPENAI_BASE_URL`、`OPENAI_API_KEY`、`EXECUTOR_LLM`、`EXECUTOR_LLM_TYPE` |
| 上下文与输出 | `CONTEXT_WINDOW`、`MAX_OUTPUT_TOKENS`、`EXECUTOR_TEMPERATURE` |
| 超时与重试 | `OPENAI_HTTP_TIMEOUT`、`OPENAI_MAX_RETRIES`、`OPENAI_FIRST_TOKEN_HEDGE_TIMEOUT_SEC`、`OPENAI_TOTAL_REQUEST_BUDGET`、`STREAM_WORKER_IDLE_TIMEOUT_SEC`、`LOCAL_NETWORK_PROBE_TARGETS`、`LOCAL_DNS_PROBE_HOSTS`、`LOCAL_DNS_PROBE_TIMEOUT_SEC` |
| 运行限制 | `MAX_REACT_ITER`、`MAX_PARALLEL_TOOLS`、`SUBAGENT_MAX_DEPTH`、`SUBAGENT_MAX_REACT_ITER` |
| 目录 | `WORK_DIR`、`SKILLS_DIR`、`LOG_DIR` |
| Shell | `RUN_SHELL_INHERIT_SECRET_ENV`、`RUN_SHELL_FORCE_UTF8`、`RUN_SHELL_USE_BASH`、`RUN_SHELL_POWERSHELL` |
| 安全 | `SECURITY_ENABLED`、`EGRESS_HELPER_ENABLED`、`TOOL_UI_APPROVAL`、`MCP_UI_APPROVAL`、`EXTENSION_REGISTRATION_APPROVAL_ENABLED` |
| 扩展 | `PLUGINS_ENABLED`、`PLUGINS_DIR`、`HOOKS_ENABLED`、`HOOKS_PATH`、`MCP_ENABLED`、`MCP_SERVERS_PATH` |
| 搜索 | `WEB_SEARCH_PROVIDER`、`WEB_SEARCH_MAX_RESULTS`、`TAVILY_API_KEY`、`BRAVE_API_KEY`、`SEARXNG_BASE_URL` |
| 前端/流式 | `MYAGENT_SMOOTH_STREAM_ENABLED`、`MYAGENT_ENABLE_STREAM_RECONNECT`、`MYAGENT_ENABLE_FINAL_RECONCILE`、`CHAT_SSE_KEEPALIVE_SEC` |
| Runtime V2 | `RUNTIME_VERSION`、`RUNTIME_V2_STRICT`、`RUNTIME_V2_SNAPSHOT_*` |
| 远程 | `MYAGENT_REMOTE_CONTROL_ENABLED`、`FEISHU_*` |
| CPU 压力 | `CPU_PRESSURE_ENABLED`、`CPU_PRESSURE_BUSY_PERCENT`、`CPU_PRESSURE_TOOL_CONCURRENCY` |

## 9. 目录与路径（explicit，改工作区需重启）

| 项 | 说明 |
|---|---|
| 工作区目录 `WORK_DIR` | Agent 读写根；修改后需重启 |
| 技能目录 `SKILLS_DIR` | 默认 `workspace/skills` |
| 日志目录 `LOG_DIR` | 留空用默认位置 |
| 插件目录 `PLUGINS_DIR` | 插件安装位置 |
| Hooks 配置 `HOOKS_PATH` | 留空读工作区 `hooks.json` |
| Node 路径 `NODE_HOME` | 插件/前端构建用 Node 位置 |

## 10. 用量统计（instant，只读）

- 汇总：累计 Token（输入/输出）、请求数、会话数、上下文命中。
- 维度：按天、按模型、按会话；点会话看明细。
- 明细：LLM 请求（首 token、耗时、状态）、Run 墙钟、API 流累计、工具调用与耗时、阶段耗时、Token 曲线、文件变更。
- 数据来自本机执行记录缓存（`.config/usage_stats_cache.json`），**不出本机**；可手动刷新。

## 10.5 定时任务（Scheduled tasks）

- 位置：设置 → 定时任务；与 `scheduled_tasks` / `manage_scheduled_task` 操作的是同一批任务。
- `manage_scheduled_task` 的 `create` 需要 `name`、`instructions`、`trigger`；默认目标就是当前会话，`new_chat=true` 则每次运行新建会话（不能与 `session_id` 同用）。
- `update` / `pause` / `resume` / `delete` 必须先 `scheduled_tasks(action=get)` 拿到 `expected_revision`，否则会被拒绝。
- `run` 只是手动补跑一次，不改变原有排期；`trigger` 支持 `at`、`after`、`interval`、`daily`、`weekdays`、`weekly`、`monthly`、`cron`。
- `notification` 默认 `important`（失败、未知结果、需要用户操作时才提醒）；`misfire` 默认 `latest`（停机后只补最近一次）。
- 创建后可用 `show_user(kind="settings", section="schedules")` 直接打开任务页给用户看。
- `runtime_override` 只能收紧、不能扩大调用方已有的工具、预算与授权。

## 11. 保存与生效规则

| 类型 | 行为 |
|---|---|
| instant | 改动立即写入并生效（主题、字号、权限、插件开关） |
| explicit | 需点“保存”；有未保存提示，离开会确认 |
| 需重启 | 环境变量、工作区、部分 Runtime/服务端项；按分区提示操作 |
| 失败 | 分区显示错误文本；不要重复点保存，先按提示修正 |
