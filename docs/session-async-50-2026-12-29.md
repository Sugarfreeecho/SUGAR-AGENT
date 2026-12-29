# SugarAgent 并发改造与本机验收 · 2026-12-29

**桌面、IM、桌面与 IM 各半三组都运行了 50 个独立会话。** 每组在服务端保持 50 个独立 HTTP 请求，应用逐路收到首段后服务端才开始结束流。每组均校验了 50 份独立回复和各自唯一的最终提交。使用本机回环模拟模型、临时会话与测试身份，未连接外部提供商、生产 IM 或已安装的应用服务。

本轮从 [第二阶段容量评估](session-capacity-50-2026-12-28.md) 的工作树继续。对照保留了此前未提交的标题、投影、快照、WebSocket 修复和其他改动。两个隔离目录用同一台 12 核 Mac、CPython 3.10.22、HTTPX 0.29.0 和 OpenAI SDK 2.54.0。异步路径使用 greenlet 3.5.6，测试依赖仅装在临时目录。

## 在应用中验证 50 路

| 入口 | 服务端在途 / 客户端已收首段 / 最终提交 | 进程线程峰值 | RSS 增量 MiB | 进程 CPU 秒 | 协调循环最大延迟 ms | 会话 / 推理 / 网络循环最大延迟 ms |
|---|---|---:|---:|---:|---:|---|
| 8 路混合，改造前 | 8 / 8 / 8 | 61 | 13.22 | 0.73 | 6.6 | 未采样 |
| 8 路混合，改造后 | 8 / 8 / 8 | 20 | 12.27 | 0.77 | 6.6 | 6.12 / 9.21 / 5.35 |
| 桌面 50 路 | 50 / 50 / 50 | 19 | 42.42 | 4.64 | 40.9 | 40.32 / 37.37 / 36.01 |
| IM 50 路 | 50 / 50 / 50 | 20 | 42.98 | 5.20 | 35.3 | 36.73 / 27.65 / 31.33 |
| 桌面 25 路和 IM 25 路 | 50 / 50 / 50 | 20 | 43.05 | 4.89 | 32.5 | 30.21 / 23.08 / 32.69 |

桌面直接调用 `webui.chat`，用模拟请求对象消费其 SSE 返回流。IM 使用临时 ControlStore、模拟的已注册来源和身份，调用 `SessionControlService._dispatch_operation`，经过权限、预约、任务执行和结果记账。两边都执行 `astream_events`、推理循环、候选模型路由、HTTP 请求、增量解析与 Runtime V2 事件持久化。关闭了标题生成、连接预热、模型重试和竞争请求，模型只返回两段独立文本。未覆盖真实客户端渲染、令牌签发、插件上行网络、自动队列扫描和真实模型计费。

为控制本机负载，完整会话每 250 ms 启动一个，服务端保留首段后的连接，直到客户端桥接队列观察到全部不同的首段，再每隔 100 ms 结束一路。完整混合组用时 18.29 秒，包含主动等待。校验每次最终文本、IM 交付与操作状态、会话 ID、最终事实数量和未释放的预约。用 10 ms 心跳测各循环调度延迟。RSS 包含应用、临时服务和测量代码，按本组开始前的采样值计算增量。这些数据适用于短文本、无真实工具负载的本地场景。另一次桌面 50 路测到 55.2 ms 的协调循环延迟，峰值会波动。

## 同时提交 50 个请求

每组启动独立进程，预热一条请求，随后同时提交 50 条。模型服务监听 127.0.0.1 随机端口，读完 HTTP POST 才计为进入。服务端在首个 SSE 帧前后各等待 160 ms。每组均经过生产模型入口、SDK 或直接 HTTP、候选路由和流解析。缓冲模式与应用一致，在内部读完整条流再返回结果。表中各列均为改造前 → 改造后。6 组的在途请求和首段后流峰值均为 **16 → 50**，进程线程峰值均为 **34 → 3**。

| 路径 | 最后一条进入 ms | 总耗时 ms | 进程 CPU ms | RSS 增量 MiB | 协调循环最大延迟 ms |
|---|---:|---:|---:|---:|---:|
| Chat 流式 | 995.13 → 26.45 | 1319.28 → 367.24 | 181.05 → 89.17 | 4.25 → 6.67 | 4.33 → 5.41 |
| Chat 缓冲 | 1001.82 → 26.57 | 1327.09 → 365.50 | 133.31 → 83.01 | 4.42 → 7.34 | 4.63 → 5.72 |
| Responses HTTP 流式 | 1038.91 → 37.15 | 1367.16 → 378.80 | 201.65 → 104.54 | 4.28 → 6.95 | 6.10 → 13.62 |
| Responses HTTP 缓冲 | 1015.75 → 36.42 | 1339.04 → 387.62 | 210.72 → 108.12 | 4.25 → 7.88 | 11.84 → 12.75 |
| Messages 流式 | 998.58 → 25.67 | 1321.51 → 361.38 | 152.33 → 84.95 | 3.73 → 6.08 | 3.83 → 5.28 |
| Messages 缓冲 | 988.46 → 25.54 | 1314.16 → 349.07 | 149.48 → 55.67 | 4.06 → 6.45 | 3.02 → 1.88 |

