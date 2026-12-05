# Tester 架构（交付剖面）

被测系统是厂商网管；OSS Agent 作为真实客户端驱动它。tester 只负责提供输入、执行批次、收集
证据与判定，不为客户端做协议决策。主判定是网管是否接受；客户端决策质量单独一张工作表。

## 1. 角色

| 方 | 组成 | 说明 |
|---|---|---|
| `/tester` | 用例目录、批次执行、阶段判定、xlsx 报告 | 只驱动与记录 |
| OSS Agent | 协议运行时、决策模型、slot 抽取门 | 被评估的产品；同时驱动被测系统 |
| RAN Agent | 厂商实现 | 被测系统 |

## 2. 执行链

```text
选择用例与协议 → 创建批次 → 每个 (case, protocol, round) 一次客户端 run
  → intent / task_t / validate（SDK 阶段，进程内）
  → send / negotiate / accepted / working / final（运行时阶段）
  → 收集 wire、trace 与阶段判定 → xlsx 报告
```

- 批次为每个 `(case, protocol)` 的每一轮生成一个条目；轮次按 round-major 展开。
- 阶段为 `intent`、`task_t`、`validate`、`send`、`negotiate`、`accepted`、`working`、
  `final`。`stopAfter` 截断执行链，默认 `accepted`，因此通常不等待长任务结束。
- `stopAfter` 停在 SDK 阶段的批次不启动客户端 run。标准 A2A 条目没有 SDK 阶段，只走运行时链。
- 所有条目 run 强制使用决策模式 `auto`。用例中记录的协商答复
  （`expect.protocols.<protocol>.negotiation.rounds`）只是报告参考文本，从不回放。
- Modify 用例先播种一个基线 Create Task，再对它执行 Modify 请求。
- 缺失或未知的 case id 会被跳过；用例目录是期望的唯一来源。

### 2.1 拦截

- 带 `blocked_followup` 的 blocked 用例先跑原始请求。拦截段只判定被拦截的校验；只有原始请求
  确实被拦截时，替换请求才执行。
- 原始请求未被拦截时，跳过替换请求，validate 判定降为 `recorded`，用例仍然通过。拦截未命中
  是证据，不是继续执行替换请求的条件。
- 全流程 run 记录 run 自身的发送前门，遵循同样的命中/未命中规则。

## 3. 语料

`testing/corpus/cases/` 有 100 个手工维护的 YAML，id 1–100。没有索引文件，也没有生成器；
catalog 直接读目录，契约测试强制文件名
`<id>-<slug>-[blocked|pass|pass-with-terminology]-[Create|Modify].yaml`。

| 字段 | 内容 |
|---|---|
| `user_input` | 运维请求，原样使用 |
| `expect.intent` | 11 键结构化 intent 契约 |
| `expect.protocols.a2a-t` | `validate` 结果、`send`、`task_t`（8 节 markdown）、`negotiation`（`expected`、`expected_rounds`、`kinds`、参考 `rounds`）、`final_state`；可选 `slot_errors` |
| `expect.protocols.a2a` | `negotiation` 与 `final_state` |
| `assert` | 判定检查的阶段与终态 |
| `runner` | 场景、语言、审批、超时 |
| `client_conditions` | 可选的客户端自然语言条件（56 个用例） |
| `blocked_followup` | blocked 用例的替换请求（52 个用例） |

`slot_errors` 支持 `code`、`slotName`、精确/包含 message 与 `facts` 子集；当前没有用例使用。
`task_t` 在全部 100 个用例中都存在。

## 4. 报告

工作簿由 `testing/tester/report.py` 写入；标签跟随批次语言。

| 工作表 | 何时生成 | 内容 |
|---|---|---|
| 仲裁格式 | 总是 | 28 个参考列 + 7 个 Langfuse 列；每条目一行；多轮批次增加 `Round` 列 |
| 用例结果 | 总是 | 标识、状态、判定原因、耗时、token、run id、基线、传输、发现方式、拦截列、每阶段状态、错误 |
| 阶段差异 | 总是 | 每阶段的字段级期望与实际 |
| 汇总 | 总是 | 批次汇总、`stopAfter`、`keepTasks`、`concurrency`、`rounds`、传输、发现方式、batch id |
| 交互报文 | 交互单元格超过 Excel 上限时 | 一帧一行；单个超大帧用 `part/total` 标记切分 |
| 轮次汇总 | 轮次 > 1 | 跨轮对比 |
| 批次计划 | 存在 plan 时 | 协议、环境、模型、principles 版本、EMS 版本、stop-after、轮次 |
| client 决策质量 | 任一条目有决策质量结果时 | 确定性检查：期望动作、实际 performative、review、覆盖 |
| 客户端答复参考 | 任一条目有参考答复时 | 记录的逐轮答复，仅导出 |

仲裁列覆盖身份、期望与归一化 Task-T、原始请求、拦截证据、intent 读取与对比、模型答复、交互
报文、轨迹、任务状态、是否触发协商、协商是否成功、执行状态、评分、判定原因与备注。

- 交互单元格每行一个 JSON 对象（`runId`、`frameCount`、`sources`、`frames[]`），每帧保留
  全部记录字段。达到 32,000 字符的 Excel 上限时，单元格改为 JSON 指针，完整帧集移到
  `交互报文`；只有单个超大帧才切分。
- intent 列递归比较键集合、层级与值类型；语义相同但结构不同会明确标注。残余差异使条目变为
  `partial` 并需要复核。
- Task-T 与期望不同只记为 warning；用例判定以服务端 `serverIntent` 为准。
- 7 个 Langfuse 列为输入 token、缓存输入 token、输出 token、是否触发协商、协商延迟（ms）、
  端到端延迟（ms）、客户端拦截次数。导出支持 `langfuseColumns=auto|0|1`；缺少凭据或抓取失败
  时留空并加备注。

## 5. 状态与重跑

- `/status` 与 `/api/status` 跨浏览器只读：运行中的批次、SDK 池占用、持有远端 Task 的 run、
  detached run 与进程启动时间。不提供取消操作。
- 批次运行期间可以重跑已完成的条目。重跑共享批次的并发槽，释放上一条目的远端 Task，并把
  上一次尝试记录在 `item.attempts`；未完成的条目不会重复执行。
- 并发默认 1（最大 32）；轮次默认 1（最大 8）。多轮批次不能 `keepTasks`。
- 各浏览器控制台用 `a2at_tester_client` cookie 隔离；批次归属跟随该 cookie。

## 6. 边界

- tester 不修改语料，也不改写运维原文。
- 它不为客户端决定协议行为，只把观察结果与用例期望对比。
- 正式验收必须对准真机网管；参考服务端只用于进场前演练。
- review、annotate、comparison 控制台不属于交付范围。
