# OS 沙箱强制隔离与 fail-closed（2026-12-26）

## 1. 目标

把系统级隔离从「只拦网络的可选增强」提升为**文件系统 + 网络的统一 OS 沙箱**，并为非机主身份默认禁止降级。

## 2. 开关语义

| 变量 | 默认 | 行为 |
|---|---|---|
| `EGRESS_HELPER_ENABLED` | `1` | 设为 `0` 时仅当不允许降级时仍拒绝需要隔离的命令；允许降级时退回应用层策略并写 `degraded` 审计 |
| `SANDBOX_FAIL_CLOSED` | `0` | `1` 时所有受限命令（含 `whitelist` 在完全访问模式下）都要求系统沙箱可用且具备所需能力，否则 `PermissionError`（fail-closed）；`owner` 完全访问不受影响 |
| `SANDBOX_FAIL_CLOSED_REMOTE` | `1` | 对非受信任远端身份（`private` / `group` / `stranger`）强制要求沙箱，即使全局权限模式为完全访问；`owner` 与 `whitelist` 在 `SANDBOX_FAIL_CLOSED=0` 时沿用完全访问豁免 |

- `shell_has_full_access(mode, session_id)`：`owner` 在全局 `full_access` 下始终豁免；`whitelist` 在默认 `SANDBOX_FAIL_CLOSED=0` 时沿用 `full_access` 豁免（显式开启 `SANDBOX_FAIL_CLOSED=1` 时强制进沙箱）；`private` 及以下远端 Shell 即使全局为 `full_access` 也走沙箱（`run_shell` 环境、`agent_tools` 子进程环境、PTY 限制共用该判定）。
- 每次启动按 `required_capabilities` 校验：`filesystem-grants` +（`deny-network` 或 `network-in-sandbox`），Windows 另需 `scoped-filesystem`。POSIX helper 启动前复核能力，避免 health 缓存过期。

## 3. 文件系统授权模型

- 授权来源：`_filesystem_grants()` 只取当轮身份目录轴（`_writable_roots` / `_readable_roots`）、已授权外部目录、一次性目录授权与所属 scratch；**不**把进程 cwd 或 `TEMP` 当作授权。目录轴 `< 3`（`private` / `group` / `stranger`）按应用策略的窄根并开启 `strict_read`（禁读用户主目录）；目录轴 `>= 3`（`owner` / `whitelist`）关闭 `strict_read`，敏感路径仍由 `deny_read_dirs` 拦截。
- 只读命令分析：`security/shell_ast.py is_readonly_shell_command` 仅在只读命令时追加应用层可读根。
- 受保护路径：`sandbox_protected_paths()` 覆盖 `app/security`、`app/.env`、安全状态目录、`SESSIONS_DIR`、`~/.ssh`、`~/.aws`、`~/.azure`、`~/.gnupg`、`~/.config/gh`，并在 macOS 上额外覆盖 `~/Library/Keychains`、`~/Library/Cookies`、`~/Library/Application Support/Google/Chrome`；`deny_read_dirs` 随票据下发，工作区落在保护目录内直接拒绝。Windows/Linux 对受保护子树做授权拆分，避免继承授权覆盖保护目录。
- `strict_read` 沙箱下的 POSIX `run_shell` 自动省略 bash 登录标志 `-l`（改用 `bash -c`），避免启动时读 `~/.profile` 产生 `Operation not permitted` 噪声。
- 路径规范化统一复用 `path_kernel.dedupe_paths / prune_covered_paths / is_within`。

## 4. 平台后端

| 平台 | 隔离方式 | 说明 |
|---|---|---|
| Windows | AppContainer | 以 `per-session-sid` 为每会话维护 profile（`cleanup-profile` 在会话删除或退出时回收）；票据签名携带 `filesystem`（write/read/runtime/scratch/deny_read/strict_read/workspace），安装器 `-InstallAcl` 与启动时共用同一能力推导；网络命令也在 AppContainer 中运行，只有批准的票据才附加网络能力 |
| Linux | Landlock + `unshare` 网络命名空间 | Landlock 只授予授权根，受保护子树拆分；继承已捕获的 stdout/stderr fd |
| macOS | Seatbelt（`sandbox-exec` 风格 profile） | 生成 deny-default profile，支持写/读根与网络放行，拒绝控制字符、转义引号 |

- PTY：`terminal_open` / `terminal_send` 无法携带单条命令票据，在需要隔离（`!shell_has_full_access` 且 helper 启用或 fail-closed）时拒绝并提示使用 `run_shell`。
- `workspace_paths.py --sandbox` 输出 `deny_read_dirs`，供 Windows ACL 安装与外部脚本复用。

## 5. 相关文件

`app/security/egress_guard.py`、`app/native/sugaragent-egress-helper.py`、`app/native/windows/SugarAgentEgressHelper.cs`、`app/workspace_paths.py`、`app/agent_tools.py`、`app/webui.py`、`app/.env.example`、`plugins/execution-tools/host.py`、`scripts/build_egress_helper_windows.ps1`、`docs/egress_helper_protocol.md`。
