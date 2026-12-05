# RAN 节能 —— 技术说明（交付剖面）

本文描述交付剖面：由 Web UI 驱动的 live A2A-T / 标准 A2A 客户端，附带用于进场前演练的本地
参考 RAN 服务端。offline/scripted 模式、OSS 代理、MIE 审批与 run 控制台不属于该剖面。

## 1. 背景、目标与约束

客户的厂商网管是被测系统，样例扮演真实客户端：生成 Task-T、协商、发送被接受的请求并跟踪
Task。同一套代码也驱动验收批次，使现场行为在正式割接前可被度量。

四条约束决定了设计：

1. **run 生命周期不是流生命周期。** HTTP/SSE 超时只结束观察窗口，不结束 run。只有下游终态、
   显式取消或运维停止才结束 run。
2. **协议正确性由确定性代码保证。** performative、轮次、终态以及 accept/reject 的分派不由
   模型决定。
3. **业务状态只有一个来源。** run、协商事件与 workflow roots 保存在业务 SQLite 表；原始报文
   保存在每 run 的 wire 日志。ADK session 共用同一个数据库文件，但使用独立表，属于辅助上下文；
   恢复只读业务 store。
4. **现场隔离且以证据为准。** 客户端在本地对隔离网管运行，每次交互都必须能从原始报文取证。

## 2. 架构与边界

| 进程 | 模块 | 端口 | 职责 |
|---|---|---:|---|
| Web UI / OSS Agent | `web.serve` | 8080 | presentation、run API、`/tester`、`/status`、webhook 接收端 |
| 参考 RAN 服务端 | `testing.mock_ran_agent.server_app` | 8000 | 进场前自测的 A2A-T + 标准 A2A 服务端 |
| Webhook 接收端 | Web UI 内部 | 9000 | 入站网管推送，按 task/context id 归属 |

```mermaid
flowchart LR
    operator(["工程师"])

    subgraph ui["Web UI — web.serve :8080"]
        presentation["Presentation"]
        tester["/tester"]
        status["/status"]
        runtime["RunManager<br/>client flow · 决策 provider<br/>EMS client · stores"]
        presentation --> runtime
        tester --> runtime
        status -.->|只读| runtime
    end

    subgraph ems["厂商网管"]
        a2a["A2A 端点"]
        token["Token 端点"]
    end

    ref["参考 RAN 服务端 :8000<br/>（可选）"]
    langfuse["Langfuse（可选）"]

    operator --> presentation
    runtime -->|"A2A-T 或标准 A2A"| a2a
    runtime -.->|"会话 token"| token
    runtime -->|"相同协议，进场前自测"| ref
    a2a -.->|"webhook 推送"| runtime
    runtime -.->|"best-effort 导出"| langfuse
```

边界：

- `ossagent/` 是产品层；`web/` 与 `testing/` 是集成测试外围。
- `protocol/` 只放共享词汇（消息、协商类型、目标语法），不依赖运行时。
- `ossagent/composition.py` 是唯一把业务目录与决策子系统绑定到运行时的模块；运行时不在模块
  导入时加载业务资产。

run 属于一个 conversation；一个 conversation 最多一个活动 run，不同 conversation 可并发。
一个 tester 批次同时运行 1–32 个条目，SDK 阶段共享进程级 32 并发信号量。样例按正确性与取证
设计，不按吞吐量设计。

不要把 run 状态（`running` / `finished` / `failed` / `interrupted`）与协议结果（final state）
混为一谈。

## 3. 核心流程与数据

### 3.1 Run 流水线

1. **请求读取**（可选）：`A2AT_SAMPLE_INTENT_MODE=processed` 时，ADK 步骤产出
   `BusinessIntent`，仅用于展示与 approval 1；最多两次模型调用，失败回退原文。默认 `raw`；
   标准 A2A 链路没有意图层。
