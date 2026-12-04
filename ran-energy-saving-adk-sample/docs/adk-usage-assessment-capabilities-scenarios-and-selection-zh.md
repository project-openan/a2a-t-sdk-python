# ADK 使用评估：能力、场景与选择

- 日期：2026-12-03（P1 运行时加固之后更新）
- 对象：`a2a-t-sample/ran-energy-saving`
- ADK 版本：`google-adk 2.12.0`
- 读者：研发与项目同事；不需要预先了解 ADK
- 范围：只谈架构选择。代码级问题由单独的审计处理。

## 1. 问题与范围

样例已在两个认知点使用 ADK：读取运维请求、产生协商决策。待回答的问题是：是否让 ADK 的编排层
（Graph、Dynamic Workflow、预置 workflow agent）接管更多 run 逻辑。

一次 run 不是一次请求-响应，它跨越：

| 阶段 | 驱动方 | 性质 |
|---|---|---|
| 请求读取 | 本地模型 | 一次 ADK invocation，仅展示/审批 |
| 人工审批 1 | 人工 | 真实暂停，每个窗口最长 300 s |
| Task-T 生成 | 本地 SDK/模型 | 昂贵、无副作用 |
| 初始发送 | 外部网管 | 有副作用的网络往返 |
| 协商轮次 | 外部网管 | 每轮一次网络往返加一次决策 |
| 终态判定 | 本地确定性代码 | 不能委托给模型 |
| 长任务观察 | 外部网管与定时器 | 15 s / 120 s 轮询，可能持续数天 |
| 重启恢复 | 本地 SQLite | 从 run store 恢复 |

范围内：是否采用 ADK 编排，以及哪些 ADK 运行时契约值得使用。范围外：协议设计、厂商网管缺陷、
代码级清理。

四条约束决定适配性：

1. **run 生命周期 ≠ HTTP/SSE 流生命周期。** 超时结束观察窗口，不结束 run。
2. **协议正确性由确定性代码保证。** performative、轮次与终态不是模型决策。
3. **业务状态只有一个来源。** 业务表与 wire 报文拥有 run 状态；ADK session 是辅助上下文，
   在同一数据库中使用独立表。
4. **现场隔离。** 客户端本地运行，且必须能从原始报文取证。

## 2. 方案与决策

| 方案 | 收益 | 取舍 |
|---|---|---|
| A. 认知边界（现状） | 模型只读取与决策；确定性运行时拥有 run | 保留：符合约束，恢复不依赖 ADK |
| B. 用 Graph 编排发送前段 | 用声明式路由串起 intent → Task-T → 校验 → 审批 | 没有消除任何外部等待；增加路由层与第二个恢复面，收益很小 |
| C. 整条 run 作为 Dynamic Workflow | 节点身份、已完成节点重放 | 外部等待无法 checkpoint；webhook 不能唤醒；发送副作用至少一次；没有承载天级任务的持久定时器 |
| D. `RequestInput` 承载审批 | 在 workflow 内暂停/恢复 | 把审批绑定到 invocation 与持久 session，在 run store 之外形成第二个权威 |
| E. ADK A2A bridge（`to_a2a`） | 标准 A2A 传输 | 只建模标准 A2A，不建模 A2A-T 的 performative/轮次；厂商 webhook 与长任务契约必须留在我们手里 |

决策：**保留方案 A**。当前场景没有任何 ADK 编排能力带来净收益。ADK 的深度体现在运行时契约上：
结构化输出、每 run 一个 Runner、持久且按作用域的 session、显式调用上限、资源释放、插件、
事件语义与确定性测试。

原因是执行边界不匹配，而不是不熟悉。ADK 的编排单位是 **invocation**（一次 `run_async` 流），
本产品的单位是 **run**：一张跨多次调用、多个人、进程重启与多天的工单。

## 3. ADK 的实际用法

| ADK 能力 | 用法 | 满足的约束 |
|---|---|---|
| `LlmAgent` + `output_schema` | 两个单职责定义：请求读取（`processed` 模式可选）与协商决策 | 结构化输出；模型不拥有协议 |
| `App` + `Runner` | 每个 run 一个 App/Runner，在该 run 的多次决策间复用；`run_async` 是 invocation 边界 | 每 run 配置隔离与测试注入 |
| `Session` | 决策 session 按 `(run, negotiation)` 作用域；整个 UI 进程共用一个 `SessionService` | 多轮上下文不跨 run 污染；进程级 service 避免每个 run 重新打开并迁移 SQLite |
| 运行时边界 | 显式 `RunConfig(max_llm_calls=...)`：无工具决策回合 3 次，带工具为 `max_tool_calls + 2`，请求读取 2 次 | 用确定性成本上限替代 ADK 默认的 500 次调用 |
| 资源释放 | 提前结束观察时用 `aclosing` 关闭 ADK/SSE/webhook 流 | HTTP 连接与框架清理立即执行，不等垃圾回收 |
| 保留期 | 清理跳过仍在运行的 run 的 session；其余由 `A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS` 限制 | 安静的长任务不等于被放弃的任务 |
| 决策兜底 | 解析/校验失败只做一次纠正回合；`MAX_TOKENS` 立即抛出；`num_retries=0` 透传超时；confirm 建议失败时清空并交给人工卡片 | 控制流留在确定性代码 |
| 插件 | `TracePlugin` + `TracingLlm` | 观测 best effort，永远不改变协议结果 |
| 模型工厂 | LiteLlm，带超时、重试、能力声明与现场网关兼容 | 隔离环境可用 |
| 事件语义 | `is_final_response`、错误事件、thought 过滤 | 与 ADK 事件模型一致 |
| 测试 | 真实 Runner + `BaseLlm` double | 验证框架真实行为，而不是把它 mock 掉 |

