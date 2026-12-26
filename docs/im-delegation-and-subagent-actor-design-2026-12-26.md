# IM 主会话任务委派与子代理身份隔离（含审批透传）

日期：2026-12-26
设计稿：`SPEC.md` §12.5 / §14、`docs/im-delegation-and-subagent-actor-design-2026-12-26.md`

## 1. 问题背景

- IM（飞书 / QQ / 微信 / `sugar-assistant:*`）主会话此前拥有与桌面相同的写工具集合，导致长任务阻塞主会话、工具往返污染对话；且共享群会话里不同发送者（subject 相同、sender 不同）会互相复用、唤醒子代理。
- 后台子代理的 `tool_approval_required` 事件此前不会转发到父会话，且未标 `source`，插件侧在无活跃 relay 时会拦截，审批卡无法送达 IM。
- `group` 只读身份不能调用 `task`，且白名单身份在共享会话中缺少身份隔离。
- 宿主 MCP 工具没有记录所属插件，无法判断某工具是否属于 `sugar-assistant`。

## 2. 改动分层

### 第 1 层：执行层拦截（保持工具清单 / KV 缓存）

- `session_permissions.py`：`READ_TOOLS` 加入 `task`；新增 `IM_DELEGATE_CHANNELS = {feishu, wechat, qq}`、`IM_DELEGATE_PLUGIN_PREFIXES = ("sugar-assistant",)`、`IM_MAIN_SESSION_DIRECT_TOOLS = READ_TOOLS ∪ {list_dir, activate_skill, context_manage, update_todo, reload_plugin, request_restart}`。
- `im_main_session_tool_allowed(tool_name)`：允许只读工具、主会话专属工具、小Sugar助手插件 MCP 工具（需 `agent_mcp.get_tool_plugin_id` 返回 `sugar-assistant`）以及声明 `effect=read` 的 MCP 工具。
- `im_main_session_delegation_guidance(tool_name)`：固定引导用 `task` + `subagent_type="generalPurpose"` + `run_in_background=true`，按任务类型填 `description`，优先 `resume` / `steer` 复用已有子代理。
- `security/runtime.py::_identity_tool_decision`：仅对非子代理的 IM 主会话且 `tools >= 3` 拦截未放行工具，返回 DENY，规则 `im.main_session.delegate_to_subagent`，把引导文案放在 `identity_denial.llm_guidance`。
- `agent_loop.py::_blocked_tool_result`：若 `identity_denial.llm_guidance` 存在则原样透传给模型（不再被“权限档位不足”泛化覆盖）。
- `agent_mcp.py`：新增 `_PluginServerConfig` 携带 `plugin_id`（不进入服务器/项目 JSON），注册时写入 `_registered_plugin_id`，新增 `get_tool_plugin_id()`；配置签名加入 `owner`，避免项目覆盖伪装插件工具。

### 第 2 层：task 入口规范化与只读降级

- `agent_subagent.py::_enforce_subagent_turn_policy`：
  - `tools <= 1`（stranger）：禁止调用 `task`。
  - `tools == 2`（group 只读）：允许 `task`，新建时强制 `explore`，不修改已有可写子代理；best-of-n 也走单子代理规范链路。
  - IM 主会话可写身份：新建统一 `generalPurpose`，并强制 `run_in_background=true`；自动调整会在结果末尾附加 `[策略说明]`。
- 写工具在子代理内部不受拦截（子代理 actor 标 `is_subagent=True` 或会话元数据 `is_subagent=True`）。
- `_subagent_access_error` / `_check_subagent_reuse_identity`：status / collect / resume / steer / interrupt / switch_model 等操作校验创建者与运行中身份，一致才允许；旧数据仅在 owner 下按兼容处理。

### 第 3 层：身份快照与共享会话隔离