2. **Task-T 准备**：SDK slot 抽取只读运维原文。`slot.*` 失败会在 Task-T 存在前拦截，也就没有
   可协商的内容。生成成功的 Task-T 记录为本地通过证据；客户端不做第二次内容校验。
3. **发送**：A2A-T 发送一条携带 Task-T 的 A2A 消息；标准 A2A 发送普通消息。Modify 必须同时
   带目标 task id 与 context id；非 Modify 请求不得携带它们。
4. **决策**：每个入站提案交给决策 provider，返回 `accept`、`counter`、`reject` 或 `abort`
   及填充值。
5. **结束**：流程把最后一个阶段映射为 final state，由 run manager 关闭 run。

final state 是协议结果，与 run 状态分离：

| Final state | 含义 |
|---|---|
| `task_completed` | 下游报告完成 |
| `task_rejected` | 下游拒绝请求 |
| `task_failed` | 下游失败/取消，或长任务轮询耗尽重试 |
| `no_task_negotiation_ended` | reject/abort 在 Task 存在前结束 |
| `no_task_negotiation_aborted` | 服务端发送 Abort |
| `intent_not_confirmed` | approval 1 未获批准 |
| `input_invalid` | 发送前门（SDK slot 抽取）在网络调用前拦截 |
| `decision_ungrounded` | 自动决策携带未落地的值；客户端中止而不是发送 |
| `incomplete` | 观察窗口结束时没有终态，通常是未开启长任务跟踪 |

### 3.2 协商

| 属性 | A2A-T | 标准 A2A |
|---|---|---|
| 服务端回合 | `PROPOSE`、`ABORT` | `INPUT_REQUIRED` 问题 |
| 客户端回合 | `ACCEPT`、`REJECT`、`ABORT` | 带 `taskId` / `contextId` 续答 |
| counter | 无该 performative；样例层 counter 在 target/feasibility 下变为 Accept，在 information 下变为 Reject | 先走确定性 concession 层，再由决策模型答复 |
| 轮次预算 | 服务端拥有 `negotiationContext.round` / `maxRounds`；客户端回显，不推进 | 客户端循环最多 8 轮；参考服务端策略为 3 轮 |
| 兜底预算 | 厂商帧没有可用 context 时 `maxRounds` 取 5；另有 16 次交换的安全上限 | 仅当元数据没有上限时，提案视图默认 3 |
| reject/abort | 终态，不创建 Task | 记为 run 结果 |

协商类型为 `information`、`target`、`feasibility`，从 propose 的 `templateUri`、厂商
`negotiationType` 或 propose 标题恢复。类型缺失或非法是硬错误，客户端不猜测。

### 3.3 长任务

`A2AT_SAMPLE_LONG_TASK_TRACKING` 在代码中默认关闭，交付的 `env.example` 设为 `1`。开启后，
当流程结果为 `incomplete` 且存在可跟踪的 task id，`RunManager._watch_long_task` 接管：

| 行为 | 取值 |
|---|---|
| 后台轮询 | `A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS`，默认 120 s |
| 页面订阅时的轮询 | `A2AT_SAMPLE_EMS_STATE_POLL_SECONDS`，默认 15 s |
| 最后一个观察者离开后的宽限 | 30 s |
| 连续轮询失败触发 `task_failed` | 10 次 |
| 跟踪期间的 webhook 订阅 | 释放；跟踪器直接轮询权威 Task |

未开启开关时，run 在流程边界以 `incomplete` 结束，不会继续跟踪远端 Task。

### 3.4 重启恢复

Web UI 启动时，`RunManager.recover_runs()` 是第一个 store 操作。它：

1. 列出仍标记为 `running` 的持久化 run；
2. 跳过拥有进程仍存活的 run；
3. 没有可恢复 `server_task_id` 的 run 标记为 interrupted；
4. 跳过早于 `A2AT_SAMPLE_TASK_RETENTION_DAYS`（默认 7；这是持有进程死亡后的恢复窗口，不是
   终态 Task 保留期）的记录；
