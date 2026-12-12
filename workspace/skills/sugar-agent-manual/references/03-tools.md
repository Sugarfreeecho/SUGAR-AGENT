# 03 · 内置工具

工具是 Agent 唯一的执行通道。所有工具都有统一状态（`ok` / `timed_out` / `truncated` / `failed` + 退出码/耗时），并受权限模式与审批控制。

## 1. 工具清单

### 文件与目录

| 工具 | 用途 | 关键参数与边界 |
|---|---|---|
| `read_file` | 读文本行范围；直接查看图片（PNG/JPEG/WebP/GIF/BMP/SVG，大图自动缩放） | `path`、`start_line`、`line_count`；图片忽略行参数 |
| `write_file` | 写文本；`temporary=true` 写入运行时 scratch 并在执行后清理 | 覆盖前先读；同名已存在时按需递增版本号 |
| `edit_file` / `apply_patch` | 精确替换 / Codex 风格补丁 | 补丁需带足上下文；失败不产生半改 |
| `delete_file` | 软删除到工作区 `.trash`（超过 `TRASH_SIZE_WARN_MB` 拒绝移动） | 受限模式拒绝 `sessions/`、`skills/`、`.trash/`；完全访问模式不再拦截，但仍进 `.trash` 可恢复 |
| `ls` | 列目录；文本文件可统计行数 | 单文件上限 5 MiB；压缩包显示 `—` |
| `glob` | 文件名模式匹配 | 支持 `**`；优先于全量 `grep` 定位 |
| `grep` | 内容正则搜索 | 可限定目录/文件类型；`fixed` 模式匹配字面量；结果有上限并可截断 |

路径规则：`/` 是工作区根（虚拟路径）；绝对路径可用于工作区外，但受权限与审批限制。

### Shell、后台任务与终端

| 工具 | 用途 | 说明 |
|---|---|---|
| `run_shell` | 执行命令 | Windows 用 PowerShell，POSIX 用 Bash；带超时、输出截断、危险命令拦截与 egress 出口控制 |
| `run_shell(run_in_background=true)` | 后台作业 | 返回 `job_id`，不阻塞当前轮 |
| `job_output` / `job_list` / `job_kill` | 读输出、列作业、取消 | `job_output(timeout)` 超时只表示“还没输出”，不代表失败 |
| `terminal_*` | 持久 PTY：`open/send/read/signal/close/list` | 有状态、可交互；`inferred_idle` / `timeout` 不证明命令退出 |

Shell 注意：
- 后台作业在轮次结束后继续，页面关闭也不影响。
- 终止 Agent 自身、沿父进程链杀进程、重启控制器等操作被拒绝（自保护）。
- 输出编码：PowerShell 前置统一 UTF-8（`Get-Content/Set-Content/Add-Content` 默认 utf8）；GBK 文件需显式 `-Encoding Default`。
- 执行器按主机选择：Windows 默认 PowerShell（`-EncodedCommand`，UTF-16LE Base64，不经 cmd.exe）；装了 Git Bash 且未禁用时走 `bash -lc`；POSIX 走 bash 或 sh；两者都没装时 `run_shell` 直接失败。
- PowerShell 语法：管道用 `|`、分句用 `;`，不要用 `&&`/`||`；双引号里的 `$` 会被展开（如 `$?`），复杂脚本先 `write_file` 一个 `.py` 再 `python ...`。
- Git Bash 语法：不要粘裸 CMD（如 `dir /s /b`，必要时 `cmd /c "..."`）；不要假设 `wc`/`head`/`grep` 在 PATH 上，缺失时用 Python。
- 含空格的路径要加引号；`run_shell` 超时上限 600 秒。
- `login=false` 可跳过登录 shell 的启动配置；默认 cwd 是 `WORK_DIR`，可用 `workdir` 覆盖。
- 输出很大时会被截断或摘要；二进制输出尤其如此，需要完整内容就写文件再读。
- 普通命令在 `timeout_ms` 内没结束且执行工具已启用时，会被提升为后台作业，用 `job_output` 继续读。
- 参数一律用 `command` / `workdir` / `timeout_ms` / `login`；旧名 `args`、`working_dir`、`timeout` 不接受。

