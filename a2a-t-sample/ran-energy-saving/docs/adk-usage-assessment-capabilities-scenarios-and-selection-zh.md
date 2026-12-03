# ADK 使用评估：能力、场景与选择

* 日期：2026-12-03（已纳入 P1 运行时加固）
* 对象：`a2a-t-sample/ran-energy-saving`（A2A / A2A-T OSS Agent 客户端）
* ADK 版本：`google-adk 2.12.0`
* 读者：主管与项目同事（不需要预先了解 ADK；本文为内部架构评审稿，若对外或跨团队发布需按附录说明脱敏并补充通用交付表述）
* 说明：代码级问题已单独审计处理，本文只谈架构选择

---

## 0. 结论

1. **ADK 是 agent 运行时与编排框架，不是协议运行时。** 它最擅长“给一个 agent 定义职责、接模型、管会话、做单次运行内的多步编排”；它不负责外部协议状态机、跨进程业务生命周期、天级长任务。
2. **我们的产品是 A2A/A2A-T 协议客户端**：一次 run 要跨网络往返、人工审批、进程重启和数小时到数天的长任务。因此我们把 ADK 放在**认知边界**（读请求、做决策），把协议、run 生命周期、长任务恢复留在确定性代码。
3. **这不是“只用了一个 LlmAgent”。** 两个单职责 agent 之外，我们还用了 ADK 的 per-run `Runner`/`App`、进程级共享的决策 `SessionService`、按 `(run, negotiation)` 作用域的持久 session、插件化 tracing、结构化输出、错误/事件语义、显式 `RunConfig` 调用上界，以及真实 Runner 的确定性测试；纠错循环与兜底也由确定性代码掌控。这些是 ADK 的运行时契约，比堆功能点更难。
4. **大多数 ADK 编排能力与我们的场景不匹配**，原因不是不会用，而是执行边界不同：ADK 的编排单位是 **invocation**（一次 `run_async`），我们的单位是 **run**（一张跨多次调用、多个人、多天的工单）。
5. **没有任何 ADK 编排能力在当前场景下带来净收益。** 决策 turn 的 checkpoint 价值很低；无副作用（即不向外部 EMS 发送真实控制/变更指令）的审批前段收益有限，不值得引入一套 workflow 运行时；整条 run 则与硬约束冲突。因此当前不建议做编排迁移，也不建议为“用上 Workflow”做 POC；ADK 的深度应继续体现在运行时契约上。

---

## 1. ADK 是什么（5 分钟入门）

### 1.1 五层能力

| 层 | 提供什么 | 典型能力 |
| --- | --- | --- |
| 模型接入 | 连接 LLM | Gemini、LiteLlm、OpenAI-compatible；超时/重试/能力声明 |
| Agent 定义 | 描述“一个 agent 做什么” | `LlmAgent`、instruction、tools、`output_schema`、sub-agent |
| 运行时 | 跑一次 agent | `Runner`、`App`、invocation、session、event、state |
| 编排 | 跑多步/多 agent | Graph、Dynamic Workflow、预置 Workflow Agent（`google-adk` 当前语境已废弃） |
| 集成与观测 | 接外部系统与运维 | A2A bridge、callbacks/plugins、OTel、eval |

### 1.2 四个关键概念（理解后面所有结论的前提）

| 概念 | 通俗理解 | 边界 |
| --- | --- | --- |
| **Invocation** | 一次“请求—响应” | 一次 `run_async` 流；流结束，invocation 结束 |
| **Session** | 一段对话的上下文 | 按 session id 存取历史事件；不等于业务 run |
| **Event / State** | 运行时事实流 / 会话内键值 | Event 是事实，State 是轻量 KV，不放大对象（避免塞入大体积报文或重型业务对象） |
| **Node / Workflow** | 编排里的一个步骤 / 一张流程 | 仍在**一次 invocation 内**执行 |

**一句话**：ADK 的“一次运行”是 invocation，不是“一张业务工单”。这是理解我们所有“不适用”判断的关键。

### 1.3 ADK 擅长什么、不擅长什么

| 擅长 | 不擅长（需要自己写） |
| --- | --- |
| 单/多 agent 的模型调用与工具编排 | 外部协议状态机（A2A-T 的 performative、round、终态） |
| 结构化输出、schema 校验 | 跨网络、跨进程的业务 run 生命周期 |
| session 内多轮上下文 | 外部事件（webhook/push）唤醒工作流 |
| 插件化观测、callback 守卫 | 持久定时器、天级长任务 |
| 单 invocation 内的图/动态编排 | 多进程 worker、分布式调度 |

