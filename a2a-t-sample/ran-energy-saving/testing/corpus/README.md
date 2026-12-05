# 用例语料与测试台

`testing/corpus` 是 `/tester` 的用例层：手工维护的 YAML 语料、期望、判定与报告。`cases/*.yaml` 是
唯一来源，没有生成器；标注、审核、协议对比和 observe 控制台不在交付范围内。

## Get started

1. **找模板**：在 `cases/` 找一条同操作类型的用例复制；文件名按
   `<id>-<slug>-[blocked|pass|pass-with-terminology]-[Create|Modify].yaml`。
2. **改用例**：先改 `user_input`、`expect.intent`、`expect.protocols.a2a-t.task_t`；再按“用例字段”
   补齐 `id`、`name`、`dimension`、`operation`、`assert`、`runner`、`known_issue` 等必填项。
3. **跑离线门禁**：不调用模型，先抓文件名、计数、键顺序和 schema 错误。
4. **跑 live 验证**：单用例探针看 `intent` / `task_t` / `validate`；`send` / `negotiate` / `accepted`
   用 `/tester` 批次，本地约定 4 并发、`stopAfter: accepted`。
5. **看证据**：批次历史在 `runs/tester/<batchId>.json`，原始报文在 `runs/<runId>/wire.jsonl`。

以下命令在样例根目录 `a2a-t-sample/ran-energy-saving` 下执行。

```bash
# 离线契约测试
../../.venv/Scripts/python.exe -m pytest tests/testing/corpus -q

# 单用例 live 探针（示例：case 26）
A2AT_CORPUS_LIVE=1 A2AT_CORPUS_LIVE_ENV=.env A2AT_CORPUS_LIVE_IDS=26 \
  ../../.venv/Scripts/python.exe -m pytest tests/testing/corpus/test_corpus_live_eval.py -q
```

批次 API 与报告口径见“验证与失败归类”。新增第 101+ 条用例时，先按“新增一条用例”第 6 步同步
契约测试的预期总数，否则离线门禁会先红在计数上。

### 你属于哪类改动

| 你要做什么 | 先看 |
|---|---|
| 新增一条用例 | “新增一条用例（step by step）” |
| 改 `user_input` 或期望 | “修改一条现有用例” |
| 改 `validate` 或文件名 | “修改一条现有用例” + “validate 与发送/终态” |
| 删除一条用例 | “删除一条用例” |
| 加 `slot_errors` / `negotiation.messages` / `blocked_followup` | “可选期望块” |
| 不确定字段是否合法 | “改动前先看：硬契约” |

## 目录与职责

| 路径 | 内容 |
|---|---|
| `cases/*.yaml` | 用例语料（输入、期望、runner 配置），也是唯一来源 |
| `catalog.py` | 加载用例、按协议投影；reload 失败时保留旧快照 |
| `expectations.py` | `slot_errors` 与 `negotiation.messages` 的解析和匹配 |
| `compare.py` | Task-T / 意图逐字段对比 |
| `intent_schema.py` | 11 个意图键的结构契约（期望与下游观察值共用） |
| `conditions.py` | `client_conditions`：只给客户端决策的用例级条件，不参与断言 |
| `followup.py` | `blocked_followup`：拦截后补充请求的派生文档 |
| `runner.py` | SDK 阶段驱动（`intent` → `task_t` → `validate`） |
| `intent_judge.py` / `client_quality.py` | 确定性的意图/决策质量检查；语义项标记 unjudged |
| `tests/testing/corpus/` | 契约与单元测试；`test_corpus_eval_cases.py` 是用例格式的硬门禁 |
| `runs/tester/<batchId>.json` | 批次历史与逐项证据（运行时生成，不提交） |

## 改动前先看：硬契约

`tests/testing/corpus/test_corpus_eval_cases.py` 把下面的规则写死。改 YAML 时同步改测试；只改一边会红。