### 网络

| 工具 | 用途 | 边界 |
|---|---|---|
| `web_search` | 搜索（提供方由插件注入：DuckDuckGo/Brave/Tavily/SearXNG/Jina） | 结果数受 `WEB_SEARCH_MAX_RESULTS` 限制 |
| `web_fetch` | 抓网页并转纯文本 | SSRF 防护（拒绝内网/回环）、重定向上限、去标签 |
| `web_download` | 下载文件到工作区 | 字节上限 `WEB_DOWNLOAD_MAX_BYTES`；文件名冲突自动改名 |

### 交互与展示

| 工具 | 用途 | 说明 |
|---|---|---|
| `ask_user` | 结构化提问（1–4 题，2–4 选项，可带图片/二维码） | 必须单独调用；答案返回后继续 |
| `show_user` | 主动展示网页/文本/图片/文件/插件页/通知 | 不等待回答；不代表用户已读 |

### 会话、上下文与技能

| 工具 | 用途 |
|---|---|
| `update_todo` | 维护会话 Todo 计划（多项可并行进行中） |
| `context_manage` | 压缩上下文 / 编辑 key_context（`compact`、`edit_key_context`） |
| `history_context` | 搜索或分页读取当前/全部会话的历史与压缩归档，返回干净语义文本 |
| `activate_skill` | 按名加载技能说明与资源目录 |
| `switch_work_dir` | 切换会话工作目录（需审批，`grant.once`） |
| `request_restart` | 请求重启后端加载代码/配置改动（需人工确认） |

### Goal 与子代理

| 工具 | 用途 |
|---|---|
| `create_goal` / `get_goal` / `update_goal` | 创建、查询、完成/阻塞持久目标（同一时间仅一个活动 Goal） |
| `task` | 启动/管理子代理：隔离会话、best-of-n 并行、运行中 steer、运行中切模型、托管 worktree |

`task` 的子代理不会继承父对话原文，必须给自包含的交接说明（目标、路径、事实、约束、验收方式）。

`task` 补充细节（工具描述已精简，完整规则在此）：

- **动作**：`start` 新建；`resume` 继续同一个直接子代理，只用于真正的后续追问，不能拿来轮询；`status` 非阻塞看状态；`collect` 取最终输出；`interrupt` 取消；`steer` 给运行中的子代理追加指令；`switch_model` 在安全边界换档案；`worktree` 检查/合并/丢弃托管工作树。
- **复用优先**：已有同类子代理时先 `status`，再 `collect` 或 `resume`；不要因为上一个已完成就新建重复子代理。
- **并行**：多个子代理的写入范围必须互不重叠；父代理负责核对证据、去重、解决冲突后再给结论。
- **图片**：当前模型能看图就用 `read_file` 自己看；不能看图时把本地路径或图片 URL 放进 `file_attachments`，prompt 里引用本地图片路径要加双引号。
- **best-of-n**：`subagent_type=best-of-n-runner` + `n` 启动多个不同策略的尝试，父代理比较后择优。
- **worktree**：`isolation=worktree` 要求隔离，不可用时直接失败；`auto` 在检出干净时用托管工作树，否则退回共享工作区。
- **只读**：`readonly=true` 是严格本地只读 Ask 模式（无写入、Shell、网络、MCP）。

### 工具发现（按需披露）

非白名单工具默认不在模型工具表里，需要时：

1. `tool_search`：按关键词找工具（`select:name` 或 `+必含词`）。
2. `tool_describe`：拿完整参数 schema。
3. `tool_call`：用精确名称调用。

白名单常驻工具（内置工具、会话管理、后台任务与终端）始终可用；MCP 与插件工具默认走披露。配置见 `docs/tool-disclosure.md` 与 `.config/tool_search.json`。

## 2. 结果状态与常见“失败”