### 1.4 三个常见误解

* **“用了 Graph 才算 ADK 深度”**：ADK 把 Graph、Dynamic、预置 Workflow Agent 并列为三种风格；预置已废弃。
* **“一个 agent 做不了多步”**：单 agent + 长 prompt/tool 也能做；Graph 的价值是精确控制，不是“多步”本身。
* **“A2A agent 必须用 `to_a2a` + Graph”**：A2A 只是传输/执行器包装，`to_a2a` 接受普通 agent 或 Workflow。

---

## 2. 我们的场景：为什么它不是普通对话 agent

标准 A2A 提供通用的 Task/Message/Artifact/状态模型，协商通常是自由文本的 `INPUT_REQUIRED`。A2A-T（Agent-to-Agent Telecom）是 A2A 的电信领域扩展：在标准 A2A 之上增加结构化的 **Task-T 任务提示词**（模板 + 槽位/参数模型）和 **Negotiation-T 协商语义**（`PROPOSE`/`ACCEPT`/`REJECT`/`ABORT` 四种 performative、显式轮次、`information`/`target`/`feasibility` 三类协商）。本样例的 Task-T 描述 RAN 节能任务；真机 EMS 会针对缺参、目标值、可行性发起协商，客户端必须按 A2A-T 的语义逐轮响应，而不是自由文本聊天。

### 2.1 系统拓扑

```text
Web UI / Tester
      │ run 状态、SSE、审批卡片、恢复
      ▼
OSS Agent Runtime（确定性）
  协议轮次 · 发送 · 终态 · 长任务 · 身份路由 · SQLite 审计
      │ 每次“需要认知”时调用一次 ADK
      ▼
ADK（认知边界）
  意图读取 → BusinessIntent    协商决策 → NegotiationDecision
      │
      ▼
真机 EMS（A2A-T）或标准 A2A 服务端

```

### 2.2 一次 A2A-T run 的时间线

| 阶段 | 驱动方 | 性质 |
| --- | --- | --- |
| 意图读取 | 本地 LLM | 一次 ADK invocation（仅展示/审批） |
| 人工审批 1 | 人工 | 真实暂停，最长 300 s/窗口 |
| Task-T 生成/校验 | 本地 SDK/LLM | 昂贵步骤 |
| 初始发送 | 外部 EMS | 网络往返，有副作用 |
| 协商轮次（≤16） | 外部 EMS | 每轮一次网络往返 + 一次决策 |
| 决策 | 本地 LLM | 一次 ADK invocation |
| 终态判定 | 本地确定性 | 不能交给 LLM |
| 长任务观察 | 外部 EMS + 定时器 | 15 s/120 s 轮询，可能持续数天 |
| 进程重启恢复 | 本地 SQLite | 从 run 状态 rehydrate |

**结论**：run 跨多次 invocation、多个人、多个进程、多天；ADK 只出现在其中“需要认知”的两个点。

### 2.3 四条硬约束

1. **run 生命周期 ≠ HTTP/SSE 流生命周期**：超时只结束观察窗口，不能结束 run。
2. **协议正确性必须确定性**：performative、round、终态、accept/reject 不能由 LLM 决定。
3. **状态单一来源**：run 状态、协商事件、审计都在 SQLite + wire 报文；不能双写。ADK session 与业务 run store 共用同一个 SQLite 文件（未配置 DB 时退化为进程内内存会话），但表完全分离（ADK 为 `app_states`/`user_states`/`sessions`/`events`，业务为 `conversations`/`turns`/`runs`/`negotiation_events`/`workflow_roots`）；ADK session 仅保存模型多轮上下文与决策审计，属于辅助上下文；进程重启恢复只读业务 run store，不依赖 ADK session。
4. **air-gapped 现场**：必须本地可运行、可按原始报文取证。

---

## 3. 我们的选择：把 ADK 放在认知边界