| 契约 | 规则 |
|---|---|
| 数量与 ID | 当前固定 100 条、ID 1–100。允许扩到 101+ 或断号后，改成“预期总数 + 唯一 ID”（见“新增一条用例”第 6 步） |
| 文件名 | `<id>-<slug>-[blocked\|pass\|pass-with-terminology]-[Create\|Modify].yaml`；`id` 与文件内 `id` 一致，后缀必须与 `validate`、`operation` 一致 |
| 顶层字段 | `schema: corpus-case/v1`；`name` 必须是 `{zh, en}` 且 `en` 不含中文；`dimension` 取 7 个固定值之一；`user_input` 非空；`known_issue` 必须存在，值为 `null` 或非空字符串 |
| 意图 | `expect.intent` 必须按固定顺序包含 11 个键；`operation` 必须等于 `intent["Operation type"]` |
| Task-T | `expect.protocols.a2a-t.task_t` 必须包含 8 个 `##` 小节：Operation Type、Task Type、Task Description、Task Object、Task Target、Task Context、Terminology Explanation、Expected Output |
| validate 映射 | 见下方“validate 与发送/终态”表；`validate_label` 必须逐字匹配 |
| 协商轮次 | `negotiation.expected_rounds == len(negotiation.rounds)`；A2A-T 只有固定 ID 集允许协商；A2A 的 `expected` 由“不在不协商 ID 集”决定 |
| 可选块 | `slot_errors` 只能出现在 `validate: blocked` 的用例；`negotiation.messages` 的轮数必须等于 `expected_rounds`；`blocked_followup` 只能出现在 blocked 的 A2A-T 用例 |
| 断言开关 | `assert` 是固定结构，不能为了变绿关掉某一项；`assert.a2a.final_state` 恒为 `false` |
| runner | `scenario: night`、`language: en-US`、`approval: approve`、`timeout_seconds: 300` |

### validate 与发送/终态

| `validate` | 文件名后缀 | `validate_label` | `send` | `final_state` |
|---|---|---|---|---|
| `blocked` | `blocked` | `Blocked` | `false` | `input_invalid` |
| `pass` | `pass` | `Not blocked` | `true` | `task_completed` |
| `pass_with_terminology` | `pass-with-terminology` | `Not blocked, terminology context carried` | `true` | `task_completed` |

`final_state_derived` 在这些用例中恒为 `true`。

## 用例字段

```yaml
schema: corpus-case/v1
id: 101
name:
  zh: "示例用例"
  en: "Example case"
dimension: "D3 Intent ambiguous"          # 7 个固定值之一
operation: Modify
tags:
  - power-outage
user_input: |-
  Operator 原文。只写这一条请求本身。
client_conditions: |-                     # 可选：只给客户端决策，不参与断言
  The outage starts at 12:00 and lasts 4 hours.
expect:
  intent:
    Operation type: Modify                # 11 个键的顺序固定
    Energy saving cell RAT: ALL
    Energy saving aggressiveness: ''
    Energy saving region: A2ATestRegion
    Whether Experience-Preserving Energy Saving is Required: ''
    Special Requirements for Carrier Shutdown Frequencies: ''
    Energy saving time: ''
    Frequencies of carriers that can be shut down: []
    Gain target: ''
    Guaranteed throughput target by zone: []
    Scenario-based energy saving: []
  protocols:
    a2a-t:
      validate: blocked
      validate_label: "Blocked"
      send: false
      task_t: |-
        ## Operation Type
        Modify

        ## Task Type
        RAN energy saving

        ## Task Description
        ...

        ## Task Object
        A2ATestRegion

        ## Task Target

        ## Task Context
        ...

        ## Terminology Explanation
        ...

        ## Expected Output
        ...
      slot_errors:                        # 可选，仅 blocked
        mode: any
        expect:
          - code: slot.constraint_violated
      negotiation:
        expected: false
        expected_rounds: 0
        kinds: null
        rounds: []
        # messages: [[...]]               # 可选，按轮次的备选报文
      final_state: input_invalid
      final_state_derived: true
    a2a:
      negotiation:
        expected: true
        expected_rounds: 1
        kinds: null
        rounds:
          - "..."
      final_state: null
assert:
  intent: true
  a2a-t:
    validate: true
    task_t: true
    send: true
    negotiation: true
    final_state: true
  a2a:
    negotiation: true
    final_state: false
blocked_followup:                         # 可选，仅 blocked 的 A2A-T 用例
  input: |-
    拦截后实际发送的补充请求。
runner:
  scenario: night
  language: en-US
  approval: approve
  timeout_seconds: 300
known_issue: null
```

