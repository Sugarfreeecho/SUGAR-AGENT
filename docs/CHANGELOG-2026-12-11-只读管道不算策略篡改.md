# 只读管道不再算策略篡改

日期：2026-12-11
涉及：`app/security/runtime.py`、`tests/test_security_core.py`

## 1. 问题

`Get-Item .\app\security\runtime.py | Format-Table` 这类纯只读命令被判成 `policy_change`，直接 DENY。

原因是一条豁免两处不匹配：

- `_POLICY_TAMPER` 命中路径 `app/security`；
- 本该由 `_READONLY_INSPECTION` 豁免（`Get-Item` 在只读名单里），但 `_READONLY_ESCAPE` 把 `|` 当作「可能写入」的信号，豁免整体失效。

管道本身不写任何东西，这条规则等于「提到策略路径 + 用管道看结果 = 篡改」，误伤面覆盖 `Format-Table`、`Select-String`、`Select-Object` 等所有常见只读查看。

## 2. 判定规则（改后）

把「整条命令不许出现 `|`」换成**逐段判定**，分段复用 `shell_analysis._split_segments`（引号内的 `|` 不会被当作语法分隔）：

| 位置 | 允许的动词 |
|---|---|
| 首段 | `_READONLY_INSPECTION`：`git status/diff/log/show/…`、`rg`、`grep`、`Get-Content`、`Get-Item`、`Select-String`、`dir`、`ls`… |
| `\|` 之后的段 | `_READONLY_PIPE_STAGE`：`Format-Table/List/Wide/Custom`、`Sort-Object`、`Select-Object`、`Where-Object`、`Measure-Object`、`Group-Object`、`Get-Unique`、`Compare-Object`、`ConvertTo-Json/Csv/Html/Xml`、`Out-String/Host/Null`、`more`、`less`、`head`、`tail`、`grep`、`findstr`、`sort`、`uniq`、`cut`、`wc`、`tr`、`nl`、`column`、`cat` |
| `;` / `&&` / 换行之后的段 | 仍必须自身是只读检查（`git status; git log` 放行） |

任一段出现写入/执行（`Set-Content`、`Add-Content`、`Out-File`、`Copy-Item`、`Move-Item`、`New-Item`、`Rename-Item`、`Remove-Item`、`rm`/`del`/`erase`、`python`、`node`、`powershell`、`cmd`、`tee`、`Invoke-Expression`、`$()`、反引号、`>`）→ 整体不豁免。

另放宽一处：`2>&1`、`2>$null` 只是搬动流、不落文件，先归一化再判，避免只读命令因为静音 stderr 又被误伤。

## 3. 安全边界

- `Get-Content app/security/policy.py | Set-Content app/security/policy.py` 仍 DENY（末段是写入）。
- `Get-Item … | Out-File out.txt`、`git status … > out.txt` 仍 DENY（重定向）。
- `git status -- app/security; Remove-Item app/security/policy.py` 仍 DENY（`;` 后的段带删除）。
- `Get-Content … | ForEach-Object { Set-Content … }` 仍 DENY（段内出现写入动词，且 `ForEach-Object` 不在管道白名单）。
- `Tee-Object` 不在白名单，且 `\btee\b` 仍在 escape 名单。
- `_POLICY_TAMPER` 命中的其它控制面（`security.sqlite3`、`hooks.json`、`permission_mode`、`set-mppreference` 等）判定未变。

## 4. 验证

| 项 | 结果 |
|---|---|
| 探针脚本（7 条应放行 + 8 条应拦截） | 15/15 符合预期 |
| `pytest tests/test_security_core.py -k "policy_paths"` | 18 passed |
| `test_security_core` + `test_destructive_approval_labels` + `test_run_shell_self_protection` + `test_security_store_rename` | 147 passed, 1 skipped, 1 failed（既有环境性） |

既有失败与本次无关，未修改：

- `test_delete_of_system_tree_stays_forced`：`_PROTECTED_DELETE_TREES` 写死 `c:\windows` 等前缀，而本机 `tmp_path` 落在 D 盘，`D:\Windows\...` 不匹配。
- `test_tool_review_preparation` / `test_execution_integration` 共 19 条：`_execute_one_core` 已改为 `(call, state, emit)` 而测试仍按旧签名调用；另 1 条为 TempOutput 超长路径 `WinError 206`。

## 5. 已知边界

- PowerShell 反引号续行（`` ` `` + 换行 + `| Format-Table`）仍按「含反引号 = 动态执行」拒绝；传统一行式管道不受影响。若后续需要，可在分段前先合并反引号续行。
- `ForEach-Object` / `%` 未进管道白名单：`Get-ChildItem … | % { $_.Name }` 仍判篡改。它可以在脚本块里执行任意写入，白名单化需要单独解析脚本块。
- `Tee-Object`、`Set-Clipboard`、`Start-Process` 等写入/派生型 cmdlet 保持拒绝。
