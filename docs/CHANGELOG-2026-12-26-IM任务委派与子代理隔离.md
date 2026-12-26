# IM 主会话任务委派、子代理身份隔离与审批透传（1.5.9，2026-12-26）

设计稿：`docs/im-delegation-and-subagent-actor-design-2026-12-26.md`、`SPEC.md` §12.5 / §14

## 变更

### IM 主会话执行层拦截

- `app/session_permissions.py`：`READ_TOOLS` 加入 `task`；新增 IM 委派通道/插件判定（`feishu` / `wechat` / `qq` / `sugar-assistant*`）、主会话直通工具集合、`im_main_session_tool_allowed()` 与 `im_main_session_delegation_guidance()`。
- `app/security/runtime.py`：非子代理的 IM 主会话（`tools >= 3`）执行写工具时返回 DENY（规则 `im.main_session.delegate_to_subagent`），引导改用 `task` + `generalPurpose` + `run_in_background=true`；不裁剪工具列表以保 KV 缓存。
- `app/agent_loop.py`：`_blocked_tool_result()` 透传 `identity_denial.llm_guidance`；continuation 支持 `subagent_batch`，claim 只领取本批结果。
- `app/agent_mcp.py`：记录 MCP 工具的所属插件 `get_tool_plugin_id()`（`_PluginServerConfig` 隔离来源信息），配置签名加入 `owner`；小Sugar插件工具按插件归属放行，项目覆盖无法伪装。

### task 入口规范化与身份隔离

- `app/agent_subagent.py`：
  - `_enforce_subagent_turn_policy()`：stranger 禁 `task`；`tools == 2` 新建降级 `explore`、不复用可写子代理；IM 主会话可写身份统一 `generalPurpose` + 后台执行，并在结果后附 `[策略说明]`。
  - `_subagent_access_error()` / `_check_subagent_reuse_identity()`：status / collect / resume / steer / interrupt / switch_model 等操作校验创建者与运行中身份。
  - 创建/恢复/best-of-n 均要求并传递 `parent_actor`，写入子会话元数据 `subagent_actor` 与 pending 结果 `actor`；`visible` 过滤状态列表。
- `app/session_permissions.py`：`actor_key` 加入 `sender`；`set_turn_actor` / `get_turn_actor` 记录 `sender`、`is_subagent`；新增 `subagent_actor_snapshot` / `turn_identity` / `same_subagent_actor`。
- `app/agent_harness.py`：`_actionable_pending_subagent_rows(prepare=...)` 统一 pending 过滤、同身份范围与跨轮重新锚定；claim/discard 按 actor 与 `result_ids` 限定；`list_subagents_flat(visible=...)`；创建/续接持久化 `subagent_actor`。
- `app/session_control/service.py`：`_subagent_wakeup()` 严格校验 `host:@runtime/subagents` 来源、单会话 scope、`_subagent_actor`、非空 `_subagent_batch` 与 lifecycle 标志；`_apply_turn_actor` 延后到取得 reservation 的 `_run` 中执行，避免排队操作覆盖运行中身份；continuation 传递唤醒批次。
- `app/agent_subagent_notifications.py`：按 actor 身份分批（`_batches` / `_next_batch`），`before` 校验批次与 actor 仍一致，失败批次只影响对应 actor，`stable_key` 与 continue 参数携带 `_subagent_actor` / `_subagent_batch`。
- `app/agent_subagent_sync.py`：手工子代理记录并在结束时传递 `actor`。
- `app/security/runtime.py` + tests：身份拒绝附带 `llm_guidance`。

### 子代理审批透传

- `app/session_event_bus.py`：`publish_session_event()` 向上转发 `tool_approval_required`（此前只转发 `interaction_*` / `approval_*`）。
- `app/agent_subagent.py`：`prepare_child_event()` 为 `approval_requested` / `tool_approval_required` / `approval_resolved` / `approval_cancelled` / `approval_expired` 补齐 `source`（父通道为 `desktop` / `webui` / `remote` 时标同值，否则标 `subagent`）；不覆盖已有 `source`，由总线单次转发。
- 插件侧改动（`sugar-assistant` 仓库 `runtime.py`、测试）已在远端 `8f12a32` 合入，宿主不再重复处理。

### 补丁归档与测试

- 补丁包：`patches/patch_20261226_im_task_delegation_kit/`（10 文件）与 `patches/patch_20261226_subagent_approval_forwarding/`（8 文件），索引更新于 `patches/README.md`。
- 新增 `tests/test_im_subagent_policy.py`（9 用例）；更新 `test_subagent_notifications.py`、`test_subagent_optimizations.py`、`test_permission_unification.py`、`test_agent_harness_reconcile.py`、`test_agent_subagent_runtime_v2.py`、`test_session_workspace_paths.py`。
- 定向 pytest（与沙箱提交一并运行）：236 passed / 1 skipped；既有失败 1 个：`tests/test_agent_extensions_integration.py::test_agent_loop_wires_hooks_before_safety_approval_and_across_lifecycles`（断言字符串 `hook_approval_spec or _tool_ui_approval_spec` 在此前提交 `4cfa15b` 已不存在，非本批引入，未改动）。
