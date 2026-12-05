# Trace、原始报文与指标

样例为每个 run 保留三类证据：原始报文、JSON span 时间线与可选的 Langfuse OTel 导出。
三者都是 best effort：写入或导出失败只记日志，不改变协议结果。

## 1. 记录在哪里

| 面 | 生产者 | 位置 | 用途 |
|---|---|---|---|
| 原始报文 | `ossagent/runtime/ems_client.py`、`ossagent/runtime/wire_log.py` | `runs/<runId>/wire.jsonl` | 每个请求/响应帧，现场排障首选 |
| 被拒帧 | `ossagent/runtime/ems_client.py` | `runs/<runId>/wire-error.jsonl` | 进入 `wire.jsonl` 之前被拒的帧 |
| 本地服务端 span | `shared/trace.py`（`FileTraceEmitter`） | `runs/<runId>/server-trace.jsonl` | CLI 模式下参考服务端的时间线 |
| UI 时间线 span | `shared/trace.py`（`record_span` / `emit_span`） | 进程内存，或持久化后的重建；由 `/api/runs/<runId>/trace.json` 提供 | Web UI 的 run 时间线 |
| Run 指标 | `ossagent/runtime/run_metrics.py` | `runs/metrics/run-metrics.jsonl` | token、延迟、协商与 accuracy 汇总 |
| Prometheus 指标 | `shared/metrics.py` | 各进程的 `GET /metrics` | 进程内存中的计数与摘要，按进程抓取 |
| Langfuse 导出 | `shared/langfuse_tracing.py` | Langfuse | 可选的 run/phase/round span OTLP 导出 |

UI 时间线使用样例自己的 JSON span 信封，不是 OpenTelemetry。真正的 OTel span 只出现在
Langfuse 导出器，以及 `A2AT_SAMPLE_TRACE_SOURCE=both` 时的 A2A-T SDK 观测层。

`server-trace.jsonl` 只在参考服务端通过 `FileTraceEmitter` 写 span 时存在（CLI 模式）。
UI 模式下服务端改为 POST 到 `/api/runs/<runId>/trace`；真机 run 没有本地服务端。

## 2. Span 生产者

| 生产者 | 模块 | Span |
|---|---|---|
| ADK 模型回合（决策与意图） | `shared/adk_tracing.py`（`TracingLlm`、`TracePlugin`） | 每个模型回合一个 `llm` span，每次工具调用一个 `tool` span |
| SDK 结构化调用 | `shared/traced_llm.py` | 每次 `LLMClient.structured` 调用一个 `llm` span：Task-T slot 抽取、校验、Negotiation-T 抽取 |
| EMS transport | `ossagent/runtime/transport/helpers.py` | `transport` span（token、开流、轮询），仅在 `full` 级别导出 |
| 参考服务端执行 | `testing/mock_ran_agent/server_executor.py` | `execution`、`tool`、`llm`、cancelled |
| 参考服务端请求/阶段/校验 | `testing/mock_ran_agent/request_trace.py` | `request`、`stage`、`validation`、`question`、`answer` |
| 参考服务端协商前处理 | `testing/mock_ran_agent/pre_task_negotiation.py` | `negotiation_started` |
| OTel 厂商请求子 span | `shared/trace_propagation.py`、`shared/langfuse_tracing.py` | 每个出站厂商请求一个子 span |
| SDK 协议 span（`both` 模式） | `shared/sdk_observability.py`、`ossagent/runtime/assembly/observed.py` | 每次发送一个 `a2at_client_call` CLIENT span，每次推送一个 LINK span |

确定性客户端流程（`ossagent/runtime/client_flow.py`）记录的是 transcript 事件而非 span，
在 UI 时间线中通过这些事件可见。

## 3. 身份与传播

两套 trace 上下文并存，不能合并：

- **本地 A2A 跳**（`UI → 参考服务端`）共享 run 的 trace，携带 `traceparent`、
  `x-a2at-run-id`、`x-a2at-conversation-id`、`x-a2at-user-id`、
  `x-a2at-downstream-trace-id`、`x-a2at-workflow-trace` 与 `x-a2at-decision-mode`
  （`shared/trace_propagation.py`）。
- **厂商 EMS 跳**只携带 `traceparent`，外加鉴权与 A2A 头（`ossagent/runtime/ems_client.py`）。
  不向厂商发送任何 run/conversation 头。

厂商 trace id 与本地 OTel trace 刻意分离，取值顺序为 downstream trace id → run id →
生成值。downstream trace id 在重试之间保持不变，因此厂商侧一张工单对应一条 trace。

当 `A2AT_SAMPLE_TRACE_SOURCE=both` 且协议为 A2A-T 时，`_SdkObservedTransport` 会打开 SDK
的 `a2at_client_call` span，并在发送期间绑定它的 `traceparent`。厂商请求因此挂到该 span 下，
厂商的 SERVER span 嵌套在 SDK CLIENT span 之内。token、列表与取消调用各自命名厂商 span。