- `known_issue` 只是说明字段，runner 不读取；写成字符串不会跳过用例，也不会改变判定。
- `tags` 只用于目录展示和筛选，不参与断言。
- `expect.protocols.a2a` 没有 `validate` / `send` / `task_t`；它的 `final_state` 恒为 `null`，终态不判。

## 意图键 ↔ Task-T 映射

语料的 11 个意图键是判定契约；Task-T 模板的 `{{...}}` 只有 6 个参数槽。两者不是一一对应，
其余意图键落在 Task-T 的散文段落里：

| 意图键 | Task-T 位置 | 客户端参数 |
|---|---|---|
| Operation type | Operation Type | `operationType` |
| Energy saving region | Task Object | `region` |
| Gain target | Task Target（定量） | `energySavingGoal` |
| Energy saving aggressiveness | Task Target（定性） | `energySavingGoal` |
| Guaranteed throughput target by zone | Task Context 7 | `guaranteedThroughputTarget` |
| Scenario-based energy saving | Task Context 7（站点级） | `siteList` / `backgroundEvent` |
| Energy saving cell RAT | Task Context 1 | 散文 |
| Energy saving time | Task Context 2 | 散文 |
| Lossless experience requirement | Task Context 4 | 散文 |
| Carrier shutdown frequency requirements | Task Context 5 | 散文 |
| Frequencies that can be shut down | Task Context 6 | 散文 |

新增业务字段时先改这张表和语料，再改实现；不要让意图键直接变成 Task-T 参数。

## 新增一条用例（step by step）

### 1. 定 ID、文件名、维度和操作类型

- `id` 取当前最大 ID + 1，不复用已删除的号；允许断号，不要为了连续而重排。
- 文件名用纯英文 `<id>-<slug>-[<validate>]-[<operation>].yaml`。`slug` 以字母或数字开头，只含
  `[A-Za-z0-9._-]`；同一业务点的多个变体用 `-1`、`-2` 后缀（参考 88、90）。
- `dimension` 只能是七个之一：D1 Intent complete and clear、D2 Professional terminology and jargon、
  D3 Intent ambiguous、D4 Intent incomplete、D5 Intent contains noise、D6 Intent value out of range、D7 Mixed。
- 先决定 `validate` 和 `operation`，因为文件名后缀必须与它们一致。

### 2. 写 `user_input`

- 一条 operator 请求，英文，贴近现场原话；客户端会把它原样送入 SDK。
- 不要把业务值补进另一段文本，也不要把“客户端已知条件”混进 `user_input`；后者放
  `client_conditions`，它只影响 live 决策，不参与断言。
- Create 与 Modify 的请求形态不同：Modify 写“修改什么”，不要写成一次完整的 Create。

### 3. 先跑一次拿证据，再填期望

期望不是凭记忆写的。先放一个最小合法骨架（11 个意图键可以留空值、Task-T 保留 8 个小节标题），
跑一次单用例，让报告记录实际观测值，再逐项确认。

```bash
# 离线先确认 YAML 能加载、契约字段齐全（不需要模型）
../../.venv/Scripts/python.exe -m pytest tests/testing/corpus -q

# 单用例 live 探针：只跑 intent/task_t/validate，不发送、不协商
A2AT_CORPUS_LIVE=1 A2AT_CORPUS_LIVE_ENV=.env A2AT_CORPUS_LIVE_IDS=101 \
  ../../.venv/Scripts/python.exe -m pytest tests/testing/corpus/test_corpus_live_eval.py -q
```

live 探针需要源 `.env` 里有可用的 live 模型配置；推理模型曾被 `A2AT_LLM_MAX_TOKENS=2000` 截成空
内容，遇到 `llm.response_invalid` 先把 token 上限调到 16384 再跑。

读取观测值后按下面的规则确认，**不要把模型的错误输出直接冻结成期望**：

| 观测 | 确认标准 | 不满足时 |
|---|---|---|
| `intent` | 与 operator 原文的业务含义一致；空值用 `''` / `[]` 表示 | 先修 intent 层或 SDK，不改语料迁就 |
| `task_t` | 8 个小节齐全，业务槽位与原文一致 | 先修 slot/提示词，不把错误 Task-T 写进期望 |
| `negotiation` | 服务端问题只冻结业务事实（区域、站点、时段、速率），措辞可换 | 服务端行为错则修服务端 |

