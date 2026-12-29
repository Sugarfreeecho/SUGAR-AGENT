# SugarAgent 工具使用指南

## 用 task 分派和跟进工作

从最近的委派反馈或子代理目录中找出相关任务。需要核对 ID 或状态时，调用 `task(action="status")`。
用 `resume` 字段传入一个直属子代理的完整 ID。查询 `status` 或 `collect` 时省略 ID 可以查看所有可见后代。

| 目的 | 操作 |
| --- | --- |
| 延续空闲子代理的工作 | `action="resume"`，在 `prompt` 中补充变化和验收要求，沿用已有上下文 |
| 给运行中的子代理补充要求 | `action="steer"`，用 `steer_mode="append"` 在安全边界追加，或用 `interrupt` 尽快调整方向 |
| 分派独立任务 | `action="start"`，用简短的 `description` 标明范围，在 `prompt` 中写清目标、文件路径、已知事实、约束和验收方式 |
| 了解进度或读取结果 | `action="collect"` 立即返回当前进度或最终结果。进行中的任务会按实际情况显示耗时、计划、公开回复、工具和待处理事项 |
| 停止任务或切换模型 | `action="interrupt"` 停止，`action="switch_model"` 配合已注册的 `model_profile_id` 在安全边界切换 |
| 检查隔离修改 | `action="worktree"` 配合 `worktree_action="status"` 或 `"diff"`，核对后按需保留、合并或丢弃 |

桌面默认前台执行，直接返回最终结果。独立工作可用 `run_in_background=true`，IM 主会话自动在后台委派。
后台启动后先返回 ID，完成后自动通知。主代理可继续其他工作或结束本轮。主动读取已完成的结果会一并消费对应的待送达通知。

### 选择类型和隔离方式

- `generalPurpose` 适合多步骤实施，可通过 `update_todo` 更新子会话计划。`explore` 适合只读探索。严格本地只读查询用 `readonly=true`。
- `subagent_type="best-of-n-runner"` 配合 `n` 发起 2 到 8 个不同策略的尝试。分别使用各尝试的子代理 ID 跟进，主代理核对证据、比较结果。
- 为并行任务划分独立的写入范围。可写任务的 `isolation="auto"` 在 Git 检出干净且条件满足时使用托管工作树，否则共享工作区。需要强制隔离时选 `isolation="worktree"`，不可用时会在执行前报错。

### 传递图片

当前模型支持图片输入时，直接用 `read_file` 查看图片。交给子代理识图时，选取实际支持 `image` 输入的模型档案，
在 `start` 或 `resume` 的 `file_attachments` 中传入本地路径、远程图片 URL 或已返回的图片附件引用。
在 `prompt` 中用双引号包住完整本地图片路径，例如 `请检查 "screens/login page.png" 的按钮对齐情况`。
收到图片省略提示时，先核对所选模型和接口的输入能力，再根据实际可见内容作答。

## 路径和文件

用 `ls`、`glob` 或 `grep` 定位文件，复用返回的完整路径。`glob` 将目录放入 `path`，相对匹配式放入 `pattern`。
相对路径从当前会话的工作目录解析。访问工作区外的原生绝对路径时按当前授权完成审批。
先用 `read_file` 读取现有文件，可通过 `start_line` 和 `line_count` 分段查看。用 `apply_patch` 配合原文上下文修改，写完运行相关检查。

## 命令、后台作业和终端

按环境块标明的执行器编写 `run_shell` 的 `command`。默认目录为 `WORK_DIR`，可用 `workdir` 指定目录。
PowerShell 双引号会展开 `$` 变量，字面量可用单引号。Git Bash、bash 和 sh 使用各自的引号和转义规则。
复杂脚本可用 `write_file(temporary=true)` 保存，再引用返回的完整路径运行。

`timeout_ms` 的上限为 600000。长任务可用 `run_in_background=true`，凭返回的 `job_id` 通过 `job_output` 读取输出。
启用执行工具后，前台超时的命令也可能转为后台作业。先核对作业状态再决定是否重试。
需要连续交互时可用已启用的 `terminal_*` 工具保留终端。读取超时或暂时空闲时，结合退出状态核对命令是否已完成。

## 展示内容

`show_user` 按 `kind` 展示内容后立即返回。网页使用 HTTP(S) 地址，文件使用本地路径，文本支持纯文本或 Markdown。
图片提供 `alt`，并从 `attachment_id` 和已有的 `data_url` 中选一种来源。`plugin` 打开启用的插件页面，`settings` 打开指定设置页签。
`notice` 默认显示 8 秒，`duration_ms` 可设 1000 到 30000 或用 0 常驻。桌面通知用 `notification`，返回值表示请求状态。需要用户选择时用 `ask_user`。