| ADK 能力 | 我们的用法 | 为什么 |
| --- | --- | --- |
| `LlmAgent` + `output_schema` | 意图读取、协商决策两个单职责 agent | 结构化输出；模型不拥有协议 |
| `App` + `Runner` | 每个 run 构造一次 `App` + `Runner`，同 run 多轮决策复用（`structure_answer` 切换 session id） | `App` 绑定本次配置的 `root_agent` 与模型，按 run 构造才能隔离配置与测试注入；`run_async` 才是单次调用边界 |
| Session | 决策 session 按 `(run, negotiation)` 作用域；**同一 UI 进程共享一个 `SessionService`**；按保留期清理 | 多轮共享历史，不跨 run 污染；共享进程级服务避免每个 run 重复打开 SQLite 与执行 schema；可审计，且不充当业务状态权威 |
| 运行时边界 | 每次 invocation 显式传 `RunConfig(max_llm_calls=...)`：无 tools 为 3，带 tools 为 `max_tool_calls + 2`；意图读取为 2 | 给病态模型一个确定的成本上限，而不是落到 ADK 默认的 500 次调用 |
| 资源释放 | 提前停止观察时用 `aclosing` 关闭 ADK/SSE/webhook 流 | 流关闭不依赖垃圾回收；HTTP 连接与框架收尾立即执行 |
| 保留期保护 | sweep 跳过仍处于 running 的 run 的 session | 长任务静默不等于废弃，避免审计上下文被提前删除 |
| 决策容错与兜底 | 解析/校验失败由确定性代码发起单次纠正 turn；`MAX_TOKENS` 等错误事件立即抛错；`num_retries=0` 透传超时；confirm 推荐失败置空并交人工卡片 | 控制流与兜底留在确定性代码，ADK 不接管状态机 |
| Plugins | TracePlugin + TracingLlm | 观测 best effort，不改协议结果 |
| 模型工厂 | LiteLlm + 超时/重试/capability/air-gapped | 现场网关兼容 |
| 事件语义 | `is_final_response`、error event、thought 过滤 | 与 ADK 事件模型一致 |
| 测试 | 真实 Runner + `BaseLlm` double | 不 mock 框架，验证真实行为 |

**为什么这是“深度”**：两个 agent 有明确的输入/输出契约；session 有持久化、作用域、保留期与进程级共享；纠错与兜底在确定性代码闭环；运行时边界、资源释放、插件、错误语义、结构化输出、确定性测试都接上了。这些是 ADK 的运行时契约，不是“调一次模型 API”。

### 3.1 本轮已落地的运行时加固（2026-12-03）

| 加固 | 效果 |
| --- | --- |
| 进程级共享决策 `SessionService` | 消除 per-run 的 SQLite 构造与 schema DDL；session 仍按 run 隔离 |
| `RunConfig(max_llm_calls=...)` | 决策/意图 invocation 有确定的模型调用上限 |
| `aclosing` | 提前停止观察时确定性关闭 ADK 与 A2A 流 |
| sweep 保护活跃 run | 天级长任务的决策审计不会被保留期误删 |
| 纯 A2A 跳过展示用意图读取 | 不构造该协议永远不用的 ADK app/runner/model |

这些改动不改变协议行为；`App`/`Runner` 仍按 run 构造，因为 `App` 绑定 `root_agent` 与模型，共享 `App` 等于共享模型，与按 run 配置和测试注入冲突。真正的重复成本在 `SessionService`，因此只共享它。

---

## 4. 为什么有些能力不适用（能力适配矩阵）

每个能力按“是什么 / 适合什么 / 硬用后果 / 何时采用”四段判断。

### 4.1 Graph

* **是什么**：声明式节点/边，适合单 invocation 内的确定性多步流程。
* **适合**：步骤固定、需要精确路由、没有外部等待的流程。
* **硬用后果**：与 Dynamic 共享同一套节点/事件/replay；声明式路由对我们是额外约束，仍无法跨网络等待。
* **何时采用**：若未来产品演进出“生命周期由自己拥有、内部完成 plan/act/verify 的服务端自治 agent”，且出现“单 invocation 内、步骤固定、需要精确路由”的流程时再评估。

### 4.2 整条 run 作为 Workflow

* **是什么**：把发送、等待、决策、终态、长任务都做成节点。
* **适合**：生命周期由自己拥有、没有外部协议驱动的自治 agent。
* **硬用后果**：外部等待无法 checkpoint；webhook 不能唤醒 workflow；发送节点“至少一次”会重复创建/修改 Task；没有持久定时器承载天级任务。
* **何时采用**：仅当产品演进为不再由外部 EMS 驱动生命周期的服务端自治 agent 时才作为候选方向评估。

### 4.3 `RequestInput` 人工审批

* **是什么**：workflow 暂停，等待人工 function response 后恢复。
* **适合**：人工步骤完全在一次 invocation 内、不跨进程。
* **硬用后果**：审批状态进入 agent 执行状态；UI 重启后恢复需要 invocation id + 持久化 session，与现有 run store 形成双权威；审批还与协议轮次、观察窗口绑定。
* **何时采用**：人工步骤不再与协议轮次绑定，且不要求跨进程恢复。

