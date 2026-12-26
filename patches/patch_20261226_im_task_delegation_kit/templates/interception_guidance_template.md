# 宿主执行层写工具拦截引导文案模板

> 当 IM 主会话在可写身份下尝试直接调用写工具（如 `write_file`、`edit_file`、`run_shell` 或第三方写 MCP）时，宿主**不裁剪工具清单（保 KV 缓存）**，而是在执行层返回 `DecisionOutcome.DENY` 并通过 `identity_denial["llm_guidance"]` 原样把下面这段引导返回给模型。

## 参考文案（`app/session_permissions.py::im_main_session_delegation_guidance`）

```text
IM 主会话仅直接执行只读工具与<插件名>插件工具，`{tool_name}` 属于写工具/副作用操作，未在主会话直接执行（工具本身未被禁用，子代理可正常使用）。请立即改用 `task` 工具委派给后台子代理完成：固定使用 `subagent_type="generalPurpose"` 与 `run_in_background=true`；按任务类型归类并填好 `description`，若已有同类子代理优先用 `action="resume"`/`"steer"` 复用（可先用 `action="status"` 查看），无同类再 `action="start"`，并在 `prompt` 中一次性写清目标、路径、约束、验收标准及附件。
```

## 文案设计的 4 条硬原则

1. **严禁暗示工具“永久不可用”或“权限不足”**：必须明确写清“工具本身未被禁用，子代理可正常使用”，否则该拒绝记录留在上下文中会让后续桌面端轮次或子代理规划产生误判。
2. **给出立即可执行的下一步工具调用参数**：直接点名 `task`、`subagent_type="generalPurpose"`、`run_in_background=true`、`action="status"/"resume"/"steer"/"start"`，让模型在同一轮 ReAct 中无需摸索即可无缝改道派单。
3. **穿透宿主通用拒绝覆写层**：在 `app/agent_loop.py::_blocked_tool_result()` 中优先读取 `identity_denial.get("llm_guidance")`，避免被默认的「本轮身份为 X，权限档位不足」中性文案覆盖掉。
4. **仅作用于 IM 主会话（`not is_subagent`）**：子代理启动时必须调用 `set_turn_actor(child_id, ..., is_subagent=True)`，桌面端 WebUI（`channel=""`）不命中 `is_im_delegate_channel`，两边写工具均不受拦截。
