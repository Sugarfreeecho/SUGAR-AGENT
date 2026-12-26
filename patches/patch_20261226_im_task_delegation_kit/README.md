# IM 助手插件「任务委派与子代理调度」改造学习包

本文件包整理了 **小Sugar助手（`sugar-assistant`）+ SugarAgent 宿主** 改造「IM 主会话任务派发逻辑」的完整设计思路、可复用的提示词/Skill 模板与可直接 `git apply` 的双端补丁，供其他电脑上同类 IM 助手插件（及开发者 / AI Coding Agent）快速学习并按步骤移植。

---

## 一、核心目标与分层架构

我们要达成的目标有 3 条：
1. **IM 主会话保持清爽、快速响应**：主会话只做聊天答复、调用**本助手插件工具**与**只读工具**；凡涉及写文件、改代码、跑命令、外部写操作等，一律交给子代理完成。
2. **按任务类型分类复用子代理**：按类别用 `description` 标记，同类追问优先 `resume` / `steer` 复用，避免重复起新子代理。
3. **固定后台执行 + 按当轮身份严格约束**：IM 场景统一 `run_in_background=true`（不阻塞主会话收插话与并发消息）；可写身份默认用 `generalPurpose`，大群只读身份（`group`）自动降级为只读 `explore`，且群内多人共享会话时互相隔离。

```text
IM 消息入站 (feishu / wechat / qq / 你的通道)
   │
   ▼
[第 1 层：插件软引导]
   ├── 常驻 System Prompt（4 条精简规则，保上下文清爽）
   └── 按需 Skill（SKILL.md 第六节，含分类复用/交接要素/验收交付细则）
   │
   ▼
[第 2 层：宿主执行层写工具拦截（保 KV 缓存，不裁工具列表）]
   ├── 命中 IM 主会话 (not is_subagent) 且可写身份 (tools >= 3)
   ├── 放行：只读工具 + task + 本插件已注册 MCP 工具 + 只读声明 MCP + 主会话专属工具
   └── 拦截：所有写工具 → 返回 rule_id="im.main_session.delegate_to_subagent"
            + 原样透传 llm_guidance（明确引导调 task(generalPurpose, background=true)）
   │
   ▼
[第 3 层：task 入口按身份约束 + 共享会话隔离]
   ├── stranger (tools=1)        → 禁止调用 task
   ├── group    (tools=2, 只读)  → 允许 task，新建强制降级 explore，禁止复用可写子代理
   ├── private/whitelist/owner   → IM 主会话强制 run_in_background=true + generalPurpose
   ├── 共享会话按 (level, channel, subject) 隔离 status/collect/resume/steer/interrupt/worktree
   └── 子代理运行时挂 is_subagent=True → 子代理内部正常放行写工具
   │
   ▼
[第 4 层：后台完成唤醒防提权]
   ├── 子代理完成时记录创建者 actor 快照（level/subject/channel/label）
   ├── 唤醒通知按 (level, channel, subject) 分批触发，绝不混批、不回落 owner
   └── 仅允许真实 @runtime/subagents 主体 + 合法 batch 唤醒低权限 session.continue
```

---

## 二、关键设计决策（为什么这样做）

### 1. 为什么用「执行层拦截」而不是「裁剪主会话工具清单」？
- **保 KV 缓存**：同一会话既可能从桌面端 WebUI 访问，也可能从 IM 不同身份访问；动态增删 tool schema 会导致前缀缓存频繁失效。
- **按轮切换零漂移**：执行层按当轮 `turn_actor` 实时判定，桌面端（`channel=""`）与子代理（`is_subagent=True`）原样直通，无需维护两套工具定义。
- **可行动的拒绝引导**：通过 `app/agent_loop.py::_blocked_tool_result()` 优先透传 `identity_denial["llm_guidance"]`，明确告知模型“工具本身未被禁用，子代理可用，请立即改用 `task(...)`”，而不是笼统回“权限档位不足”。

### 2. 为什么 MCP 工具归属必须查运行时注册表，而不能只看名字前缀？
- 最初若仅按工具名前缀（如 `mcp_sugar-assistant_*`）放行，项目级 `MCP_SERVERS_JSON` 可以伪造同名 server 别名来绕过写拦截。
- 正确做法（见 `app/agent_mcp.py`）：加载插件 MCP 时用 `_PluginServerConfig` 携带受信任的 `plugin_id`，启动后挂到 `srv._registered_plugin_id`，`get_tool_plugin_id()` 只认运行时注册归属，彻底防伪造。

### 3. 为什么主会话专属工具（`GENERAL_TOOLS_EXCLUDE`）必须在主会话白名单里？
- 子代理启动时会被剥离 `context_manage` / `update_todo` / `ask_user` / `reload_plugin` / `request_restart`；如果主会话也把它们拦掉，就会造成“主会话不让调、子代理也没有”的死锁。
- 因此将它们纳入 `IM_MAIN_SESSION_DIRECT_TOOLS`（其中 `reload_plugin` / `request_restart` 仍继续受 `TRUSTED_ONLY_TOOLS` 限制，仅 `owner`/`whitelist` 可用）。