**长文本的内存代价。** 另为每个会话构造 400 轮简短用户与助手问答，再追加待处理消息。Chat 流式 50 路最后进入 1088.62 → 130.73 ms，整批 1415.22 → 472.46 ms，CPU 322.32 → 196.55 ms，协调循环最大延迟 44.52 → 45.05 ms。RSS 增量 20.28 → 37.41 MiB，同时持有请求体和响应状态的数量也从 16 路升至 50 路。这个样本只覆盖模型输入和发送阶段，不含 50 份完整的长会话快照、媒体或大型工具输出。上一阶段的快照常驻量不能直接与本组相加。

**调度层对照。** 将同一批请求再接入会话和推理调度，省略建会话与写盘。IM 50 路的在途峰值为 16 → 50，末路进入 1054.49 → 27.94 ms，整批 1380.62 → 375.83 ms，进程线程峰值 66 → 5。桌面 32 路用兼容开关比较，峰值 16 → 32，末路进入 373.39 → 17.81 ms，线程 98 → 5。旧式 50 路桌面双层线程可能超过测试保护线，未执行该档。另提交 50 个模拟阻塞工具等待，每个休眠 160 ms，工具同时运行峰值 16，模型请求及流仍同时保持 50 路。没有执行真实的重型工具或浏览器。

## 复用连接和多批结果

同一进程逐档执行 Chat 流式，固定服务时间 320 ms，档位之间间隔 180 ms。与上面的独立进程相比，各档会复用上一档的连接。进程 CPU 包含回环服务，4 ms 采样可能漏掉短峰值。

| 会话数 | 在途峰值 | 最后进入 ms | 批用时 ms | 进程 CPU ms | RSS 增量 MiB |
|---:|---:|---:|---:|---:|---:|
| 1 | 1 → 1 | 0.58 → 1.04 | 324.29 → 326.75 | 7.98 → 8.04 | 0.08 → 0.03 |
| 4 | 4 → 4 | 8.08 → 12.83 | 331.92 → 336.98 | 22.89 → 31.74 | 0.67 → 0.39 |
| 8 | 8 → 8 | 9.12 → 18.20 | 336.21 → 346.72 | 28.65 → 48.89 | 1.50 → 0.86 |
| 16 | 16 → 16 | 18.67 → 24.54 | 348.59 → 353.98 | 53.50 → 67.47 | 3.00 → 1.98 |
| 32 | 16 → 32 | 364.94 → 46.38 | 689.50 → 371.76 | 107.91 → 76.19 | 3.95 → 4.14 |
| 50 | 16 → 50 | 993.85 → 59.03 | 1320.71 → 385.72 | 165.71 → 131.80 | 4.56 → 6.66 |

低并发时部分耗时和 CPU 略升。原来排队最明显的 32、50 路改善最大。以下另测固定 80 ms 服务时间。

- 改造前 50 路最后进入 261.60 ms，整批 346.48 ms。改造后连续 3 次独立进程，最后进入 26.80、27.31、26.71 ms，整批 109.91、109.55、109.51 ms，协调循环最大延迟 3.42–3.61 ms。
- 同一进程连续五批各 50 路均达到 50 路流。最后进入依次为 34.46、57.85、63.83、89.77、52.73 ms，最坏采样延迟 42.19 ms。每批结束 180 ms 后空闲连接均为 20，进程线程均为 3，RSS 增量 6.47、6.61、7.83、7.83、7.83 MiB。此前建议的 40 ms / 10 ms 目标只在独立进程组达到。长时间内存稳定性仍需验证。
- 在临时副本单独用 cProfile 分析同一进程的三批请求加一次预热。HTTP/1.1 空闲连接分配竞争导致重复扫描，HTTP Core 的 `_assign_requests_to_connections` 调用 752 次，套接字可读性检查 5739 次。提交前给已有请求两次事件循环调度机会后分别为 302 和 1142 次。分配提示在网络 I/O 前释放，不限制活跃流数量。剖析运行带额外开销，未用于性能表格。

## 实现与回退