`taskId` 与 `contextId` 不是传输头：它们随 A2A 消息传递，用于归属 webhook 推送
（`ossagent/runtime/transport/webhook.py`）。

## 4. 原始报文证据

- 帧原样写入，只对凭据脱敏；wire 写入器不截断 body。
- wire 检查器（`GET /api/runs/<run_id>/wire`）返回 `wire.jsonl` 与历史遗留
  `wire-oss.jsonl` 的全部帧，不限制帧数。
- 与同步响应中已出现的 message id 重复的推送仍会写入 `wire.jsonl`，标
  `dropped="duplicate"` 后忽略；同步响应本身不会被去重丢弃。
- span 载荷上限 256 KiB（保留头尾各 8 KiB，并写 `_traceTruncated` 标记）。这只影响
  `server-trace.jsonl` 与 UI 摄入的 span，不影响 `wire.jsonl`。

tester 工作簿受 Excel 单元格上限（32,000 字符）约束。超限时完整逐帧 JSON 移到
`交互报文` 工作表，一帧一行；只有单个超大帧才会切分。见
`TESTER-ARCHITECTURE-zh.md`。

## 5. Run 指标

`ossagent/runtime/run_metrics.py` 为每个 run 生成一份文档，run manager 在 run 结束后追加到
`runs/metrics/run-metrics.jsonl`：

- token 与调用次数，按 prompt / completion / cache hit 拆分；
- 延迟，拆分为模型、工具与其余编排时间；
- `negotiation`：轮次、消息数、实际序列、结果；
- `accuracy`：`finalState`、`sequence`（仅 A2A-T）、`rounds`、`target`、`report`。

真机 EMS run 会清空期望序列与协商目标，因此 accuracy 只剩终态与报告是否存在。样例中没有
任何代码回读该文件；tester 的指标列来自 Langfuse（第 6 节）。

每个进程还在 `GET /metrics` 暴露 Prometheus 文本（`shared/metrics.py`）。注册表是进程内存、
进程本地，因此部署时分别抓取 Web UI 与参考服务端：

| 指标 | 类型 | 含义 |
|---|---|---|
| `a2at_client_runs_total` | counter | 客户端 run，按终态状态与 final state 计数 |
| `a2at_client_runs_in_flight` | gauge | 本进程正在执行的 run |
| `a2at_client_run_duration_seconds` | summary | run 端到端耗时 |
| `a2at_negotiation_rounds_total` | counter | 协商消息，按 side 与 round 计数 |
| `a2at_server_tasks_total` | counter | 参考服务端任务执行数，按终态计数 |

## 6. Langfuse

导出是可选项。只有 `A2AT_SAMPLE_LANGFUSE_ENABLED` 不为 false，且
`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 都设置时才启用。缺少密钥或未安装 `langfuse`
包时，导出器创建返回 None，所有导出都是空操作。

| 键 | 作用 |
|---|---|
| `A2AT_SAMPLE_TRACE_SPAN_LEVEL` | `full`、`phase`（默认）或 `minimal`，决定导出哪些 span 类型；不影响 UI 时间线 |
| `A2AT_SAMPLE_LANGFUSE_CAPTURE_CONTENT` | 是否把 prompt/响应内容附到 span |
| `A2AT_SAMPLE_LANGFUSE_ENVIRONMENT` | Langfuse environment 标签 |
| `LANGFUSE_BASE_URL` | 导出器使用的 Langfuse 地址 |

tester 通过 vendored `langfuse_export` 读取指标列，不读 `run-metrics.jsonl`。每个 run 把结果缓存
到 `runs/<runId>/langfuse-export/metrics.json`。缺少凭据、HTTP 429 或网络错误时，对应单元格
留空并在报告中注明。

## 7. 保留期

| 键 | 默认 | 含义 |
|---|---:|---|
| `A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS` | 代码 7；`env.example` 为 14 | 保留决策 agent 的 session；清理会跳过仍在运行的 run 的 session |
| `A2AT_SAMPLE_TASK_RETENTION_DAYS` | 7 | 拥有进程已退出的 `running` run 的恢复窗口；不是终态 Task 保留期，也未列入 `env.example` |

`runs/<runId>/` 文件与 SQLite 是持久证据。SQLite 保存可查询状态与协商审计，不保存完整
prompt。

## 8. 排障入口

| 需求 | 位置 |
|---|---|
| 发了什么、收到什么 | `runs/<runId>/wire.jsonl`；被拒帧看 `wire-error.jsonl` |
| 哪一步失败 | `GET /api/runs/<runId>/trace.json`（UI 时间线） |
| 参考服务端细节 | `runs/<runId>/server-trace.jsonl`（CLI 模式） |
| token / 延迟 / accuracy | `runs/metrics/run-metrics.jsonl` |
| tester 指标列 | `runs/<runId>/langfuse-export/metrics.json` 与报告注释 |
| 实时计数 | Web UI 与参考服务端进程的 `GET /metrics` |

本交付没有指标控制台；`/metrics` 是供抓取的 Prometheus 文本，不是 run 历史。
