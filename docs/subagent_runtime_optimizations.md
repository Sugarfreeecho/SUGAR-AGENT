# Agent 共享运行时与 Subagent 隔离

主 Agent、普通 Subagent 和 Agent Team 成员统一接入共享运行时观测层。会话目录中的
`runtime_observability.json` 是心跳、运行状态、文件变更、Token、货币成本和预算状态的
持久数据源；`execution_metrics.json` 继续保存请求阶段和工具耗时，并在 API 返回时合并
共享观测数据。

## 父会话交互与服务端自动续跑

- 子代理（含嵌套子代理）的审批和 `ask_user` 请求会显示在父会话，并计入父会话待办；
  父会话流已关闭或页面刷新后，也会从持久交互记录恢复。提交操作仍使用原子会话和请求 ID。
- 在子会话里手动发送消息或点击继续，会同步更新子代理目录的运行状态，清除上一轮失败标记。
- 手动执行结束后，结果会写入原父会话的待收取通知，供父任务续跑时纳入上下文；
  同一轮结果只投递一次，已被新运行替代的旧轮次不会覆盖新状态。
- 后台子代理完成后由应用生命周期内的 `agent_subagent_notifications` 自动唤醒父会话，
  与 job 一样使用会话单写者预约；父会话忙碌时每 0.5 秒重试，不依赖浏览器连接。
  前端不再提供“点击补充综合”提示或 `/continue-subagents` 手动入口。
- 同一用户轮次内分批返回的子代理结果可依次触发自动续跑；新的用户消息隔离旧轮结果。
  用户停止、会话归档时不唤醒，存在待处理人工交互时等待解决后再试。
  自动续跑失败或未消费结果时停止重复尝试，保留子代理输出供后续读取。

## 任务归属与定时续接

普通轮次沿用已有模型前缀。决定委派后，已知任务 ID 可直接 `resume`，也可以通过
`status(query, page, page_size)` 搜索当前身份的任务。列表使用元数据文件版本缓存，
每次按创建者、最近执行身份和当前执行者重新过滤。只有直属子会话可续接。
首次 `start` 发现可选任务时先返回候选。当前父会话、身份、运行轮次已看过目录后，
独立工作可直接新建。标题只参与查找，不会把两个任务自动合并。
IM 写工具拦截时已返回的候选也算本轮看过的目录。查询进度或结果时指定
`task(action="status", resume="<child-id>")`，保留完成通知的独立投递流程。

Runtime V2 按身份过滤委派记录、后台通知、相关压缩摘要和原生模型检查点。
写回时只比较当前身份可见的内容，保留其他身份的记录。相同回复仅在本轮内去重，
后续轮次可以再次出现相同的结果。未绑定身份的旧任务仅保留给原本机默认身份。

目标、当前步骤、公开进展、简短结果和资源保存在子会话元数据中。状态和时间沿用
现有生命周期字段。文件关联使用内置工具的成功写入、已捕获的工作区变更、最终交付
路径及显式参考文件。仅存相对路径，最多 12 条。链接不会扩大授权目录。
没有可信变更记录的外部工具可以通过最终交付路径补充关联。

固定父会话的定时工作使用调度器认证的任务 ID 和可选的稳定 `goal` 区分目标。
单一目标可省略 `goal`，多目标并行时每个目标使用自己的固定值，日期和步骤放进
`prompt`。控制库的 `scheduled_subagent_goals` 与子会话的 `subagent_binding`
双向校验。每一期按预定时间区分，手动触发和外部事件沿用各自的触发键。
`scheduled_subagent_occurrences` 记录受理和执行轮次。同一期重投返回回执，下一期
沿用同一个子会话并启动新轮次。明确追加的同轮补充要求仍由原有收件箱处理。
每期新建父会话的定时任务继续隔离。

身份、授权、模型能力、工作区或绑定失配时返回原因，保留原记录。已停止、手动接管、
上期仍在执行或受理后异常中断且无法确认交付的任务，需核对状态后再决定后续操作。
历史任务按已有元数据展示，首次明确选择且校验通过后建立绑定。

## 离线验证