两个 agent 有明确的输入/输出契约。决策模型返回 `NegotiationDecision`
（`accept`/`counter`/`reject`/`abort`、填充值、确认意图、可行性摘要），不写 performative、
不推进轮次、不拥有 Task 状态；策略与 grounding 检查可以丢弃自动值或在发送前改写决策。

## 4. 为什么编排不适用

### 4.1 Graph

Graph 提供单 invocation 内声明式的节点与边，适合步骤固定、需要精确路由、没有外部等待的流程。
发送前段形状相似，但其唯一收益是重启后少一次重算；把产物持久化到现有 run store 就能做到，
不必引入第二个运行时。它也无法消除定义整个 run 的跨网络等待。

### 4.2 整条 run 作为 workflow

外部等待无法 checkpoint，webhook 不能唤醒 workflow。发送节点在恢复时至少执行一次，可能重复
创建或修改 Task。承载天级任务的持久定时器不存在。该方案与四条约束全部冲突。

### 4.3 Dynamic Workflow

它真正提供：

- 单 invocation 内的程序化循环、分支与并行；
- 节点级身份（`node_path`）、超时、重试与 span；
- “checkpoint”是 session 事件日志的 memoization。恢复时同一个 `invocation_id` 重放，
  已完成的子节点快进，编排节点本身从顶部重跑。

它不是什么：

- 不是 Temporal 式持久工作流引擎：没有持久定时器、没有外部信号 API、没有多进程 worker；
- 不能由 webhook 唤醒；恢复需要调用方再次执行 `run_async`；
- 恢复需要 `ResumabilityConfig`、持久 session、原始 `invocation_id` 与确定性调用顺序；
- 副作用至少一次。

样例已经是一个命令式、外部驱动的状态机，只是决策步骤恰好是 ADK agent：风格相同，但没有 ADK 的
节点身份与重放。决策回合只有秒级，跳过已完成节点收益很小；发送前段不值得引入 workflow 运行时；
整条 run 不可行。

### 4.4 A2A bridge 与 ADK eval/OTel

- `RemoteA2aAgent` / `to_a2a` 建模标准 A2A 的 Message/Task/status/artifact，不建模 A2A-T 的
  performative 与轮次；采用它会把厂商 webhook 与长任务契约移到我们不可控的层。
- ADK eval 与 OTel 是补充而非替代。`/tester` 加 wire 语料是更贴近现场的 oracle；自定义
  tracing 已有更细的 LLM/tool span。只有存在外部消费方时才增量接入 OTel 语义或 eval，避免
  与现有导出双写。

## 5. 风险、兼容与重新评估

| 风险 | 缓解 |
|---|---|
| ADK API 漂移 | 依赖稳定契约（`LlmAgent`、`Runner`、`Session`、`output_schema`、plugin），不依赖私有 API；协议与 run 状态不在 ADK 内 |
| session 丢失 | 业务恢复只读 client store；ADK session 丢失不影响 run |
| 模型回归 | 确定性策略/grounding 守卫与 tester 语料；模型不能编造实体 |
| 编排范围蔓延 | 运行时边界明确；未来采用 workflow 必须重新按四条约束做设计评审 |

重新评估的触发条件：

- 产品变成服务端自治 agent，生命周期由自己拥有并在内部完成 plan/act/verify，不再由外部协议
  驱动 run；
- 节点级持久化或恢复成为硬需求；
- ADK 成为强制部署或观测标准。

迁移意味着重写现有状态机并补恢复/双写测试；它不会消除任何已知现场问题。

## 6. 验证

- 决策与意图 agent 在真实 ADK `Runner` 上、用 `BaseLlm` double 测试，不 mock 框架。解析/校验
  失败只产生一次纠正回合。
- 协议行为由 client flow、transport 与 store 的确定性测试覆盖；测试替身只存在于
  `tests/support/`。
- `/tester` 用语料度量 live 系统。ADK eval 只能作为补充信号，不能替代该 oracle。

## 附录：主要依据

| 结论 | 依据 |
|---|---|
| A2A-T 在标准 A2A 上增加 Task-T 与 Negotiation-T | `protocol/messages.py`、`protocol/negotiation_kind.py`、`../../src/a2a_t/core/metadata.py` |
| 每 run 一个 App/Runner，进程级共享 SessionService | `ossagent/decision/provider/adk.py`、`ossagent/decision/provider/types.py`、`ossagent/composition.py` |
| 决策纠正与兜底在 agent 之外 | `ossagent/decision/provider/adk.py`、`ossagent/understanding/processor.py`、`shared/model_factory.py` |
| session 表与业务表分离；恢复只读 client store | `ossagent/runtime/store/sqlite.py`、`ossagent/runtime/service/run_manager.py` |
| 调用上限与流关闭 | `ossagent/decision/provider/types.py`、`ossagent/runtime/client_flow.py` |
| ADK 一次运行是 invocation；Graph/Dynamic 都在一次流内 | `adk-docs/docs/runtime/event-loop.md`、`adk-docs/docs/graphs/index.md`、`adk-docs/docs/graphs/dynamic.md` |
| Dynamic 的 checkpoint 是 session 事件 memoization | `adk-python` `runners.py`（`append_event`）、`workflow/_dynamic_node_scheduler.py` |
| 恢复前提与工具至少一次 | `adk-docs/docs/runtime/resume.md`、`adk-python` `apps/_configs.py` |
| 预置 workflow agent 已废弃 | `adk-docs/docs/agents/workflow-agents/index.md` |
| `to_a2a` 接受普通 agent 或 Workflow | 安装包 `a2a/utils/agent_to_a2a.py` |
| 节点级 timeout/retry/parallel worker | `adk-python` `workflow/_node.py`、`_retry_config.py`、`_parallel_worker.py` |
