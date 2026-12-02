# 用例语料与测试台

`testing/corpus` 是 `/tester` 的用例层：用例语料、期望、判定与报告。它不包含独立控制台；标注、审核、
协议对比和 observe 控制台不在交付范围内。

## 目录

| 路径 | 内容 |
|---|---|
| `cases/*.yaml` | 用例语料（输入、期望、runner 配置），也是唯一来源 |
| `catalog.py` | 加载用例、按协议投影 |
| `expectations.py` | 期望解析与断言匹配 |
| `compare.py` | Task-T / 意图逐字段对比 |
| `intent_schema.py` | 11 个意图键的结构契约（期望与下游观察值共用） |
| `conditions.py` | 客户端条件 |
| `ossagent/decision/principles.py` / `principles.yaml` | 冻结的通用协商原则（OSS Agent 决策依据） |
| `runner.py` | SDK 阶段驱动 |
| `intent_judge.py` / `client_quality.py` | 确定性的意图/决策质量检查；语义项标记 unjudged |
| `followup.py` | 拦截后补充信息请求 |

`cases/*.yaml` 直接手工维护：没有生成器、没有 `--check`，改完跑
`tests/test_corpus_eval_cases.py` 校验数量、文件名契约与 schema 键。
文件名使用纯英文 `<id>-<slug>-[blocked|pass|pass-with-terminology]-[Create|Modify].yaml`；
`name` 为 `{zh, en}` 双语，catalog 在构建快照时按进程语言解析。

## 用例字段（摘要）

```yaml
id: 12
name:
  zh: 缺速率可协商
  en: Missing rate, negotiable
user_input: "..."
runner:
  scenario: night
expect:
  intent: { ... }
  protocols:
    a2a-t:
      task_t: { ... }
      negotiation: { expected: true, expected_rounds: 1, kinds: [information] }
      final_state: task_completed
assert:
  a2a-t: { task_t: true, negotiation: true }
```

- 用例中记录的协商答复（`expect.protocols.<protocol>.negotiation.rounds`）是**期望参考**，
  不是回放脚本；客户端始终使用 live 决策 agent。
- 真机 run 的 accuracy 只比较终态与报告是否存在；演示录制序列不参与评分。
- 拦截命中时，原始请求按 record-only 记录，不继续下发。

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

## 运行

在 Web UI 打开 `/tester`，选择用例与协议后启动批次；或使用批次 API：

```bash
curl -X POST http://127.0.0.1:8080/api/tester/batches \
  -H 'content-type: application/json' \
  -d '{"caseIds":[1,2],"protocols":["a2a-t"],"stopAfter":"accepted"}'
```

批次完成后导出 xlsx 报告；报告内的 wire 证据必须逐帧原文。

## 维护

- 新增/修改用例后，跑一遍离线单元测试与一次 live 探针，确认期望与模型行为一致。
- 不写死运维原文之外的业务值；Task-T 只来自 operator 原文。
