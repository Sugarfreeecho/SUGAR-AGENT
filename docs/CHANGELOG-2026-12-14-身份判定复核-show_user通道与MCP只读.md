# 身份判定复核：show_user 通道承载与 MCP 只读工具

日期：2026-12-14
涉及：`app/session_permissions.py`、`app/security/runtime.py`、`tests/test_session_permissions.py`

## 1. 报告核对

| # | 报告结论 | 本仓库实况 |
|---|---|---|
| 1 | `show_user` 不在 `READ_TOOLS`、所有身份可调 | **半真**：`show_user` 本来就在 `READ_TOOLS`（第 50 行），private(group 以上) 确实可调；真正的问题是**通道没有承载**，不是权限集合漏加 |
| 2 | `Get-Item … \| Format-Table` 判成 `policy_change` | **已修**（2026-12-11 批次）：按控制符分段、逐段判定，实测 `tamper_match == ""` |
| 3 | `CONTROL_PLANE_PREFIXES` 整组拦掉 `huawei_login_status` | **不成立**：全仓没有 `CONTROL_PLANE_TOOLS/PREFIXES/TOOL_NAMES`，该文件历史（`git log -S`）也没有；仓库没有 `huawei_login_status`，报告引用的拒绝文案同样搜不到。private 档 tools=3 且生产路径不传 `allow` → `["*"]`，不会被名字规则拦 |

缺陷 3 的**同源问题**真实存在，但触发身份是 group：MCP 工具给模型的名字是 `mcp_<server>_<tool>`（`agent_mcp._safe_function_key`），而 group 档只放行 `READ_TOOLS` 里的裸名 → 群聊里所有 MCP 工具（含只读登录态）整组被拒。

## 2. 修复

### 2.1 show_user 需要界面承载

`user_presentations.invoke_show_user` 只把事件写进会话事件流并 `publish`，发布异常只记日志，任何情况下都返回 `display_requested`；`plugins/sugar-assistant`、`plugins/feishu-transport` 全文没有 `show_user` 处理，WeLink 桥不在本仓库。于是桥接会话里 agent 以为已交付，用户却打不开。

改动：`security.runtime._identity_tool_decision` 在身份判定前先看通道。当 `tool_name == "show_user"`、`turn_actor.channel` 非空且不在 `session_permissions.SHOW_USER_CHANNELS`（当前为空 = 只有本机入口有承载）时返回：

```
rule_id: identity.channel_unsupported
reason: 工具 show_user 在当前通道（welink）没有展示承载，展示请求不会到达用户。
        改用回复正文交付：写出本地绝对路径或 Markdown 链接，桥接会自动上传并给出分享链接。
```

这是**通道属性**，与身份无关：机主经桥接也拿不到展示。以后某条通道真的支持渲染时，把名字加进 `SHOW_USER_CHANNELS` 即可。

### 2.2 group 档按 MCP 声明的 effect 放行只读工具

`tool_decision` 在 2 档（group）增加一条：名字以 `mcp_` 开头且 `get_tool_contract(name)["effect"] == "read"` → 放行；未声明、声明为写入、导入失败一律保持拒绝（fail closed）。MCP 契约本来就有 `effect` 字段（`_tool_contract_from_config`，别名 `readonly`/`read_only` 归一为 `read`），不需要新配置。

不放宽的地方：`run_shell`、`write_file` 等仍按 `READ_TOOLS` 判定；stranger（1 档）仍全拒；owner/whitelist/private（3-4 档不受名名单限制）行为不变。

## 3. 测试

新增 4 条用例（`tests/test_session_permissions.py`）：

- 桥接通道（welink/private）调 `show_user` → DENY，规则 `identity.channel_unsupported`，文案含「回复正文」；
- 机主经 feishu 调 `show_user` → 同样 DENY（证明与身份无关）；
- 本机会话（无 channel）→ 原样放行；
- group 档：`effect: read` 的 MCP 工具放行；`workspace_write`、未声明、stranger 全部拒绝；`run_shell` 仍拒。

| 套件 | 结果 |
|---|---|
| `tests/test_session_permissions.py` | 66 passed |
| `test_show_user` + `test_workspace_path_scan` | 99 passed（短 basetemp；默认 TempOutput 前缀过长会 WinError 206） |
| `test_security_core` + `test_local_access_and_actor` + `test_session_visibility` + `test_plugin_hot_reload` | 152 passed, 1 skipped, 1 failed（既有 D 盘环境问题，见下） |

既有失败：`test_delete_of_system_tree_stays_forced`——`_PROTECTED_DELETE_TREES` 写死 `c:\windows`，tmp 落在 D 盘时 `D:\Windows\…` 不匹配，与本次改动无关。

## 4. 已知边界

- 子代理会话的 `session_id` 没有登记 turn actor，默认按 owner/无通道处理；子代理在桥接会话里调 `show_user` 仍会放行，需要按父子会话映射再收紧。
- `SHOW_USER_CHANNELS` 为空是**当前事实**，不是永久策略：接入会渲染 show_user 的桥（如飞书卡片）时需显式登记。
- 只读 MCP 工具依赖各 MCP 配置声明 `effect: read`；没声明的服务器在群里仍会被拒，属于预期（fail closed）。
- 三处改动都是模块级 import，需重启 backend 生效；`reload_plugin` 不覆盖 `app/`。
