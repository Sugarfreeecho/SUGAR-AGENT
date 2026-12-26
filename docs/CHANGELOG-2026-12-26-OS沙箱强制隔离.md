# OS 沙箱强制隔离与 fail-closed（1.5.9，2026-12-26）

设计稿：`docs/os-sandbox-isolation-design-2026-12-26.md`、`docs/egress_helper_protocol.md`（协议文档已同步更新）、`SPEC.md` §12.6

## 变更

- **强制开关**：新增 `SANDBOX_FAIL_CLOSED`（默认 0，所有受限 Shell 禁止降级）与 `SANDBOX_FAIL_CLOSED_REMOTE`（默认 1，非机主身份强制系统隔离）；`shell_has_full_access()` 阻止非机主在全局完全访问模式下绕过沙箱（`run_shell` 子进程环境、`agent_tools`、PTY 限制共用）。环境配置页与 `.env.example` 同步说明。
- **按能力校验**：`prepare_egress_launch()` 每次启动校验 `filesystem-grants` + `deny-network`/`network-in-sandbox`，Windows 需 `scoped-filesystem`；health 缓存过期时 POSIX helper 启动前复核；缺失且 fail-closed 时抛 `PermissionError` 并写审计。
- **文件系统授权**：`_filesystem_grants()` 仅使用身份目录轴可写/可读根、已授权目录、一次性目录与 scratch；拒绝把 cwd/TEMP 当授权；只读 Shell 命令通过 `shell_ast.is_readonly_shell_command` 追加只读根。新增 `sandbox_protected_paths()`（`app/security`、`.env`、安全状态、会话目录、`~/.ssh` 等），下发 `deny_read_dirs`；工作区落在保护目录内直接拒绝；路径处理复用 `path_kernel`。
- **Windows（`SugarAgentEgressHelper.cs`）**：每会话独立 AppContainer profile（`per-session-sid`、`cleanup-profile`），票据携带 `profile_key` / `required_capabilities`；按启动附着目录能力、退出或失败时回收临时 ACL；安装器与运行时共用同一能力推导与受保护路径；会话删除时调用 `cleanup_session_sandbox_profile()`（`agent_harness.py`）。
- **Linux / macOS（`sugaragent-egress-helper.py`）**：新增 Landlock（文件系统）+ `unshare` 网络后端；macOS Seatbelt profile（含引号/控制字符转义）；受保护子树拆分，网络放行命令也携带文件系统授权。
- **PTY**：`plugins/execution-tools/host.py` 在需要隔离时拒绝 `terminal_open` / `terminal_send`，提示改用 `run_shell`。
- **CLI 辅助**：`workspace_paths.py --sandbox` 输出 `deny_read_dirs`；`scripts/build_egress_helper_windows.ps1` 同步新参数与能力校验。
- **文档**：更新 `docs/egress_helper_protocol.md`，新增设计稿，更新 `SPEC.md` §12.6。

## 测试与验证

- 新增 `tests/test_os_sandbox_isolation.py`（14 个用例：fail-closed、远程/机主豁免、按能力校验、whitelist 窄根、Windows AppContainer 跨会话/受保护子树、macOS Seatbelt、Linux Landlock）。
- 扩充 `tests/test_egress_guard_windows_filesystem.py`、`tests/test_egress_guard.py`、`tests/test_plugin_execution_lifecycle.py`、`tests/test_agent_extensions_integration.py`。
- 定向 pytest：`test_os_sandbox_isolation.py` 等 236 passed / 1 skipped（另有 1 个既有失败与本次无关，见 IM 提交说明）。
