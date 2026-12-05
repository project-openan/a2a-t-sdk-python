# Project glossary / 项目词汇表

Canonical vocabulary of `a2a-t-sample/ran-energy-saving`. README, `docs/`, architecture diagrams,
role tables, reports and test names follow it. If a term is missing, add it here first; do not
invent a synonym.

`a2a-t-sample/ran-energy-saving` 的规范用词。README、`docs/`、架构图、角色表、报告和测试命名以
本表为准；表中没有的词，先在这里补一条，不要另造同义词。

## Rules / 使用规则

1. Architecture diagrams and role tables use only `OSS Agent`, `RAN Agent` and `Mock RAN Agent`.
   架构图/角色表的三方只写 `OSS Agent`、`RAN Agent`、`Mock RAN Agent`。
2. Prose may use `vendor EMS` / `厂商网管` for the customer's deployment; they are not diagram
   node names. 正文讨论客户实际部署时可以用 `vendor EMS` / `厂商网管`，但不用作图节点名。
3. Code identifiers, config keys and API/DB values follow the code; this glossary does not rename
   them, including the `A2AT_SAMPLE_EMS_*` keys. 包名、配置键、API/DB 值以代码为准，本表不改名；
   `A2AT_SAMPLE_EMS_*` 等配置键保留现有前缀。
4. Dated `docs-local/` history keeps its original wording; new notes follow this glossary.
   `docs-local/` 中带日期的历史记录保留原措辞；新记录按本表。

## 1. Actors and topology / 角色与拓扑

`OSS Agent` is the client and calls `RAN Agent`; for pre-lab rehearsal, `Mock RAN Agent` replaces
`RAN Agent`. `OSS Agent` 作为客户端调用 `RAN Agent`；进场前演练时用 `Mock RAN Agent` 替代
`RAN Agent`。

| English | 中文 | Definition | 说明 |
|---|---|---|---|
| **OSS Agent** | OSS Agent | The sample's client process: Web UI page, run API, `/tester`, `/status`, webhook receiver, decision and protocol runtime (`web.serve` :8080). | 本样例的客户端进程：页面、run API、`/tester`、`/status`、webhook 接收端、决策与协议运行时（`web.serve` :8080）。图/角色表只写这个名称。 |
| **RAN Agent** | RAN Agent | The RAN energy-saving agent under test; in the delivery profile, the customer's vendor EMS. | 被测的 RAN 节能 agent；交付剖面中是客户的厂商 EMS。图/角色表只写这个名称。 |
| **Mock RAN Agent** | Mock RAN Agent | Local reference implementation of the RAN Agent for pre-lab rehearsal (`testing/mock_ran_agent` :8000, A2A-T + standard A2A). | RAN Agent 的本地参考实现，用于进场前演练（`testing/mock_ran_agent` :8000，A2A-T + 标准 A2A）。图/角色表只写这个名称。 |
| **vendor EMS** | vendor EMS / 厂商网管 | The customer's deployed RAN Agent; the domain term used in prose and integration docs. | 客户实际部署的 RAN Agent；正文与对接文档的领域名。不作图节点。 |
| **Web UI** | Web UI | The browser page served by OSS Agent. | OSS Agent 提供的浏览器页面；只指页面，不指进程。 |
| **NMS** | NMS | Legacy name for the network management system. | 网络管理系统的旧称；新文档禁用，中文“网管”保留，历史 docs-local 例外。 |

## 2. Protocols and negotiation / 协议与协商

