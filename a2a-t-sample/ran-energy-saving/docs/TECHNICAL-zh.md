# RAN 节能 —— 技术说明（交付剖面）

本文描述交付剖面：面向真机网管的 live、agent 驱动 A2A-T 客户端。此前描述 offline/scripted、
OSS 代理、MIE 审批以及内部观测/审核控制台的说明已不再适用。

## 1. 进程拓扑

| 进程 | 模块 | 默认端口 | 职责 |
|---|---|---:|---|
| OSS Agent | `web.serve` | 8080 | OSS Agent 核心（工作流 + 协商决策器）+ presentation + `/tester` + `/status` |
| Mocked RAN Agent | `testing.mock_ems.server_app` | 8000 | 进场前自测的参考 RAN 服务端 |
| Webhook 接收 | OSS Agent 内部 | 9000 | 网管推送（按 taskId / contextId 归属） |

真机部署为 `OSS Agent → RAN Agent`。OSS Agent 进程是唯一长期运行的客户端进程；本地参考
服务端是可选项，只用于进场前自测。

```mermaid
flowchart LR
    operator(["运维工程师"])

    subgraph UI["OSS Agent — :8080（web.serve）"]
        presentation["Presentation"]
        tester["/tester 验收台"]
        status["/status（只读）"]
        runtime["OSS Agent 核心<br/>工作流 + 协商决策器<br/>RunManager · client flow · EMS transport<br/>（内部结构见 1.1）"]
        store[("runs/client-state.sqlite3<br/>runs/runId/wire.jsonl")]
        presentation --> runtime
        tester --> runtime
        status -.->|"只读"| store
        runtime --> store
    end

    subgraph EMS["RAN Agent（厂商网管）"]
        ems_a2a["A2A 端点<br/>A2AT_SAMPLE_EMS_*"]
        ems_token["Token 端点"]
    end

    subgraph REF["Mocked RAN Agent — testing.mock_ems.server_app :8000（可选）"]
        ref_a2a["A2A-T + 标准 A2A"]
        ref_store[("runs/task-status.sqlite3")]
        ref_a2a --> ref_store
    end

    langfuse["Langfuse（可选 OTLP）"]

    operator --> presentation
    runtime -->|"A2A-T：Task-T + Negotiation-T"| ems_a2a
    runtime -->|"标准 A2A：消息 + INPUT_REQUIRED"| ems_a2a
    runtime -->|"A2A-T 或标准 A2A"| ref_a2a
    runtime -.->|"获取 token"| ems_token
    ems_a2a -.->|"按 taskId / contextId 推送 webhook"| runtime
    runtime -.->|"span / 指标，best effort"| langfuse
```

图示说明：

- run 在 OSS Agent 进程内创建，并在同一进程内完成决策链：请求理解、SDK slot 抽取/校验、客户端
  决策 agent 以及确定性的协议规则。
- 客户端对厂商网管使用 **A2A-T**（Task-T + Negotiation-T）或**标准 A2A**（消息 +
  `TASK_STATE_INPUT_REQUIRED` 续传）；协议按 run 选择，`--protocol both` 让同一 agent 同时
  提供两种形式。
- 真机 run 通过 OSS Agent 内置的 webhook 接收端获取更新；推送按 task/context id 归属，不会
  投给“唯一的 run”。
- 不带 `--ems` 时客户端改为访问 Mocked RAN Agent；它同时提供 A2A-T 扩展与标准 A2A。
- `runs/client-state.sqlite3` 是客户端的状态来源（runs、协商事件、workflow roots、ADK
  sessions）；`runs/<runId>/wire.jsonl` 保存每个 run 的原始报文；`runs/task-status.sqlite3`
  属于本地参考服务端。
- trace、Langfuse、metrics 导出为 best-effort，不改变协议结果。

### 1.1 OSS Agent 运行时内部

上面的拓扑刻意停在进程边界。在 OSS Agent 进程内部（`ossagent/` 的 `understanding/`、
`runtime/`、`decision/`、`business/` 四个子包，`composition.py` 为模块入口），它走一条确定性
流水线，只有决策步骤由模型驱动。