在装齐项目运行依赖的 Python 环境中，从仓库根目录执行以下两项测试。两者都创建临时工作区，
模型请求发给本地回环服务。

```sh
python scripts/performance/benchmark_subagent_reuse.py
python scripts/performance/benchmark_model_concurrency.py --full --entry mixed --sessions 50
```

第一项在 48 个模拟任务中回放支付宝登录、账单、电池计划和独立项目，检查工具返回、
子会话 ID、执行轮次和文件关联。随后切换身份再切回，检查两边的实际请求，逐条比对
切换前后的原始历史。脚本指定模型应发出的动作，
召回统计衡量候选能否出现在工具返回中。线上模型能否主动选择正确任务需要另外观察。
第二项通过桌面聊天和 IM 控制面各启动 25 个轻会话，统计实际请求数、进程 CPU 时间和并发流。
定时场景在 `tests/test_subagent_schedule.py` 中使用隔离的控制库、合成身份和模拟日期。

## 心跳、重启与超时

- 每个运行都会记录 `started_at`、`heartbeat_at`、`stage`、`status` 和 `finished_at`。
- 进程启动时将上一进程遗留的 `running` 标记为 `orphaned`，不会让 UI 长期显示假运行。
- 后台 watchdog 默认每 15 秒检查一次；心跳超过 90 秒未更新且本进程已没有对应的
  主 Agent/Subagent 任务时，才标记 `stale` 并清理。系统睡眠或进程短暂停顿不会
  仅因心跳时间戳过旧而中断仍存活的任务。
- 可用 `AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS`、`AGENT_RUN_STALE_SECONDS`
  和 `AGENT_RUN_WATCHDOG_INTERVAL_SECONDS` 调整。运行时长本身没有硬超时。

## 文件轨迹

所有可能写入工作区的内置工具、Shell、MCP、Plugin 和 Hook 都会在调用前后获取工作区
状态并记录净变更。默认关闭文件审计；开启后可使用 Git 状态或完整文件系统快照，
其中 `full` 模式还能发现 ignored 文件和非 Git 目录中的创建、修改和删除。

这是工具调用边界的净变更审计，不是内核级文件追踪：一次调用中先创建后删除的瞬时文件，
以及工作区之外未声明的外部路径，不一定能被轨迹捕获。可用 `FILE_AUDIT_MODE` 选择审计
模式：`off` 关闭文件审计（不采集任何状态，默认）、`git` 仅使用 Git 工作区状态、
`full` 遍历整个工作区以覆盖 ignored 和非 Git 文件；完整遍历可用
`FILE_AUDIT_MAX_FILES` 设置文件数上限。未设置 `FILE_AUDIT_MODE` 时默认 `off`；
旧开关 `FILE_AUDIT_FULL_SNAPSHOT` 已不再支持，设置后也不会生效。

## 成本和预算

模型 Profile 可配置每百万 Token 的输入、输出、缓存读取和缓存写入价格（USD），以及
单次运行的成本预算。共享运行时按实际 usage 累加成本；达到预算后在下一次模型请求前
终止继续执行。未配置价格的 Profile 仍记录 Token，但货币成本为 0。

## 模型选择与 fork

- `task` 不填写模型 Profile 时默认继承父 Agent 的有效 Profile。
- 只有父 Agent 判断任务需要特定模型时，才显式填写 Profile。
- 普通隔离启动不复制父历史。
- `resume=self` 在 Runtime V2 中创建不可变父模型前缀引用，记录父会话和锚点事件序号，
  不再深拷贝历史。子会话只持久化自己的尾部。
- fork 同时冻结父请求实际使用的 System Prompt 段、完整工具定义，以及模型、
  temperature、max output、context window、`extra_body` 和 reasoning/thinking 配置。
- 子会话压缩或重写历史时会物化有效历史并脱离引用。Legacy runtime 为兼容仍使用深拷贝。

这种实现与 Claude Code 的 fork 目标相近：父前缀不可变、子分支追加自己的消息，便于
提供商复用相同序列化前缀。实际 prompt-cache 是否命中仍取决于提供商、模型和请求序列化。