| English | 中文 | Definition | 说明 |
|---|---|---|---|
| **A2A-T** | A2A-T | The telecommunication extension of A2A with Task-T and Negotiation-T. | A2A 的电信扩展，含 Task-T + Negotiation-T。 |
| **standard A2A** | standard A2A | A2A without Task-T/Negotiation-T; the user-facing protocol name. The API/DB internal value `pure` is not renamed. | 不带 Task-T / Negotiation-T 的标准 A2A；用户文档统一用这个名字；内部值 `pure` 不改名。 |
| **Task-T** | Task-T | The Task Template extension. | Task Template 扩展；保留连字符。 |
| **Negotiation-T** | Negotiation-T | The Negotiation extension. | Negotiation 扩展；保留连字符。 |
| **performative** | performative | An A2A-T message verb; code values are uppercase `PROPOSE` / `ACCEPT` / `REJECT` / `ABORT`. | A2A-T 消息动词；代码值大写。 |
| **PROPOSE / ACCEPT / REJECT / ABORT** | 同左 | PROPOSE is the server turn; ACCEPT/REJECT/ABORT are client turns; ABORT can also be server-initiated. | 服务端回合 vs 客户端回合；ABORT 也可由服务端发起。 |
| **counter** | counter（反问） | A sample-level decision action; A2A-T has no counter performative. It renders as ACCEPT for target/feasibility and REJECT for information; on standard A2A it is a free-text answer in INPUT_REQUIRED. | 样例层决策动作；A2A-T 没有 counter performative；不是协议动词。 |
| **proposal** | proposal | An inbound server negotiation message: a PROPOSE or a standard-A2A question. | 入站的服务端协商报文：PROPOSE 或标准 A2A 问题。 |
| **negotiation kind** | negotiation kind（协商类型） | `information` / `target` / `feasibility`; Chinese 信息/目标/可行性协商. `clarification` is a vendor synonym for target. | 只有三类；不自造第四类。 |
| **round** | round（协商回合） | One negotiation exchange; protocol fields `negotiationContext.round` / `maxRounds`. | 一次协商回合；不与 stage 混用。 |
| **INPUT_REQUIRED** | INPUT_REQUIRED | The standard-A2A Task state used to ask a question. | 标准 A2A 的提问状态。 |

## 3. Runtime / 运行时

| English | 中文 | Definition | 说明 |
|---|---|---|---|
| **run** | run（运行实例） | One client execution identified by `runId`; it may have no downstream Task. | 一次客户端执行；可能没有下游 Task。 |
| **conversation** | conversation（会话分组） | A group of runs identified by `conversationId`; at most one active run. | run 的分组；同一 conversation 最多一个活动 run。 |
| **Task** | Task（下游任务） | A downstream A2A task identified by `taskId` / `contextId`. | 下游 A2A 任务。 |
| **identity fields** | 身份字段 | `runId` / `conversationId` / `taskId` / `contextId` / `messageId` / `traceId`; exact camelCase. | 六个身份字段，原样使用。 |
| **decision** | decision（决策） | The client's choice for one proposal: accept / counter / reject / abort. | 客户端对一个 proposal 的选择。 |
| **decision mode** | decision mode（决策模式） | `auto` / `confirm` / `manual`. | 三种模式；不写别名。 |
| **intent reading** | intent reading（意图读取） | Optional ADK step producing `BusinessIntent` for display and approval 1; not a Task-T source. | 可选 ADK 步骤；不产出 Task-T 值。 |
| **approval 1** | approval 1（意图复核审批） | The intent-review approval gate before dispatch; `intent_not_confirmed` means it was not granted. | 发送前的意图复核审批门；不是模型决策。 |
| **slot extraction** | slot extraction（槽位抽取） | SDK step generating the Task-T from the operator text; `slot.*` errors block before a Task-T exists. | SDK 步骤；客户端不做第二次内容校验。 |
| **validate / local gate** | validate / 本地门 | The pre-send gate verdict; `blocked` / `pass` / `pass_with_terminology`. | 发送前门；不是协商。 |
| **interception** | interception（拦截记录） | The tester's record/judgment that the original request was blocked. | tester 对原始请求被本地门拦截的记录；不是协议状态。 |
| **blocked_followup** | blocked_followup（拦截后补充请求） | The replacement request sent after a blocked original. | 拦截后实际发送的补充请求；不是重放。 |
| **preflight** | preflight（预跑） | The tester's SDK-stage run before a full-flow run; full-flow items skip it. | full-flow run 之前的 SDK 阶段预跑。 |
| **long-task tracking** | long-task tracking（长任务跟踪） | Keeps the run alive after the synchronous observation window; only a terminal state, cancel or stop ends it. | 同步窗口结束后继续跟踪；不因超时结束 run。 |
| **transport** | transport（传输） | `sse` / `webhook`. | 两种传输；不写别名。 |
| **accepted stage** | accepted stage（已接受阶段） | The downstream accepted the Task; the tester stop point. | 下游已接受 Task；不等于 accept 动作或 `task_completed`。 |
| **run status** | run status（运行状态） | The client execution status, distinct from the protocol outcome; values follow the code constants. | 与 final state 分层；值以代码为准。 |
| **final state** | final state（协议终态） | The protocol outcome of a run, distinct from run status and Task state; values follow the code constants. | 协议结果；不发明新值。 |
| **Task state** | Task state（Task 状态） | The A2A task state (`TASK_STATE_*`), distinct from run status and final state. | A2A Task 状态；三层概念不混用。 |