| 显示 | 含义 | 处理 |
|---|---|---|
| `ok` | 成功 | — |
| `timed_out` | 超时；可能有部分输出 | 缩小范围、加超时或改后台 |
| `truncated` | 输出被截断 | 分段读取/加过滤条件 |
| `failed` | 明确失败（带错误码） | 看错误信息，不要重试同样参数 |
| 退出码非 0 | Shell 进程失败 | 先看 stderr；不要把“命令跑了”当成功 |

注意：
- 搜索无匹配**不是失败**；读到文件正文里的 `Error:` 字样也不构成工具失败（状态由适配器判定）。
- `job_output` 超时、`terminal_send` 的 `inferred_idle` 都只是观察窗口结束，不代表作业失败。
- 历史回放保留当时的判定，不会用新规则重判旧记录。

## 3. 审批与拒绝

- 需要审批时弹出审批卡片：允许 / 拒绝 / 替我分析；拒绝会带上理由。
- 工作区外操作与工具执行**分开审批**：先批路径处理，再批具体工具。
- 规则可在“设置 → 安全与权限”里维护（会话级规则 + 全局默认）。
- 拒绝不是错误：Agent 应换一条不需要该权限的路径，或向用户说明需要什么权限。

## 4. 路径、临时文件与工作区

- 项目交付文件写到用户指定目录；一次性脚本用 `temporary=true`（落在 `TempOutput`，执行后清理）。
- 临时目录通过 `TEMP/TMP/TMPDIR` 暴露给 Shell，统一指向运行时 scratch。
- 会话工作区可在“设置 → 目录与路径”或“切换工作目录”审批后修改；旧子会话保留原根。
- `WORK_DIR` 之外的绝对路径可用：受限模式会对目标目录弹一次审批卡；`delete_file` 对 `sessions/`、`skills/`、`.trash/` 一律拒绝。
- 完整工具结果留在 `TempOutput/tool-results`，需要回读历史结果时去这里找。
- `apply_patch` 只接受一个 `patch` 参数（没有 `before`/`after`/`path`/`search`/`replace`）；补丁用 Codex 语法，`*** Begin Patch` / `*** End Patch` 为边界，每段以 `*** Add File:` / `*** Update File:` / `*** Delete File:` 开头。改前先读目标、复制精确上下文行；失败是原子的（不产生半改），重读文件后重建 hunk，不要原样重试。
- `read_file` 的 `end_line` 仍被内部接受但不再推荐；图片忽略行参数，大图自动缩放，不要装图片库或写转换脚本。
- `write_file` 省略 `path` 时写入 `AGENT_DEFAULT_WRITE_FILENAME`（默认 `output.txt`）；`contents` 的旧别名是 `content`。

## 5. 给用户的解释模板

> 这个操作会用 `grep` 在工作区里搜关键词（只读，不需要审批）；如果要跑构建命令，会用 `run_shell`，在“请求批准”模式下工作区内的普通命令自动放行，删除与工作区外命令会弹审批。

## 6. 工具使用细则（场景做法）

> 场景化做法在此；硬约束（`ask_user` 唯一调用、`request_restart` 单独调用、审批与禁区）仍以 system prompt 与工具定义为准。

### ask_user

- 一次 1–4 个问题，每题 2–4 个互斥选项；推荐项放第一并在标签里注明。
- 前端会自动提供「其他」，不要自己加 Other 选项。
- 必须是该条 assistant 消息里唯一的工具调用，不能和读取、Shell、MCP 等批量发出。
- 问题正文与 preview 都是纯文本：不要塞 Markdown 图片，不要编造 Base64。
- 图片/二维码：先用 `read_file` 拿到 `attachmentId` 作为 `attachment_id`，或用工具真实返回的 `data_url`；单张 ≤2 MiB，单次 ≤8 MiB、≤4 张。
- 扫码登录：给出「已扫码 / 二维码失效 / 取消」等选项；用户说已扫码后要实际核验登录态，失效就重发新码与新问题。

### show_user