```mermaid
flowchart TB
    operator(["运维请求"])

    subgraph display["展示路径 — 不参与发送"]
        understanding["请求理解<br/>ossagent/understanding<br/>仅展示与 approval 1"]
    end

    subgraph prepare["Task-T 准备 — 业务值由 SDK 拥有"]
        extraction["SDK slot 抽取<br/>唯一输入是运维原文"]
        taskt["Task-T<br/>slot.* 失败在此前拦截"]
        extraction --> taskt
    end

    subgraph runtime["确定性客户端运行时 — ossagent/runtime"]
        manager["RunManager<br/>run 生命周期 · 长任务跟踪"]
        flow["Client flow<br/>performative · 轮次 · Task 状态"]
        store[("客户端存储<br/>client-state.sqlite3<br/>wire.jsonl")]
        transport["EMS transport<br/>SSE / webhook"]
        manager --> flow
        flow --> transport
        manager --> store
    end

    subgraph decision["决策子系统 — ossagent/decision"]
        provider["决策 provider<br/>ADK 或 operator"]
        model["决策模型<br/>accept / reject / abort / counter"]
        policy["客户端策略 + grounding<br/>接受边界 · 未落地的值"]
        provider --> model
        provider --- policy
    end

    ems["RAN Agent 或 Mocked RAN Agent"]
    report(["Run 报告 / 对话记录"])

    operator --> understanding
    operator --> extraction
    taskt --> flow
    flow <-->|"一个入站提案 → 一个决策"| provider
    transport <-->|"A2A-T 或标准 A2A"| ems
    store --> report
```

读图要点：

- 请求理解是**旁路**：只产出展示与审批用的解读，绝不向 Task-T 提供业务值。
- SDK slot 抽取是 Task-T 的唯一生产者；`slot.*` 失败会在 Task-T 存在之前终止 run。
- `RunManager` 负责 run 生命周期、长任务跟踪与持久化；`client_flow` 负责 performative、轮次、
  前置条件与终态处理。
- 自动与 confirm 模式下决策 provider 由模型支撑；confirm 模式下模型只产生建议，真正发送的是
  运维提交的决策。manual 模式由运维输入支撑。provider 只返回决策，不发送 performative，也不推进轮次。
- pure A2A 链路使用 `ossagent/runtime/pure_client_flow.py` 与 `ossagent/decision/pure/`，但
  保持相同的职责划分。

### 1.2 业务场景

样例范围是无线节能，节能任务通过自然语言创建与修改。定义两个用例：

| 用例 | 行为 |
|---|---|
| UC1 —— 不同吞吐量目标 | 节能区域可按场景分类；每个场景有各自的峰/闲时段与目标网络吞吐量，因此各区域得到不同的节能目标。 |
| UC2 —— 业务韧性 | 受能源转型、基础设施条件、气候挑战与地缘政治影响，区域停电时有发生；这些区域在停电时段的节能目标需要修改为极限节能。 |

`ossagent/business/scenario.py` 提供八个演示请求，用于实例化这两个用例：完整的分段速率
Create、缺少 Task 对象的请求（本地门禁）、服务区域与未知区域确认、重叠目标、停电可行性、
reject/abort 结果，以及运行中任务的计划停电 Modify。

## 2. 协议链路

- **A2A-T**：Task-T + Negotiation-T 扩展。SDK 从运维原文抽取 slot 并生成 Task-T；`slot.*`
  失败在 Task-T 生成前拦截，决策模型应答 information / target / feasibility 提案（confirm 模式下
  由模型给出建议、工程师确认）。
- **标准 A2A**：普通消息 + `TASK_STATE_INPUT_REQUIRED` 续传。两条链路使用同一个决策模型和
  同一套 run/task 存储。
- pure hop 只支持**直连**：`OSS Agent → RAN Agent` 或 `OSS Agent → Mocked RAN Agent`。
  已废弃的 `UI → OSS Agent → downstream` 代理不在交付范围内。