---

## 三、身份 × 场景行为矩阵

| 当轮身份（`tools` 轴） | 所在位置 | 写工具（`write_file`/`run_shell` 等） | 本插件 MCP / 只读工具 | `task(start)` | `task(resume/steer/interrupt/collect)` |
|---|---|---|---|---|---|
| `owner` / `whitelist` / `private` (3~4) | IM 主会话 | **执行层拦截**，返回委派引导 | 放行 | 强制 `generalPurpose` + `run_in_background=true` | 仅可操作同 `(level, channel, subject)` 创建的子代理 |
| `owner` / `whitelist` / `private` (3~4) | IM 子代理 | **放行**（`is_subagent=True`） | 放行 | 放行 | 按子代理权限正常执行 |
| `owner` (4) | 桌面 WebUI | **放行**（不受 IM 策略影响） | 放行 | 原样放行 | 原样放行 |
| `group` (2, 只读) | IM 主会话 | 身份层只读拒绝 | 放行只读 / 声明 `effect="read"` 的 MCP | **放行并自动降级为 `explore`** + 后台 | 仅可操作自己创建的只读 `explore` 子代理，严禁触碰他人或可写子代理 |
| `stranger` (1, 无工具) | IM 主会话 | 拒绝 | 拒绝 | **拒绝** | **拒绝** |

---

## 四、给其他同类助手插件的 5 步迁移清单

如果你要在另一台电脑上给类似助手插件（假设插件 ID 为 `my-assistant`，通道名为 `dingtalk` / `wecom` / `slack`）复刻这套改造：

### Step 1：配置宿主白名单识别你的插件与通道
参照 `app/session_permissions.py`：
1. 把你的插件 ID 加进 `IM_DELEGATE_PLUGIN_PREFIXES`（如 `("sugar-assistant", "my-assistant")`），这样你的插件在 `plugin.json` 注册的 MCP 工具会自动在主会话放行。
2. 把你的通道名加进 `IM_DELEGATE_CHANNELS`（如 `('feishu', 'wechat', 'qq', 'dingtalk')`）。
3. 把 `im_main_session_delegation_guidance()` 中的插件显示名称改成你的助手名（模板见 `templates/interception_guidance_template.md`）。

### Step 2：落盘宿主 8 个核心文件改动
可直接应用 `patches/host_im_task_delegation_source.patch`（或含测试的 `_full.patch`），或对照逐文件移植：
1. `app/agent_mcp.py`：`_PluginServerConfig` + `srv._registered_plugin_id` + `get_tool_plugin_id()`
2. `app/session_permissions.py`：`READ_TOOLS` 加入 `"task"`、`is_subagent`、`subagent_actor_snapshot` / `same_subagent_actor`、`is_im_delegate_channel`、`im_main_session_tool_allowed`、`im_main_session_delegation_guidance`
3. `app/security/runtime.py`：`_identity_tool_decision` 中新增 IM 主会话写拦截（`im.main_session.delegate_to_subagent`）
4. `app/agent_loop.py`：`_blocked_tool_result` 透传 `llm_guidance`；`astream_events_continuation` / `_react_node_once` 支持按 `subagent_batch` 分批 claim
5. `app/agent_harness.py`：创建子代理时持久化 `subagent_actor`；pending result 查询/消费/claim/清理与 `list_subagents` 严格按 `same_subagent_actor` 隔离
6. `app/agent_subagent.py`：`_run_owned` 挂 `is_subagent=True`；`_enforce_subagent_turn_policy` + `_check_subagent_reuse_identity` + `_run_best_of_n` 保留 `parent_actor`
7. `app/agent_subagent_notifications.py`：`_batches` 按 `(level, channel, subject)` 分组唤醒，透传 `_subagent_actor` 与 `_subagent_batch`
8. `app/session_control/service.py`：`_actor_fields` 保留 `runtime` 原始 `_channel` / `_label`；`_enforce_actor_control` 仅对合法 `@runtime/subagents` 批唤醒放行低权限 `session.continue`

### Step 3：改造你的插件提示词与 Skill（软约束两层配合）
参照 `patches/plugin_sugar_assistant_delegation_source.patch` 与 `templates/`：
1. **常驻提示词（短）**：复制 `templates/system_prompt_delegation_snippet.md` 到插件的 `runtime.py`（仅对私聊/群聊注入）和默认人设 `DEFAULT_PERSONA`；若线上已有持久化的 `persona.json`，记得同步其顶层 `prompt` 摘要。
2. **详细细则（按需）**：复制 `templates/skill_delegation_section.md` 到插件的 `skills/<your-plugin>/SKILL.md`，并更新 frontmatter `description`。
3. **单测回归**：参照 `tests/test_quick_ack.py` 加上提示词关键字断言，防后续改人设时误删关键规则。

