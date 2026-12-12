# 06 · Goal、Hooks 与 MCP

## 一、Goal（持久目标）

### 何时用

用户明确要求“持续做到……”“写个 goal 并开始实施”“直到测试全绿”——需要跨多轮推进且有验收条件的任务。普通问答、一次性修改不要建 Goal。

### 开关

```dotenv
GOAL_ENABLED=1
```

`0` 全局禁用；重启后端生效。禁用不会把未完成目标标记为完成。

### 工具

| 工具 | 作用 |
|---|---|
| `create_goal(objective, token_budget?)` | 创建目标；`objective` 必须具体、可验收；只有用户明确给出预算时才传 `token_budget` |
| `get_goal()` | 读取状态、进度、用量、剩余预算 |
| `update_goal(status, reason?)` | 完成（`completed`）、阻塞（`blocked`）、继续（`continue`） |

同一会话同一时间只能有一个活动/暂停（`active`/`paused`）的 Goal；新建前先 `get_goal()`。

### 流程

1. 把用户要求改写成含交付物与验收条件的 `objective`。
2. 创建后立即开始第一项实质工作。
3. 每轮继续前读状态，记录用量与进展。
4. 预算耗尽 → 暂停等用户恢复/加预算，不要伪装完成。
5. 验收条件全满足 → 标记完成（双阶段完成流程，独立 Judge 复核）。
6. 同一阻塞原因至少在 3 次不同报告/续跑中重复且无安全替代路径，才标记阻塞。

### update_goal 的四个状态

| status | 语义 | 何时用 |
|---|---|---|
| `continue` | 恢复暂停或阻塞的 Goal（相当于播放键） | 用户要求继续，或报告的阻塞已解除 |
| `completed` | 请求独立 Judge 复核 | 验收条件已达成；Judge 判 done 后进入人工复核 |
| `blocked` | 上报重复阻塞 | 同一阻塞反复出现且无安全替代路径 |
| — | `additional_budget` 只在用户明确授权时传 | 预算耗尽且用户同意追加 |

用户手动暂停的 Goal 不要自动恢复；只有用户明确要求时才 `continue`。

### 状态

`active` / `paused` / `completed` / `blocked` / `cancelled`。

### 误区

- 用户说“帮我修一下”不等于要建 Goal。
- 不要擅自设预算；不要因任务大/慢就标阻塞。
- 暂停、恢复、取消走 Goal 控制流程，不要手改状态文件。

### 界面

聊天页 Goal 面板显示目标、预算、进度、暂停/恢复/结束；对话流里有 Goal 事件卡片。

---

## 二、Hooks（生命周期自动化）

### 何时用

在固定事件自动执行命令、补上下文、拦截或暂停：审计、安全策略、格式化、通知、Goal 生命周期。**不要**用 Hook 承载专业知识（那是技能）。

### 开关与路径

```dotenv
HOOKS_ENABLED=1
HOOKS_PATH=
STOP_HOOK_MAX_RETRIES=3
```

`HOOKS_PATH` 空时读 `WORK_DIR/hooks.json`；插件内的 Hook 还需 `PLUGINS_ENABLED=1`。

### 事件

- 会话：`SessionStart`、`SessionEnd`、`UserPromptSubmit`
- 工具：`PreToolUse`、`PostToolUse`、`PostToolUseFailure`
- 子代理：`SubagentStart`、`SubagentStop`
- 上下文：`PreCompact`、`PostCompact`
- 运行：`Stop`、`RunFailed`
- Goal：`GoalCreated`、`GoalBeforeContinue`、`GoalCompleted`、`GoalBlocked`