## 权限与审批

普通 `task` subagent 默认与主 Agent 使用同一套权限路径：内置 UI 安全确认、Hook、MCP 与 Plugin 的审批规则照常生效，但不会仅因它是 subagent 而额外要求父 Agent 放行。工作区内普通 Shell、读取与写入自动允许；工作区外访问、网络、删除和未知副作用仍会走同一个中央审批界面。

## 托管 worktree

所有写型普通 Subagent 和可写 Team 成员默认尝试创建托管 Git worktree；主工作树即使有
未提交修改，也可从当前 `HEAD` 创建隔离分支。只读任务不创建 worktree。显式
`isolation="worktree"` 时 Git 不可用会拒绝启动；`isolation="shared"` 可主动选择共享目录。

```text
task(action="worktree", resume="<child-id>", worktree_action="status")
task(action="worktree", resume="<child-id>", worktree_action="diff")
task(action="worktree", resume="<child-id>", worktree_action="retain")
task(action="worktree", resume="<child-id>", worktree_action="merge")
task(action="worktree", resume="<child-id>", worktree_action="discard")
```

`merge` 仍要求主工作树干净；冲突时自动 abort 并保留 worktree。`discard` 只删除通过路径
校验的 SugarAgent 托管 worktree。

## Plugin/MCP worktree 契约

Plugin 命令 Hook 在隔离任务中以 worktree 为 cwd，并获得
`MYAGENT_WORKSPACE_ROOT` 和 `MYAGENT_WORKTREE_ISOLATED=1`。MCP 服务应为工具声明 effect：

```json
{
  "servers": {
    "filesystem": {
      "command": "example-mcp-server",
      "tool_contracts": {
        "read_file": {
          "effect": "read",
          "resource_arguments": ["path"]
        },
        "write_file": {
          "effect": "workspace_write",
          "resource_arguments": ["path"],
          "path_arguments": ["path"],
          "workspace_root_argument": "workspace_root",
          "worktree_compatible": true
        },
        "publish": {
          "effect": "external_write",
          "resource_arguments": ["destination"]
        }
      }
    }
  }
}
```

托管 worktree 中，未声明 effect 的 MCP 工具会 fail closed。`workspace_write` 必须声明
worktree 兼容性和根目录参数；运行时注入 worktree 根并拒绝逃逸路径。
`external_write` 不改写目标，但必须经过一次性审批。

原生 Plugin API v1 工具使用相同字段，在 `@plugin.tool(...)` /
`plugin.registerTool(...)` 中声明 `effect`、`resource_arguments`、
`path_arguments`、`workspace_root_argument` 和 `worktree_compatible`。未声明的原生
Plugin 工具在托管 worktree 中同样 fail closed。

Plugin/外部进程若显式使用绝对路径，cwd 本身不能构成硬边界。当前
`app_restricted` 依靠能力契约、路径校验和摘要绑定审批；它只适用于可信扩展。
原生 OS 沙箱以后可作为可选纵深防御，不得成为正常执行的前置条件。

## 查询和续接子代理

父代理用 `status` 查看可见任务，带上直属子代理 ID 时读取进度或结果。查询独立于通知的领取和确认。

```text
task(action="status")
task(action="status", resume="<child-id>")
task(action="resume", resume="<child-id>", prompt="新的约束或纠正", client_id="<retry-key>")
```

运行中的子代理在安全边界读取追加的文字要求。已完成的子代理在原会话开始新一轮。
系统按身份和目标轮次核对投递，重试同一请求时使用相同的 `client_id`。明确停止任务使用 `action="interrupt"`。

## Agent Team 自动调度

Team 调度器按 `urgent > high > normal > low` 选择依赖已完成的 pending 任务，只向没有
in-progress 任务的 idle 成员分配。任务创建、完成、成员空闲及后台扫描都会触发下一轮
claim 和 dispatch，因此可连续唤醒成员。claim 仍通过事件事务和 CAS 完成，避免重复分配。
进程重启后扫描活动 Team，可继续认领持久化的待办任务。

当前调度器面向单 SugarAgent 进程；尚未提供多实例分布式 leader election。