### 4.4 ADK A2A bridge

* **是什么**：`RemoteA2aAgent`/`to_a2a`，把 ADK agent 作为 A2A 消费者/服务端。
* **适合**：纯标准 A2A 的 ADK agent。
* **硬用后果**：它建模标准 A2A 的 Message/Task/status/artifact，不建模 A2A-T 的 performative/round；真机 EMS 的 webhook/长任务契约需要我们自己掌控。
* **何时采用**：服务端改用 ADK-native A2A，或只做纯标准 A2A 路径。

### 4.5 ADK eval / OTel

* **是什么**：通用 agent 评测与 GenAI 语义 span。
* **适合**：模型质量回归、标准化观测。
* **现状**：我们的 `/tester` + wire 语料是更贴近现场的 oracle；自定义 tracing 已有更细的 LLM/tool span。二者是补充关系，不是替代。
* **何时采用**：作为增量接入（OTel semconv、prompt 回归），不替换现有体系；没有外部观测消费者时不引入，避免与现有 exporter 双写。

---

## 5. Dynamic Workflow：为什么没有合适的落点

### 5.1 它真正提供什么

* 一次 invocation 内的程序化编排：循环、分支、并行，都用宿主语言写。
* 节点级执行身份（`node_path`）和节点级 timeout/retry/span。
* **“checkpoint”不是独立存储，而是 session 事件日志的 memoization**：每个节点输出被记录；恢复时用同一个 `invocation_id` 重放，已完成的子节点直接快进，编排节点本身从顶部重跑。

### 5.2 它不是什么

* **不是** Temporal 式持久工作流引擎：没有持久定时器、没有外部信号 API、没有多进程 worker。
* **不能**由 webhook 唤醒：resume 只能由调用方再次 `run_async` 触发。
* **恢复有前提**：`ResumabilityConfig` + 持久化 session + 原始 `invocation_id` + 确定性调用顺序。
* **副作用至少一次**：恢复时中断节点从顶部重跑，之前的副作用可能重复。

### 5.3 我们与它的关系

**同一种风格，不同的运行时。** 我们用代码编排复杂、迭代、外部驱动的流程，这正是 Dynamic 风格；但我们没有 ADK 的节点身份、事件 replay 和 `RequestInput`。准确说法是：**一个命令式、外部驱动的状态机，其中决策步骤恰好是一个 ADK agent。**

### 5.4 逐段落点判断

| 落点 | 判断 | 原因 |
| --- | --- | --- |
| 决策 turn | 不建议 | 一次 LLM 调用 + 一次纠正，节点都在秒级；checkpoint 跳过已完成节点的收益很低，反而多一层事件/恢复语义 |
| 无副作用的审批前段（意图 → Task-T → 校验 → 审批；不向外部 EMS 发送真实控制/变更指令） | **没必要** | 形状匹配（无线上副作用 + 有昂贵步骤 + 有真实暂停），但收益只是“重启后少一次重算”，不足以引入一套 workflow 运行时；真要解决，用现有 run store 持久化即可，不必新增恢复权威 |
| 整条 run | 不可行 | 外部等待无法 checkpoint；webhook 不能唤醒；发送副作用“至少一次”；没有持久定时器承载天级任务 |

**结论**：Dynamic Workflow 的能力是真实的，但我们没有一个“用了它明显更好、且不增加风险”的连续段。为一个收益有限、维护面更大的运行时做 POC，不符合当前“现场验收优先”的节奏。

## 6. 建议

* **保持当前架构**：ADK 继续承担两个结构化认知点；协议、run 生命周期、长任务、身份路由保持确定性。
* **不做编排迁移，也不为编排能力做 POC**：收益不足以覆盖新增的运行时、恢复语义和维护面。
* **如果要“加深 ADK”**：优先补不改变执行边界的运行时能力——OTel 语义 span、ADK eval 的补充使用、callbacks——并且只在有具体观测/评测需求时做。
* **服务端自治 Agent 为条件推演**：若未来产品演进出“生命周期由自己拥有、内部完成 plan/act/verify 的服务端自治 agent”，再评估引入 Graph/Dynamic Workflow。

**重新评估的门槛**：若未来出现“不再由外部协议驱动 run 生命周期、需要节点级持久化/恢复”的服务端自治 agent 演进方向；或 ADK 成为强制部署/观测标准。

---

## 7. 一句话与 Q&A