### Step 4：必检配套 —— 后台子代理审批透传（强烈建议同步检查！）
一旦强制 `run_in_background=true`，主会话发完简短开场白就会结束实时 `EventRelay`，后台子代理稍后触发审批极易因未推到 IM 而卡死。请务必确认你的插件同时具备：
- 宿主已应用配套补丁 `patch_20261226_subagent_approval_forwarding`（`session_event_bus` 覆盖 `tool_approval_required` + `agent_subagent` 为子代理审批打 `source="subagent"` / `"desktop"`）；
- 插件的后台事件监听对 `_subagent_forward=True` 且非桌面端来源的审批事件放行投递；
- 审批卡片回复时写回 `host_session_id`（子会话 ID），审批终结事件按 `session_id` 或 `host_session_id` 关闭待答卡片。
> 本包的宿主补丁已与 `patch_20261226_subagent_approval_forwarding` 验证过**双向正交无冲突叠加**（先打哪个都 `git apply --check` 通过）。

### Step 5：验证 6 个必测场景
1. IM 主会话可写身份：只读 / 本插件 MCP / `task` 放行；写工具与第三方写 MCP 被拦并返回引导原文；项目 `MCP_SERVERS_JSON` 伪造同名 alias 被拒。
2. IM 子代理（`is_subagent=True`）可写身份正常执行写工具；桌面 WebUI 主会话不受影响。
3. `group` 只读身份调 `task` 自动降级 `explore` + 后台；`stranger` 禁止调 `task`。
4. 共享群会话里，成员 B 不能 `status`/`collect`/`resume`/`steer`/`interrupt`/`switch_model`/`worktree` 成员 A 的子代理，也不能清掉成员 A 的 pending 结果。
5. 后台子代理完成唤醒主会话时，保留原始 `level` / `channel` / `subject`（不会静默提权成 `owner`），不同成员结果分批唤醒不串号。
6. 插件系统提示词同时包含精简委派 4 条规则，且不包含 `run_in_background=false`。

---

## 五、文件清单与 SHA-256

| 文件 | 字节 | sha256 |
|---|---:|---|
| `patches/plugin_sugar_assistant_delegation_source.patch` | 9444 | `8021ce6113faf76b17ec1d94dddc19132c7bbabd42585f393a3017bda4f2bc41` |
| `patches/plugin_sugar_assistant_delegation_full.patch` | 10695 | `b8abcb120e9fb245d1e0c539d326efa91b10b81bfa304bf009a8ef543422b3ab` |
| `patches/host_im_task_delegation_source.patch` | 65064 | `af5c61c7beb1bb9cfaebe3fd9cc3f9f10ee81b53728d064283544acf5c55cc70` |
| `patches/host_im_task_delegation_full.patch` | 93295 | `48d23d90501d714a072e407e2450e04db0184c7123fcb9db0e3f8a62f3a921fb` |

其他文件：
- `README.md`：本学习与迁移指南
- `templates/system_prompt_delegation_snippet.md`：常驻系统提示词精简模板
- `templates/skill_delegation_section.md`：`SKILL.md` 详版调度细则模板
- `templates/interception_guidance_template.md`：宿主写工具拦截引导文案模板
- `numstat.txt`：逐文件增删统计
- `SHA256SUMS.txt`：校验和清单

---

## 六、补丁应用命令与重放核验记录

### 宿主补丁（在 `SUGAR-AGENT` 根目录执行，基线 `0e806e7`）
```bash
# 仅源码
git apply --check patches/host_im_task_delegation_source.patch
git apply         patches/host_im_task_delegation_source.patch

# 或完整版（含 tests/test_im_subagent_policy.py 及受 actor 隔离影响的 4 个既有单测）
git apply --check patches/host_im_task_delegation_full.patch
git apply         patches/host_im_task_delegation_full.patch
```
应用后需**重启 SugarAgent 后端**生效。

### 插件补丁（参考小Sugar改动；在 `plugins/sugar-assistant` 执行，基线 `49b3de0`，已合入 `64368b1`）
```bash
git apply --check patches/plugin_sugar_assistant_delegation_source.patch
git apply         patches/plugin_sugar_assistant_delegation_source.patch
```
> 若目标目录不是 git 仓库，先在该目录执行 `git init -q && git add -A && git -c user.email=a@b -c user.name=t commit -qm base` 再 `git apply`；如遇 CRLF 差异加 `--ignore-whitespace`。

### 生成时实测重放结果
- 宿主干净 worktree（`0e806e7`）：
  - `host_im_task_delegation_source.patch` 与 `host_subagent_approval_forwarding_source.patch` 双向叠加均 `git apply --check` 通过；
  - `host_im_task_delegation_full.patch` 重放后运行 `pytest tests/test_im_subagent_policy.py tests/test_session_permissions.py tests/test_subagent_notifications.py tests/test_subagent_optimizations.py` 全部通过。
- 插件干净 worktree（`49b3de0`）：
  - `plugin_sugar_assistant_delegation_full.patch` 重放后运行 `pytest tests/test_quick_ack.py` 全部通过。