### 最小配置

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "run_shell|write_file",
        "command": {
          "windows": ["python", "scripts/check_tool.py"],
          "unix": ["python3", "scripts/check_tool.py"]
        },
        "timeout": 10,
        "failure_policy": "block",
        "env_allowlist": ["WORK_DIR"]
      }
    ]
  }
}
```

### 输入输出协议

从 stdin 读 JSON 事件；stdout 只输出一个 JSON：

```json
{
  "decision": "allow",
  "updated_input": {},
  "additional_context": "检查已通过",
  "user_message": ""
}
```

- 决策：`allow` / `continue` / `deny` / `ask` / `pause`
- 失败策略：`ignore` / `warn` / `block` / `pause`
- 调试日志写 stderr，不要混进 stdout。

### 安全规则

- Hook 以本机用户权限运行，只加载可信脚本。
- 用 `env_allowlist` 最小化环境变量，避免泄露密钥。
- 给命令设合理超时；写操作/敏感工具用 `block` 或 `ask`。
- `updated_input` 只改候选参数，改完仍走正常审批。
- `Stop` Hook 必须有有限重试，防止死循环。

### 排障

设置 → Hooks 看事件、来源、matcher、启用状态；先给只读工具挂一个记录型 Hook 验证链路，再扩大范围。全局回滚：`HOOKS_ENABLED=0` 重启。

---

## 三、MCP（外部工具服务）

### 何时用

需要现成的外部能力：文件系统、数据库、浏览器、企业服务、第三方 API。MCP 提供工具，技能规定流程，Hook 做检查。

### 传输方式

| 方式 | 适用 | 配置要点 |
|---|---|---|
| stdio | 本地命令型服务器 | `command`、`args`、`env` |
| SSE | 远程长连接 | `url`、headers |
| Streamable HTTP | 新版远程 | `url`、headers |

后端使用专用后台事件循环连接 MCP，避免跨循环绑定错误。

### 配置位置

- 设置 → MCP 页（推荐）或 `.config/mcp_servers.json`（也可用 `MCP_SERVERS_JSON` 环境变量）；配置根键支持 `servers`，也兼容 `mcpServers`。
- 每台服务器可加 `tools.include` / `tools.exclude` 做增量过滤。

示例：

```json
{
  "servers": {
    "example": {
      "command": "example-server",
      "args": ["--stdio"],
      "env": {"TOKEN": "${EXAMPLE_TOKEN}"},
      "tools": {"include": [], "exclude": ["unused_tool"]}
    }
  }
}
```

### 注册与审批

- `EXTENSION_REGISTRATION_APPROVAL_ENABLED=0`（默认）：直接注册连接。
- 设为 `1`：首次注册或配置摘要变化需用户确认；确认只授权连接与发现，**调用仍按权限模式审批**。
- `MCP_UI_APPROVAL`、`MCP_UI_APPROVAL_ALLOW_REGEX` 控制哪些调用在浏览器弹审批。

### 工具可见性

MCP 工具默认进入按需披露：`tool_search` 找 → `tool_describe` 看参数 → `tool_call` 调用。想常驻可写入 `pinned_tools`（`.config/tool_search.json`）。

工具默认使用服务器里的本地名；不同服务器或插件重名时才加前缀，以当前工具目录显示的名字为准。

### 排障

| 现象 | 检查 |
|---|---|
| 连接失败 | 命令是否存在、Node/Python 版本、工作目录、环境变量；看设置页诊断 |
| 工具数为 0 | 服务器是否声明 tools、是否被 include/exclude 过滤 |
| 调用超时 | 服务器自身超时、首次冷启动、网络代理 |
| 结果报错 | MCP 的 `isError` 会映射为失败；看服务器 stderr 日志 |

### 安全

- 只连接可信服务器；stdio 服务器以本机权限运行。
- 远程服务器注意数据外发范围与凭据；环境变量用 `${VAR}` 引用，不要写死密钥。
- 出口控制（egress）可限制服务器访问范围。

---

## 四、三者怎么配合

| 场景 | 组合 |
|---|---|
| 每天自动审查代码并汇报 | Hook（SessionStart）注入规范 + 技能（审查流程）+ Goal（持续任务） |
| 接入公司知识库 | MCP（检索服务）+ 技能（检索策略）+ Hook（PreToolUse 校验查询范围） |
| 长任务无人值守 | Goal（续跑）+ 桌面通知插件（完成提醒）+ 后台任务（`job_*`） |