### 4. 填 `expect`

按顺序处理四块：

1. **`intent`**：11 个键的顺序不能变，`Operation type` 必须与顶层 `operation` 相同。缺省值统一用
   `''`（字符串）或 `[]`（列表），不要省略键。
2. **`task_t`**：复制一条同 RAT、同操作类型的现有用例作为模板，只改业务小节；Terminology Explanation
   是共享术语表，不要按单条用例改写。8 个 `##` 标题必须都在。
3. **`validate` / `send` / `final_state`**：按上面的映射表填，`validate_label` 逐字匹配。
4. **`a2a`**：`expected` 与 `expected_rounds` 决定 A2A 是否协商；`expected_rounds` 必须等于
   `rounds` 的长度；`final_state` 保持 `null`。

`assert` 块直接复制现有用例，不要改任何开关。

### 5. 按需加可选期望

- 拦截用例：加 `slot_errors`，见“`slot_errors`”。
- 协商用例：加 `negotiation.messages`，见“`negotiation.messages`”。
- 拦截后还有补充请求：加 `blocked_followup`，见“`blocked_followup`”。
- 需要给客户端额外条件：加 `client_conditions`，见“`client_conditions`”。

### 6. 同步契约测试

新增用例至少要改总数；协商相关的用例还要改固定 ID 集。

当前测试仍固定“100 条、ID 1–100”。允许扩到 101+ 或断号后，先把
`tests/testing/corpus/test_corpus_eval_cases.py` 里的 `test_100_cases_with_ids_1_to_100` 改成
“预期总数 + 唯一 ID”，再新增用例：

```python
#: 当前交付的用例总数；新增/删除时改这一处。示例为新增第 101 条后的值。
EXPECTED_CASE_COUNT = 101


def test_case_count(cases: dict[int, dict[str, Any]]) -> None:
    assert len(cases) == EXPECTED_CASE_COUNT
```

重复 ID 已经由 `cases` fixture 的 `assert case_id not in result` 拦截，不需要再写一遍。ID 是否连续
不再断言，删除用例时不必重排。

然后按用例类型同步固定集合：

| 情况 | 同步位置 |
|---|---|
| 新增 A2A-T 协商用例 | `A2AT_NEGOTIATION_IDS` 加入新 ID；`negotiation.expected: true`、`expected_rounds: 1`、`kinds` 非空 |
| 新增 A2A 不协商用例 | `A2A_NO_NEGOTIATION_IDS` 加入新 ID；`a2a.negotiation.expected: false`、`expected_rounds: 0` |
| 新增仅 A2A 协商的用例 | 不需要改集合；A2A 默认 `expected: true`，只要 `rounds` 非空、轮数一致 |
| 删除或翻转协商期望 | 从对应集合移除/加入 ID |

### 7. 跑离线门禁

```bash
../../.venv/Scripts/python.exe -m pytest tests/testing/corpus -q
```

这一层不调用模型，覆盖：YAML 加载、文件名契约、顶层字段、11 个意图键、8 个 Task-T 小节、
validate 映射、可选块的形状、`blocked_followup` 的派生逻辑。失败信息会直接指出是计数、文件名后缀
还是键顺序的问题。

### 8. 跑 live 批次

单用例探针只覆盖 SDK 阶段；`send`、`negotiate`、`accepted` 和终态要在 `/tester` 批次里验证。
本地约定：`concurrency: 4`，`stopAfter: accepted`。

```bash
# 1) 启动本地参考服务端和 UI（按当前环境的 .env 配置）
../../.venv/Scripts/python.exe run_demo.py --ui --protocol both

# 2) YAML 改完后让运行中的 catalog 重新加载，不必重启 UI
curl -X POST http://127.0.0.1:8080/api/tester/catalog/reload

# 3) 建批次（返回 batchId）
curl -X POST http://127.0.0.1:8080/api/tester/batches \
  -H 'content-type: application/json' \
  -d '{"caseIds":[101],"protocols":["a2a-t"],"stopAfter":"accepted","concurrency":4}'

# 4) 启动批次
curl -X POST http://127.0.0.1:8080/api/tester/batches/<batchId>/start

# 5) 查状态
curl http://127.0.0.1:8080/api/tester/batches/<batchId>

# 6) 导出报告
curl -o runs/tester/<batchId>.xlsx \
  http://127.0.0.1:8080/api/tester/batches/<batchId>/export.xlsx
```