5. 把剩余 run 恢复为 poll-only、`detached` 的运行时；
6. 仅在开启长任务跟踪时继续轮询。

### 3.5 持久化

| 路径 | 内容 | 写入方 |
|---|---|---|
| `runs/client-state.sqlite3` | `conversations`、`turns`、`runs`、`negotiation_events`、`workflow_roots`；同文件内的 ADK session 表 | `SqliteClientStore`、`RunManager`、ADK `SqliteSessionService` |
| `runs/task-status.sqlite3` | 参考服务端 Task | `SqliteTaskStore`（仅服务端） |
| `runs/<runId>/wire.jsonl` | 脱敏后的出站/入站 A2A 帧 | `HttpWireLog`、`EmsClient` |
| `runs/<runId>/wire-error.jsonl` | 进入 wire 日志前被拒的帧 | `EmsClient` |
| `runs/<timestamp>-<scenario>.json` / `.md` | 结构化 transcript 与 Markdown 报告 | `NegotiationTranscript` |
| `runs/metrics/run-metrics.jsonl` | 每 run 一行指标文档 | `append_metrics_jsonl` |
| `runs/<runId>/server-trace.jsonl` | 参考服务端 span，仅 CLI 模式 | `FileTraceEmitter` |

只有配置了 client 数据库路径时 ADK session 才持久化；交付启动器总是把它设为
`client-state.sqlite3`。未配置时 session service 在内存中。

## 4. 关键机制

### 4.1 决策职责

| 层 | 负责 | 不得 |
|---|---|---|
| 请求读取 | 展示文本与 `BusinessIntent` | 重写请求或提供 Task-T 业务值 |
| SDK slot 抽取 | 从原文生成 Task-T 值 | 使用业务意图或客户端猜测 |
| 决策模型 | accept/counter/reject/abort 与填充值 | 选择 performative、推进轮次、编造实体 |
| 策略与 grounding | 实体字段与可变字段边界；丢弃未落地的自动值 | 让模型修复自身的 grounding |
| 确定性运行时 | performative、轮次、Task 生命周期、终态、前置条件 | 把终态判断交给模型 |

决策模式：

- `auto`：ADK 决策 provider 应答每个提案。
- `confirm`：同一模型只产生建议；发送的是运维提交的决策。
- `manual`：运维输入决策。A2A-T 下本地窗口过期只是观察结束（`keep_waiting`），不会中止
  Task；标准 A2A 保留单窗口策略。

`principles.yaml`（`negotiation-principles/v1`，带版本）是共享决策依据，加载时做 SHA-256
校验。每 run 的事实默认通过动态 instruction 注入
（`A2AT_SAMPLE_DECISION_INSTRUCTION_MODE=dynamic`）；旧的 `prompt` 模式把它们放进每轮 prompt。

### 4.2 身份与 webhook 归属

- 本地 A2A 跳携带 `traceparent`、`x-a2at-run-id`、`x-a2at-conversation-id`、
  `x-a2at-user-id`、`x-a2at-downstream-trace-id`、`x-a2at-workflow-trace` 与
  `x-a2at-decision-mode`。
- 厂商跳只携带 `traceparent` 加鉴权与 A2A 头。
- `taskId` 与 `contextId` 随 A2A 消息传递，不在头里。
- 一个进程级 webhook 接收端为每个 run 维护一个队列。绑定按 task/context id 建索引；带未知身份
  的推送进入缓冲，绝不投给“唯一的 run”。
- 与同步响应中已出现的 message id 重复的推送写入时标 `dropped="duplicate"` 后忽略；同步响应
  本身不会被丢弃。
- 推送配置只在创建 Task 的那次发送上注册。Modify 复用该注册；协商答复不创建 Task。

### 4.3 传输与重试