## 4. Tester / 测试台

| English | 中文 | Definition | 说明 |
|---|---|---|---|
| **catalog** | catalog（用例目录） | The loaded case directory; reloadable. | 运行中加载的用例目录。 |
| **corpus** | corpus（语料） | The `testing/corpus/cases/*.yaml` directory. | 语料目录；不是 catalog。 |
| **case** | case（用例） | One YAML case. | 一个 YAML 用例。 |
| **item** | item（执行项） | One `(case, protocol, round)` execution row. | 一个执行项；不叫 case。 |
| **batch** | batch（批次） | A set of items. | 一组 item。 |
| **stage** | stage（阶段） | `intent` / `task_t` / `validate` / `send` / `negotiate` / `accepted` / `working` / `final`. | 八个阶段；不自造。 |
| **stopAfter** | stopAfter（停止阶段） | Truncates the stage chain; default `accepted`. | 截断阶段链；默认 accepted。 |
| **partial** | partial（未决） | An item with only `waiting` stages, no failure and no proof; not a pass. | 只有 waiting、没有失败；不是通过。 |
| **baseline** | baseline（基线 Task） | The Create Task seeded before a Modify case. | Modify 用例先播种的 Create Task。 |
| **client_conditions** | client_conditions（客户端条件） | Optional case-level natural-language conditions for the live decision; never an assertion. | 可选用例字段；不参与断言。 |
| **slot_errors** | slot_errors（槽位错误期望） | Optional expectation of the slot errors a blocked request must report. | 仅 blocked 用例；拦截证据。 |
| **negotiation.messages** | negotiation.messages（协商报文期望） | Optional acceptable server messages per round. | 按轮次的备选报文；措辞不逐字比较。 |

## 5. RAN energy-saving domain / RAN 节能业务

| English | 中文 | Definition | 说明 |
|---|---|---|---|
| **RAN energy saving** | RAN 节能 | The business domain and Task Type value. | 业务域与 Task Type 值。 |
| **energy saving region** | 节能区域 | Task Object; corpus key `Energy saving region`. | 统一 region；area 只作厂商同义/引用；测试区域写 `A2ATestRegion`。 |
| **site** | 站点 | The site list in Task Context; `NE` / base station are Task-T synonyms. | NE 只作同义词，不作正文规范词。 |
| **cell RAT** | 小区 RAT | Corpus key `Energy saving cell RAT`; observed values `ALL` / `LTE` / `NR`. | `LNR` 是 Task-T 术语（LTE+NR），不是语料枚举；不自造 4G/5G 枚举。 |
| **EARFCN / NR-ARFCN / ARFCN** | 同左 | LTE uses EARFCN, NR uses NR-ARFCN, ARFCN is the generic term. | 三者不混用。 |
| **rate guarantee target** | 速率保障目标 | Canonical prose term; synonyms guaranteed throughput target, DL throughput target, UX target, SLA. | 不是语料键名。 |
| **Guaranteed throughput target by zone** | 按区域的保障吞吐量目标 | The corpus intent key; use it verbatim. | 不简写成 rate target。 |
| **Time-segmented rate guarantee target** | 分时段速率保障目标 | The fixed Task-T phrase. | 不写成 time segmented target。 |
| **Gain target** | 节能增益目标 | The corpus intent key; lands in Task Target (quantitative). | 不写成 gain goal。 |
| **Energy saving aggressiveness** | 节能激进程度 | The corpus intent key; values `Aggressive` / `Conservative` (or empty). | Maximize... 是 operator 原文同义词，不是枚举值。 |
| **GS** | GS 参数 | A 3GPP energy-saving parameter; a higher value is more aggressive. | 不写 G.S. |
| **power outage** | 停电 | The scenario name; corpus `Scenario: Power outage`. | 首次写全，后续可写 outage。 |
| **capacity layer / coverage layer** | 容量层 / 覆盖层 | Task-T terms; synonyms Shutdown Layer / Retained Layer, Basic Layer. | 不混用“层”与“小区”。 |
| **lossless / lossy experience energy saving** | 无损 / 有损体验节能 | Task-T terms; synonyms User Experience First / Energy Saving First. | 不写 lossless mode。 |
| **Create / Modify** | 创建 / 修改 | Operation types, capitalized. | 不写 create/modify 作为枚举值。 |