批次项的终态口径：

| 状态 | 含义 |
|---|---|
| `passed` | 所有被断言的阶段通过 |
| `failed` | 至少一个阶段与期望不符 |
| `partial` | 只有 `waiting`，没有失败，也没有被证明通过；不能当通过 |
| `error` / `cancelled` | 基础设施或显式中止；先看错误，不要改写期望 |

证据位置：

- `runs/tester/<batchId>.json`：批次逐项阶段、期望与实际、报告字段。
- `runs/<runId>/wire.jsonl`：每一跳原始报文；协商与发送问题以这里为准。
- 报告里的 wire 证据必须逐帧原文，不要截断。

### 9. 记录并提交

- 批次跑完后记录 batch id 和失败项对应的 run id；现场问题按 `docs-local/*.md` 的格式回报。
- 提交只加自己的文件，提交信息用 `type(scope): subject`，必须带 `-s`（DCO）。
- 提交说明里写清：新增/修改了哪条用例、契约测试是否同步、离线结果、live 批次 id。

## 修改一条现有用例

先判断改的是哪一层，再按下表同步。不要只改 `user_input` 而留下旧的 `intent` / `task_t`。

| 改动 | 必须同步 | 注意 |
|---|---|---|
| `user_input` | `expect.intent`、`task_t`、`negotiation`、`slot_errors`、`blocked_followup.input` | 重新跑 live；旧期望不能代表新请求 |
| `validate` | 文件名后缀、`validate_label`、`send`、`final_state` | 从 blocked 改成 pass 时删除 `slot_errors` 和 `blocked_followup`，或改成对应形态 |
| `operation` | 文件名后缀、`intent.Operation type`、`task_t` 的 Operation Type | Modify 需要基线 Task；不要拿 Create 的期望套 Modify |
| `negotiation.expected` / `expected_rounds` | `rounds` 长度、`kinds`、A2A-T 固定 ID 集 | 轮数不一致契约测试直接报错 |
| `name` / `dimension` / `tags` | 顶层契约 | `dimension` 必须是 7 个固定值之一；`name.en` 不能含中文 |
| `known_issue` | 无运行影响 | 只能写 `null` 或非空字符串；它不会跳过用例 |
| `runner` / `assert` | 不要改 | 这是批次和判定的公共开关 |

修改协商期望时，先看 wire 里服务端的实际问法，再决定是“期望漏了业务事实”还是“服务端问错了”。
期望匹配的是 `##` 小节顺序和业务事实，不比较逐字措辞；同一轮允许写多个备选报文。

## 删除一条用例

1. 删除 `cases/<file>.yaml`。
2. 把 `EXPECTED_CASE_COUNT` 减 1。
3. 如果该 ID 在 `A2AT_NEGOTIATION_IDS` 或 `A2A_NO_NEGOTIATION_IDS` 中，一并移除。
4. 不重排其他用例的 ID 和文件名，也不复用这个 ID。
5. 跑离线门禁；再用 `POST /api/tester/catalog/reload` 确认 `removed` / `count` 符合预期。

## 可选期望块

### `slot_errors`

只用于 `validate: blocked` 的 A2A-T 用例，描述拦截请求必须报出的 slot 错误。

```yaml
slot_errors:
  mode: any                     # any（默认）| cover
  expect:
    - code: slot.constraint_violated
      contains: [gain, 增益]     # 名称/消息/facts 任一命中即可
      facts: { actual: "20" }    # facts 子集匹配
    - slot.not_provided          # 只写 code 的简写
```

- `any`：任一观测错误匹配任一期望即通过；`cover`：每个观测错误都必须被覆盖，且至少观测到一个。
- `slotName` / `message` 是模型渲染的、随语言变化，通常优先用 `code` + `contains` + `facts`。
  只有确实要冻结现场原文时才写精确的 `slotName` / `message`。
- 空列表表示“没有期望”，不是“必须没有错误”。

### `negotiation.messages`