- 本地 run 用 SSE；`--ems` 强制 webhook。
- 会话 token 在过期前 60 s 刷新（`token_refresh_skew`）。
- `TASK_STREAM_CONFLICT`（HTTP 409）重试两次，间隔 2 s、4 s，复用同一 message id，使按
  message id 去重的厂商不会把答复执行两次。
- `Agent SSE lock already held`（HTTP 500）不重试：重试可能把同一答复执行两次，因此只报告
  错误，交由人工判断。

### 4.4 配置所有权

优先级为 CLI 参数 > shell 环境 > 每 run `.env` > 源 `.env` > 默认值。进程环境始终覆盖每 run
文件，因此下列键不能在共享 shell 中 export：

| 键 | 所有者 |
|---|---|
| `A2AT_SAMPLE_WEBHOOK_HOST`、`_PORT`、`_PUBLIC_URL`、`_TOKEN`、TLS/鉴权键 | 绑定接收端的 Web UI 进程 |
| `A2AT_SAMPLE_UI_PORT`、`_UI_HOST`、`_UI_BRAND` | 启动器 / UI |
| `A2AT_SAMPLE_TRACE_URL`、`_TRACE_TOKEN`、`_TRACE_DIR` | 启动器，按 run 固定 |
| `A2AT_SAMPLE_DISCOVERY`、`_PURE_HOP`、`_DIRECT_SERVER_URL` | 启动器，按 run 固定 |

webhook 端口与公网 URL 成组校验；不一致会报告，除非显式使用逃生开关。

## 5. 故障处理

| 故障 | 行为 |
|---|---|
| 网管凭据被拒 | 启动/运行以 `EmsConfigError` 或 `EmsAuthError` 失败；锁定账号无法由客户端绕过 |
| 客户网络到不了 webhook | 推送丢失，任务表现为不结束；wire 日志只有出站帧、没有入站帧 |
| 同一状态既有同步响应又有推送 | 按 message id 去重；两帧都保留在 wire 日志 |
| 推送身份未知 | 进入缓冲，不投给唯一的 run |
| `TASK_STREAM_CONFLICT` 409 | 两次退避重试，复用同一 message id |
| 网管 500 `Agent openTaskStream failed` | 报告错误；通常是网管侧流或配额问题 |
| 网管始终不推终态 | 长任务轮询继续；细节看 `wire.jsonl` 与 `status.timestamp` |
| LLM 解析/校验失败 | 一次纠正回合，受 `RunConfig(max_llm_calls=...)` 约束，之后决策失败关闭 |
| UI 重启 | `recover_runs()` 恢复 run；无可恢复 task id 的 run 标记为 interrupted |
| webhook 端口被占 | 启动器拒绝接管非受管进程；改端口或停止占用者 |

## 6. 可观测性与运维

- `/status` 与 `/api/status` 只读：批次、SDK 池、持有远端 Task 的 run、detached run、进程
  启动时间。
- `/metrics` 是每进程的 Prometheus 文本；`/health`、`/ready` 是存活/就绪检查。
- 每个 run 保留 `wire.jsonl`；tester 与 wire 检查器不限制帧数。
- Langfuse 导出可选且 best effort；`A2AT_SAMPLE_TRACE_SPAN_LEVEL` 选择
  `full` / `phase`（默认）/ `minimal`。
- `A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS`（代码默认 7，`env.example` 为 14）保留决策 session；
  清理跳过仍在运行的 run 的 session。
- trace、指标与导出失败不影响协议结果。

## 7. 测试门禁

- 单元测试：`pytest tests -q`，使用 `tests/support/` 的 test-only double。
- 验收：`/tester` 对真机网管执行，覆盖 UC1 与 UC2；参考服务端只用于演练。
- 静态检查：`ruff check ossagent testing web protocol shared tests run_demo.py`。
- 样例不在 CI 中运行；本地全量套件是唯一自动化门禁。