### 2.1 网管协商能力

| 能力 | 状态 |
|---|---|
| `Negotiation-T` metadata + `negotiationContext`（id / round / maxRounds / performative） | 必需；主路径 |
| Propose `templateUri` | 支持；缺失时在 `A2AT_SAMPLE_EMS_INFER_NEGOTIATION_KIND` 开启（默认）下按标题推断 |
| 独立 `POST /tasks/{id}/decision` 接口 | 未实现。客户端通过协商消息作答；厂商确认后才增加第二种风格 |
| 标准 A2A `message/send` + `INPUT_REQUIRED` 续答 | 支持 |
| 传输 | SSE 与 webhook；长任务通过推送或轮询继续跟踪 |
| 长任务预算 | 同步窗口结束后继续跟踪；没有固定 120 秒任务超时 |

能力矩阵是文档，不是运行时开关。厂商使用不同协商风格时，应增加 adapter 与 contract test，
而不是在 `client_flow` 里加配置分支。

## 3. 决策职责

1. **请求理解**（`ossagent/understanding`）：仅用于展示与 approval 1，不重写请求、不生成
   Task-T 业务值。
2. **SDK slot 抽取**：Task-T 的唯一来源；抽取失败在 Task-T 生成前拦截，生成成功只记录为本地
   通过证据，不再做第二次内容校验。
3. **决策模型**（`ossagent/decision/decision_model.py`）：依据服务端提案、运维原文、
   `ossagent/decision/principles.yaml` 的共享协商原则，以及 tester 批次的 case conditions，产生
   协商答复及 accept/reject/abort 决策。静态 instruction 只保留输出契约，每轮 prompt 只携带
   事实，同一规则只出现一次。confirm 模式下同一模型只产生建议，由工程师确认或改写，只有提交后
   的决策会发送。
4. **确定性运行时**（`ossagent/runtime`）负责 performative、轮次、Task 生命周期、终态与前置条件；
   参考服务端对应的是 `testing/mock_ems/negotiation_policy.py`，不是客户端规则。模型不拥有这些判断。

产品中不存在 offline/scripted 决策 provider。单元测试使用 `tests/support/` 下的 test-only
double；验收使用 live 端点。

## 4. 身份与关联

- `runId`、`conversationId`、task/context id、`traceparent` 端到端传递。
- webhook 推送按 task/context id 归属；带未知身份的推送不会投给“唯一的 run”。

## 5. 长任务

`A2AT_SAMPLE_LONG_TASK_TRACKING=1` 使客户端在同步观察窗口结束后继续跟踪 Task。OSS hop 及其
外层 Task binding 已删除，客户端直接跟踪厂商 Task。真机 run 不再按演示录制序列评分，只比较
终态与报告是否存在。

## 6. 持久化

| 文件 | 内容 |
|---|---|
| `runs/client-state.sqlite3` | conversations、turns、runs、negotiation_events、workflow_roots、ADK sessions |
| `runs/task-status.sqlite3` | 本地服务端 Task |
| `runs/<runId>/wire.jsonl` | 网管原始报文 |
| `runs/<runId>/server-trace.jsonl` | 本地服务端 span |

## 7. 可观测性

- `/status` 是只读运行状态页（批次、run、共享 SDK 池）。
- `/tester` 与 `/status` 跟随进程语言（`--language`，默认 `en-US`，修改需重启）。tester 批次
  记录创建语言，消息与导出保持该语言；不提供运行时切换。证据与协议错误保持原文。
- Langfuse OTLP 导出可选且 best-effort；未配置时为空操作。
- trace / Langfuse / metrics 失败不影响协议结果。

## 8. 测试

- 单元测试：`pytest tests -q`，使用 test-only 模型/SDK double。
- 验收：`/tester` 对真机网管执行，并覆盖两个业务用例（UC1 不同吞吐量目标、UC2 业务韧性）。
- 静态检查：`ruff check ossagent testing web protocol shared tests run_demo.py`。
- 样例不在 CI 中运行，本地全量套件是唯一自动化门禁。