只描述每轮可接受的服务端报文，不改变 `expected` / `expected_rounds` 的判定。

```yaml
negotiation:
  expected: true
  expected_rounds: 2
  messages:
    - - "## Feasibility Negotiation\n...备选 1..."
      - "## Feasibility Negotiation\n...备选 2..."
    - - "## Feasibility Negotiation\n..."
```

- 外层下标是轮次（1-based），内层是这一轮的备选；多轮必须嵌套。单轮可以写平铺字符串列表，
  但平铺列表不能用于多轮用例。
- 比较规则：按 `##` 小节顺序查找；每个期望小节里的业务事实必须出现在观测小节里；措辞不逐字比较。
  纯文本期望（如 A2A 问题）按事实或关键词包含判定。
- 外层轮数必须等于 `expected_rounds`，否则契约测试直接报错。

### `blocked_followup`

只用于 blocked 的 A2A-T 用例。原始请求按 record-only 记录，只有 `validate: blocked` 参与判定；
补充请求按用例的 `intent` / `task_t` / `negotiation` 期望判定，派生时自动改成 `validate: pass`、
`send: true`、`final_state: task_completed`。

```yaml
blocked_followup:
  input: |-
    拦截后实际发送的补充请求。
  expect: {}        # 可选：对派生文档的部分覆盖
  assert: {}        # 可选：对派生断言的部分覆盖
```

原始请求没有被拦截时，补充请求不会执行，`followup_skipped` 为 true，用例按“记录”通过；这是设计
行为，不要为了让它跑而改门槛。拦截后补充请求仍失败，问题在补充请求的期望或实现，不在拦截本身。

### `client_conditions`

用例级的自然语言条件，只给 live 决策使用，不是 `expect` 的一部分，也不产生断言。适合表达
operator 原文没有明说、但客户端已知的边界（例如停电从 12:00 开始、持续 4 小时）。不要用它补
Task-T 的业务值，Task-T 仍然只来自 operator 原文。

## 验证与失败归类

一次完整的维护闭环：

```mermaid
flowchart LR
  A[改 YAML] --> B[离线契约测试]
  B --> C[单用例 live 探针]
  C --> D[批次 accepted]
  D --> E[报告 + wire 核对]
  E -->|期望错| A
  E -->|实现错| F[修 SDK / 服务端]
  F --> C
```

| 现象 | 先查 | 处理 |
|---|---|---|
| 契约测试红 | 文件名后缀、ID 计数、意图键顺序、Task-T 小节、可选块形状 | 改 YAML 或同步契约测试；不要删断言 |
| live 探针 `task_t` 差异 | 实际与期望的 section diff；同一请求再跑一次是否稳定 | 期望错就改期望；模型/实现错就修代码，不冻结错误输出 |
| 批次 `send` / `negotiate` 失败 | `wire.jsonl` 的请求与服务端问题；期望的业务事实 | 期望漏事实就补；服务端/决策错就修实现 |
| blocked 用例的补充请求没跑 | 原始请求的实际 `validate` 是否为 `pass` | 门槛没命中，用例按记录通过；不要强推 follow-up |
| `partial` | 哪个阶段是 `waiting`；run 是否仍在 WORKING | 它不是通过；按长任务/下游状态继续排查 |
| `error` | 模型端点、超时、环境配置 | 先恢复基础设施再重跑，不要改语料掩盖 |

一条硬规则：**不要为了让用例变绿改期望**。先用报告和 wire 区分“期望写错”“模型输出错”“实现错”，
再决定改哪一层。语料是验收契约，不是模型输出的镜像。

## 提交前检查清单

- [ ] 文件名后缀与 `validate`、`operation` 一致。
- [ ] 11 个意图键顺序正确，`operation` 与 `Operation type` 一致。
- [ ] Task-T 8 个小节齐全，业务槽位来自 operator 原文。
- [ ] `expected_rounds == len(rounds)`；A2A-T 协商 ID 集已同步。
- [ ] 新增/删除用例已同步 `EXPECTED_CASE_COUNT` 和固定 ID 集。
- [ ] `pytest tests/testing/corpus -q` 全绿。
- [ ] live 单用例探针或批次已跑，并记录 batch id / run id。
- [ ] 只暂存自己改的文件；提交带 `-s`。