- [agent_async_http.py](../app/agent_async_http.py)、[agent_request_executor.py](../app/agent_request_executor.py)、[agent_harness.py](../app/agent_harness.py)、[agent_openai.py](../app/agent_openai.py)、[agent_loop.py](../app/agent_loop.py) 将流式和缓冲入口接到专用网络循环上的 HTTPX AsyncClient。greenlet 在收发、读取、退避和首段竞速时挂起同步 SDK 调用栈，保留原消息转换、工具分片、候选切换、请求预算和恢复路径。取消会终止竞争者并关闭遗留流。独立请求跟踪与预算改用上下文变量。重叠预热合并到同一连接池。
- [llm/transport.py](../app/llm/transport.py) 继续保留 Responses WebSocket 单连接独占。自动模式下优先保留一个同步 WebSocket 使用者，繁忙时其他请求发送前选择 HTTP SSE。强制 WebSocket、定制传输和不满足条件的同步客户端仍走兼容池。未验证 50 个 WebSocket，也未修改远端限额。
- [agent_async_runtime.py](../app/agent_async_runtime.py)、[webui.py](../app/webui.py)、[background_tools.py](../app/background_tools.py)、[session_control/resources.py](../app/session_control/resources.py)、[session_control/service.py](../app/session_control/service.py) 分离 HTTP、会话、推理循环。桌面断开不取消后台运行。IM 保留来源、任务、会话预约和显式预算，识别 V2 的用户提交回执。阻塞存储与钩子用线程执行，已接管工具持有推理任务直至文件清理结束。
- [runtime_observability.py](../app/runtime_observability.py) 将同批诊断写盘合并到一个定时器，按会话保留原截止时间与失败重试。16 路桌面曾观测到 15 个并发定时器，修复后混合 50 路峰值 1 个。[runtime_power.py](../app/runtime_power.py) 按订阅时的运行上下文分发唤醒回调。
- [源码依赖](../app/requirements.txt) 和 [桌面依赖](../packaging/requirements.desktop.txt) 增加 greenlet。缺少它时会记录警告并使用阻塞兼容池。可分别用 `MYAGENT_ASYNC_MODEL_IO=0` 和 `MYAGENT_SHARED_RUN_LOOPS=0` 恢复同步网络与独立会话调度。未修改用户环境。并行度还受模型、连接和来源预算、上游配额及本机资源影响。

## 验证与复跑

[本机基准](../scripts/performance/benchmark_model_concurrency.py) 清除继承的模型配置，在临时目录导入源码。新进程单次运行，可通过 `--legacy` 对照兼容路径。完整旧式路径最多测 8 路，桌面旧式调度最多测 32 路。测试约束只作用于基准。

```sh
python -B scripts/performance/benchmark_model_concurrency.py --entry desktop --full
python -B scripts/performance/benchmark_model_concurrency.py --entry im --full
python -B scripts/performance/benchmark_model_concurrency.py --entry mixed --full
python -B scripts/performance/benchmark_model_concurrency.py --entry mixed --full --legacy --sessions 8
python -B scripts/performance/benchmark_model_concurrency.py --entry desktop --tool-waits
python -B scripts/performance/benchmark_model_concurrency.py --ladder
python -B scripts/performance/benchmark_model_concurrency.py --wait-ms 80 --repeats 5
python -B scripts/performance/benchmark_model_concurrency.py --history-turns 400
python -B scripts/performance/benchmark_model_concurrency.py --protocol responses
python -B scripts/performance/benchmark_model_concurrency.py --protocol messages --buffer
```

保护线沿用前一阶段，RSS 增量 160 MiB、绝对值 384 MiB、线程数 132，主机内存使用率达到 90% 或可用低于 1536 MiB 会停止。网络和调度组单档 CPU 1.2 秒、墙钟 6 秒，整组 CPU 4 秒、墙钟 30 秒。分批启动的完整组每 2 秒检查窗口 CPU 1.2 秒，整组 CPU 12 秒、墙钟 35 秒。采样保护存在检查间隔。

最终在独立临时源码树运行相关回归集，**1310 项通过，0 失败**，耗时 60.99 秒。6 项 Windows 专用测试跳过，5 项会拉起真实 Shell 进程的后台交接用例未选入。保留 1 条 Starlette TestClient 使用 HTTPX 的弃用提示。没有运行整个仓库的全部测试。另在不加载临时 greenlet 的进程确认自动选择阻塞兼容池。Git 空白检查通过，Ruff F/E9 对比未新增问题，原有 16 条仍在。

- [异步模型测试](../tests/test_async_model_io.py) 覆盖 50 路回环 HTTP 屏障、直接和 SDK 传输、三种协议、取消后释放连接、竞速失败者收尾、503 候选切换、WebSocket 路由、跟踪隔离和单次预热。
- [共享调度测试](../tests/test_shared_run_loops.py) 覆盖 50 路混合身份、配置、权限和工具上下文，IM 预算与提交回执，桌面断开、旧循环排空和新循环启动。[后台工具测试](../tests/test_background_tools.py) 验证已接管工具及临时文件清理完成前循环保持可用。
- [诊断重试](../tests/test_observability_flush_retry.py) 和 [系统唤醒](../tests/test_runtime_power.py) 验证合并定时器、强制写入、失败重试与每个唤醒回调的独立身份。
- 调整了三处测试准备工作。[断流恢复](../tests/test_stream_network_recovery.py) 识别没有顶层 type 的 V2 提交回执，保留断流续写、迟到输出及单次工具执行断言。[会话中止](../tests/test_session_busy_liveness.py) 为绕过构造器的桩补齐待处理输入表。[生命周期](../tests/test_runtime_lifecycle.py) 将固定审批 ID 的路径解析器指向各测试的临时目录，避免不同测试轮次共用审批事实。

下一步优先定位同进程连续请求的延迟峰值，测量慢客户端下的队列字节和真实长历史驻留成本。真实 TLS、代理、提供商并发/速率上限、长时间运行和打包后的客户端仍未验证。没有提交、推送、部署或修改安装版。