| kind | 行为 |
|---|---|
| `webpage` | 详情栏打开 URL（含本机开发服务），URL 不要带凭据 |
| `text` | 详情栏展示文本/Markdown |
| `image` | 详情栏展示图片（`attachment_id` 与 `data_url` 二选一） |
| `file` | 展示任意本地文件；绝对路径可超出工作区，相对路径按会话工作目录解析；不需要读文件审批，也不回传正文 |
| `plugin` | 打开已启用插件的声明页面 |
| `notice` | 顶部提示条，默认 8 秒，0 表示常驻 |
| `settings` | 打开指定设置页签，但不保存任何修改 |
| `notification` | 请求桌面通知，网页关闭也能发；返回 requested/unavailable/failed/unknown |

- 不等待回答，调用后继续工作；需要用户选择时另起一次 `ask_user`。
- 只展示值得看的内容，不要每个进度都发。
- 展示或通知请求成功 ≠ 页面加载成功、用户已读或已登录。
- 历史回放或重放的事件不会重复触发这些自动动作。
- `notification` 只走已启用的桌面通知提供方，返回 `requested` / `unavailable` / `failed` / `unknown`；不要声称用户已读。
- `notice` 的 `duration_ms` 范围 1000–30000，默认 8000，`0` 表示常驻直到手动关闭。
- `settings` 的 `section` 可用值：`general`、`models`、`skills`、`plugins`、`hooks`、`mcp`、`usage`、`security`、`schedules`、`env`、`paths`，或 `plugin:<plugin_id>:<section_id>`。
- `file` 与 `image` 的区别：`file` 给任意本地文件路径（绝对路径可超出工作区），`image` 用 `attachment_id` 或 `data_url` 二选一，且必须带 `alt`。

### 文件与路径（补充第 4 节）

- 同名文件：新建交付物前先看是否存在，存在就递增 `_v2`、`_v3`；源码与配置按原文件原地改。
- 工作区外：可直接用绝对路径 `apply_patch`/`write_file`/`edit_file`，受限模式会弹审批卡；`sessions/`、`skills/`、`.trash/`、`app/.env`、安全库仍拒绝。

### 历史与记忆

- `history_context(action=search|read, scope=current|global, query, ref, limit, offset, max_chars)`。
- 默认 `scope=current`；用户明确要跨会话才用 `global`。`action=read` 用搜索返回的 `ref` 分页读。
- 默认输出不含存储元数据；证据不足且必须看原文件时再加 `include_source=true`，并对返回的 `source_file` 用 `grep`/`read_file`。
- 不要只凭压缩摘要推断结论。

### 图片与截图

- 需要自己看画面时不要把截图写成 `filename` 参数；图像会作为附件进入输入。
- 工具结果里的纯路径不会被自动扫描；已落盘的图片直接 `read_file`（PNG/JPG/JPEG/GIF/WebP/BMP，大图自动缩放）。
- 不要为看图装图片库或写转换脚本。
- 当前模型未声明图片输入时 `read_file` 会拒绝：如实说明并建议切换识图模型，或把图片交给支持图片的 `task` 子代理（`file_attachments`）。

### 依赖

- 先探测：`python -c "import pptx"`、`where node`（Windows）/`which node`。
- 未经同意不装包、不改系统环境；缺依赖时说明原因并给出安装命令。
- 已有替代方案时优先换方案（如 Node 缺失但可用 python-pptx）。

### 会话存储（Runtime V2）

- 会话目录：`workspace/sessions/<会话ID>/`；Runtime V2 以 `events.jsonl` 为事实源，`snapshots/latest.json`、metadata、索引与引用 blob 为可重建状态。
- 旧版 `llm_history.json`、`ui_events.json`、`key_context.md`、`todo_plan.md` 可能缺失或过期，**不能**当上下文权威。
- 不要直接改 Runtime V2 存储文件：压缩/摘要用 `context_manage`，计划用 `update_todo`，历史检索用 `history_context`。
- 旧版会话（非 V2）常见文件：`llm_history.json`、`dialogue_history.json`、`work_messages.json`、`ui_events.json`、`key_context.md`、`todo_plan.md`、`metadata.json`。

## 7. 相关文档

`docs/tool-disclosure.md`（按需披露）、`docs/tool_result_status.md`（状态判定）、`docs/execution_recovery.md`（执行恢复）、`docs/temp_output_layout.md`（临时目录）。
