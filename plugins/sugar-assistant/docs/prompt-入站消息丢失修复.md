# Prompt：修复飞书 Bot 通道「假在线、入站消息被丢弃」

你是负责 SugarAgent「小Sugar助手」插件的工程师。请先读代码再改，改完必须真机实测，不接受只跑单测。

## 背景

插件目录：`D:\AI\AI Agent\MyAgent Developer\plugins\sugar-assistant`

当前生效的是 v2 架构，**不是**旧的 `sugar_assistant/channels/feishu_worker.py`：

- `sugar_assistant/apps/feishu/app.py`（`build_app`）
- `sugar_assistant/apps/feishu/channels/official_worker.py`（子进程 worker，约 1000 行）
- `sugar_assistant/apps/feishu/history.py`
- `sugar_assistant/runtime.py`
- `sugar_assistant/plugin.py`（`build_adapters` 调 `build_feishu`）

不要改错文件。旧 `channels/feishu_worker.py` 已不在主链路。

## 现象

飞书 Bot 通道**看起来在线，实际收不到消息**：

- `/api/sugar-assistant/status`：
  - `running: true`
  - `health.alive: true`
  - `subchannels.bot.ready: true`
  - `health.last_error: "事件循环已关闭，入站消息被丢弃"`
- 宿主日志 `logs/agent_terminal.log` 反复出现：
  ```
  feishu 分发失败：宿主事件循环不可用
  ```
- 真机实测：用 Web API 以本人身份向 Bot 会话发「实测文本 xxx」，90 秒无回复；`events.jsonl` 只有 `start/boot`，没有 `merge/accepted/delivery`。

## 根因判断

sidecar 读线程收到 worker 的 `inbound` 后，把 `sink(inbound)` 调度到插件启动时捕获的事件循环：

- 插件热重载后，旧 loop 已关闭
- 新 worker 没有兜底，直接 `return` / 记 `last_error`，消息被静默丢弃

旧 worker 路径里已有三级兜底（捕获 loop → 模块级最新 loop → 读线程 `asyncio.run(sink(...))`），但**没有同步到 v2 的 worker/sidecar 链路**。

## 任务

1. 在 v2 链路中定位入站分发代码（`official_worker.py` 的上行输出、`app.py` 的 sidecar 读取/`_dispatch`、或 `SidecarChannel`）
2. 实现稳定分发，优先级：
   - 当前有效宿主 loop
   - 最近一次 `start()` 注册的模块级 loop
   - 读线程内 `asyncio.run(sink(inbound))` 兜底
3. 分发失败时必须：
   - 写 `last_error`
   - 打日志（含 message_id/chat_id）
   - 不能静默丢消息
4. 不要引入新的阻塞：CLI/HTTP/回查继续用 `to_thread` 或独立线程
5. 兼容现有单测，不破坏 `chat_owner`、并行模式、历史注入、附件下载逻辑

## 必须真机验证

1. 用 Web API 以本人身份向 Bot 会话发送唯一文本（例如 `实测文本 <timestamp>`）
2. 90 秒内检查：
   - `events.jsonl` 出现 `merge` → `accepted` → `delivery`
   - 飞书会话里出现机器人回复
3. 连续发送 3 条，确认不丢、不重复
4. 发送图片或文件，确认附件自动落盘到 `data/inbound/`
5. 重载插件后再发一条，确认仍能收到（验证 loop 兜底）

## 验收标准

- `status.health.last_error` 不再出现「事件循环已关闭」
- 上述真机步骤全部通过，并贴出 `events.jsonl` 时间线
- 说明改了哪些文件、为什么这样改

## 已知无关项

- `lark-cli` user token 当前是 `missing`，只影响 user 专属会话（如王影私聊），**不影响 Bot 会话**
- Web API 发送正常，`http 200` 且能回显

## 禁止

- 不要用单测通过代替真机验证
- 不要重启宿主来掩盖问题
- 不要改回旧 `channels/feishu_worker.py`
- 不要把凭据写进代码或日志