- `session_permissions.py`：
  - `actor_key` 增加 `sender`；`set_turn_actor` / `get_turn_actor` 增加 `sender` 与 `is_subagent`。
  - `subagent_actor_snapshot` 只接受合法 `level` 的显式身份；`turn_identity` 返回 `(level, channel, subject, sender)`；`same_subagent_actor` 严格比较。
- `session_control/service.py`：
  - `_subagent_wakeup(principal, params)`：只有 `host:@runtime/subagents` 源、`kind=runtime`、`scope=sessions`、单会话绑定、`_subagent_actor`、非空 `_subagent_batch`、`_source_lifecycle`、`_require_pending_subagents`、`_continuation_source="subagent-results"` 全部满足时才接受。
  - `_apply_turn_actor` 移到 `_run` 中取得 reservation 之后执行，避免排队操作覆盖仍在运行的轮次身份；continuation 时透传 `_subagent_actor` 与 `subagent_batch`。
  - `_enforce_actor_control` 对已校验的唤醒放行 `session.continue` 控制面；仍保留能力、来源、scope 检查。
- `agent_harness.py`：
  - `_actionable_pending_subagent_rows(session_id, prepare=...)` 统一实现：过滤 `pending`、`subagent_actor_snapshot` 合法、排除前轮 `run_id` 的迟到结果；`prepare=True` 可跨身份重新锚定当前 final；`claim_pending_subagent_notifications(..., result_ids=...)` 与 discard 按 actor 限定。
  - 会话创建 / 续接记录 `subagent_actor`；`list_subagents_flat` 支持 `visible` 过滤；删除会话时清理沙箱 profile（见沙箱提交）。
- `agent_loop.py`：continuation 接受 `subagent_batch`，claim 只领取本批 `result_ids`。

### 第 4 层：按身份分批唤醒

- `agent_subagent_notifications.py`：`_batches(rows)` 按 `turn_identity` 分组；`_next_batch` 跳过已完成/失败的批次；`before` 钩子校验 `_subagent_batch` 与 `_subagent_actor` 仍存在且属于同一 actor；`continue_params` 携带 `_subagent_actor`、`_subagent_batch`、`_continuation_source="subagent-results"`；失败批次只影响该 actor。
- `agent_subagent_sync.py`：手工子代理运行开始时记录 `_manual_subagent_actor` 并写入 `subagent_actor`，结束时把 `actor` 写入 pending 结果。
- `agent_subagent.py`：创建 / 恢复 / best-of-n 都要求并传递 `parent_actor`。

### 第 5 层：子代理审批事件透传

- `session_event_bus.py`：`publish_session_event` 对 `interaction_*` / `approval_*` / `tool_approval_required` 通过 `publish_to_ancestors` 单次转发。
- `agent_subagent.py::_execute_subagent_run`：`prepare_child_event` 为 `approval_*` / `tool_approval_required` 事件补齐 `source`：父会话通道为 `desktop` / `webui` / `remote` 时标同值，否则标 `subagent`（IM 桥接侧按此推送）；不覆盖已有 `source`。`publish_child_event` 只在子会话总线发布，由总线负责向上转发一次。
- 插件侧的对应改动在 `sugar-assistant` 仓库（`runtime.py` 放行 `_subagent_forward` 的审批请求、`close_approval` 匹配 `host_session_id`），宿主侧不重复实现。

## 3. 测试

- 新增 `tests/test_im_subagent_policy.py`（9 个用例）：IM 主会话允许/拦截矩阵、MCP 插件来源校验、子代理内写工具可执行、只读降级、IM 后台规范化、共享父会话按创建者隔离、best-of-n 身份保留、运行时唤醒身份透传、子代理审批转发。
- 更新 `tests/test_subagent_notifications.py`（按 actor 唤醒、sender 隔离、未知结果不唤醒）、`test_permission_unification.py`、`test_agent_harness_reconcile.py`、`test_agent_subagent_runtime_v2.py`、`test_subagent_optimizations.py`。