> **一句话**：ADK 是 agent 运行时，不是协议运行时。我们把 ADK 放在认知边界，把协议和 run 生命周期留在确定性代码；这让 ADK 的核心能力真正发挥作用，又没有让框架接管最不能出错的部分。Graph 和 Dynamic Workflow 我们都逐条评估过，但在当前场景没有一个“明显更好且不增加风险”的落点，因此不做编排迁移；若未来演进出服务端自治 agent，再重新评估宿主编排。

**Q：别的项目都在用 Graph/Workflow，为什么我们不用？**
A：Graph/Workflow 解决的是“单次 invocation 内的多步编排”。我们的难点是跨网络、跨进程、跨人工的 run 生命周期；用 Workflow 不会消除这些难点，反而会与四条硬约束冲突。

**Q：不用 Workflow 是不是因为团队不会？**
A：不是。我们做了逐条核对：Dynamic Workflow 的 checkpoint 依赖 session 事件日志、invocation id 和确定性调用顺序，不能由 webhook 唤醒，也没有持久定时器；决策 turn 收益低，审批前段收益不足以引入运行时，整 run 不可行。这些结论有文档和源码依据。

**Q：投入产出怎么算？**
A：按重写出/改造现有状态机并补充恢复与双写兜底测试估算，主干迁移约 25–40 人日 + 现场验证，且不消除任何已知问题；即便只做一个局部流水线，也要额外维护一套节点/恢复语义，收益有限。当前最优投入产出是**不迁移**，把资源放在现场验收和运行时契约上。

**Q：明年 ADK API 变了怎么办？**
A：我们依赖的是稳定契约（LlmAgent、Runner、Session、output_schema、plugin），不是私有 API；协议和 run 状态不在 ADK 里，升级不会动主干。Workflow 化范围越小，升级面越小。

**Q：换个人能维护吗？**
A：协议逻辑是普通 Python 状态机 + 约 1950 个确定性测试；ADK 只负责两个结构化模型调用。比把整个流程藏进框架里更容易接手。

---

## 附录：主要依据

| 结论 | 依据 |
| --- | --- |
| A2A-T 扩展语义（Task-T、Negotiation-T performative 与三类协商） | `README_zh.md:37`；`src/a2a_t/core/metadata.py:84-99`；`protocol/negotiation_kind.py:20-32`；`protocol/messages.py:1-10` |
| Runner 按 run 构造与复用、进程级共享 SessionService | `ossagent/decision/provider.py:180-241,517-624`；`ossagent/runtime/service/run_manager.py:1777`；`ossagent/composition.py:24-137`；`ossagent/runtime/client_runtime.py:305-372`；`web/app.py:343-345` |
| 决策外置单次纠正与兜底 | `ossagent/decision/provider.py:854-902`；`shared/model_factory.py:95-112`；`ossagent/understanding/processor.py:120-150` |
| Session 同库分表、辅助上下文定位与按 `ClientStore` 恢复 | `ossagent/decision/provider.py:180-241,529-624`；`ossagent/runtime/store/store.py:68-144`；`ossagent/runtime/service/run_manager.py:730-832,1468-1494` |
| 显式模型调用上界与确定性关闭 | `ossagent/decision/provider.py:887-899`；`ossagent/understanding/processor.py:126-140`；`ossagent/runtime/client_flow.py:503-520,609-615` |
| ADK 一次运行是 invocation，Graph/Dynamic 都在一次流内 | `adk-docs/docs/runtime/event-loop.md`；`graphs/index.md`、`graphs/dynamic.md` |
| Dynamic Workflow 的 checkpoint 是 session 事件日志 memoization | `runners.py`（append_event）；`workflow/_dynamic_node_scheduler.py` |
| 恢复需要 `ResumabilityConfig` + 持久化 session + invocation id | `adk-docs/docs/runtime/resume.md`；`apps/_configs.py` |
| 恢复时工具“至少一次” | `adk-docs/docs/runtime/resume.md` |
| 预置 Workflow Agent 已废弃 | `adk-docs/docs/agents/workflow-agents/index.md` |
| `to_a2a` 接受普通 agent 或 Workflow | 安装包 `a2a/utils/agent_to_a2a.py` |
| 节点级 timeout/retry/parallel worker | `workflow/_node.py`、`_retry_config.py`、`_parallel_worker.py` |
| 当前 ADK 调用面 | `ossagent/understanding/reader.py`、`ossagent/decision/decision_model.py`、`ossagent/decision/provider.py`、`ossagent/understanding/processor.py`、`shared/adk_tracing.py`、`shared/model_factory.py` |
