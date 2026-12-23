# LangSmith 全量上报与 per-run 深链

[English](langsmith-tracing.md)

本文是样例运行信封、A2A-T SDK 协议 span 以及 tester trace 读回在 LangSmith 上的集成契约。
它也记录了与“仍然把旧 Langfuse 导出器指向 LangSmith OTLP 端点”的分支合并时必须做的清理。

## 1. 默认启用项

- `A2AT_SAMPLE_TRACE_BACKEND=langsmith`（默认）：样例自身的运行信封由
  `infra/tracing/langsmith.py` 经 `infra/tracing/factory.py` 导出。
- `A2AT_SAMPLE_TRACE_BACKEND=langfuse`：旧的 Langfuse 导出器仍可选择，但不再用于向
  LangSmith 上报。
- `A2AT_SAMPLE_TRACE_SOURCE=local`（默认）：只导出样例运行信封。设成 `both` 才额外上报
  A2A-T SDK 的协议/决策 span；`local` 不会上报 SDK span。
- `A2AT_SAMPLE_TRACE_SPAN_LEVEL=phase`（默认）：导出运行信封（`trace · …`、`run opened`、
  `run · …`、`creation · …`）以及所有 phase carrier。`full` 还会导出 `phase · …` 和
  `round …` 容器 span；`minimal` 只保留始终导出的 carrier。
- tester 读回在 LangSmith 后端下走 `console/tester/langsmith_export/`；旧后端继续使用
  `console/tester/langfuse_export/`。

## 2. 端点、鉴权与落库归属

导出器发送 OTLP/HTTP protobuf trace 到：

```text
LANGSMITH_ENDPOINT + /otel/v1/traces
```

`LANGSMITH_ENDPOINT` 默认 `https://api.smith.langchain.com`；配置完整地址
`https://api.smith.langchain.com/otel/v1/traces` 也可以。

请求头：

| 头 | 值 | 作用 |
|---|---|---|
| `x-api-key` | `LANGSMITH_API_KEY` | LangSmith 鉴权；不要使用 Langfuse Basic 鉴权。 |
| `X-Tenant-Id` | `LANGSMITH_WORKSPACE_ID` | 当 key 不是绑定单一 workspace 时指定 workspace。 |
| `Langsmith-Agent-Id` + `Langsmith-Agent-Environment` | `LANGSMITH_AGENT_ID` + `LANGSMITH_AGENT_ENVIRONMENT` | agent 方式的目标归属。 |
| `Langsmith-Project` | `LANGSMITH_PROJECT`（默认 `default`） | project 方式的目标归属。 |

当两个 agent 变量都设置时优先使用 agent 方式，否则发送 `Langsmith-Project`。
**不要在同一请求里同时发送 agent 头和 `Langsmith-Project`**：LangSmith 会拒绝这种组合。
只带 `x-api-key` 时没有明确归属，LangSmith 可能按 resource 的 `service.name` 自动建 session
（例如 `ran-energy-saving-sample`），而不是落到配置的 project。

蓝区当前部署示例（已省略 key）：

```text
A2AT_SAMPLE_TRACE_BACKEND=langsmith
LANGSMITH_API_KEY=<tracing key>
LANGSMITH_ENDPOINT=https://api.smith.langchain.com
LANGSMITH_WORKSPACE_ID=d93d4698-f1e2-4973-b80f-3c7ea0ebfba3
LANGSMITH_AGENT_ID=default
LANGSMITH_AGENT_ENVIRONMENT=production
A2AT_SAMPLE_LANGSMITH_PROJECT_ID=8d759149-d046-4a74-a14e-2c022dab1130
A2AT_SAMPLE_LANGSMITH_UI_BASE_URL=https://smith.langchain.com/o/d93d4698-f1e2-4973-b80f-3c7ea0ebfba3/projects/p/8d759149-d046-4a74-a14e-2c022dab1130
```

如果使用本地 HTTP 代理，代理必须原样转发 `x-api-key`、`X-Tenant-Id`、
`Langsmith-Agent-Id`、`Langsmith-Agent-Environment`（或 `Langsmith-Project`）。只保留
`x-api-key` 的代理会丢掉目标归属，重现自动 session 问题。把 `LANGSMITH_ENDPOINT` 指向只代理
OTLP 的本地地址也会影响 REST 深链解析；见第 4 节。

## 3. 信封格式

### 3.1 Resource 与 scope

- Resource：`service.name = ran-energy-saving-sample`
- Instrumentation scope：`ran_energy_saving.trace`
- 传输：OTLP/HTTP protobuf，默认 gzip；`BatchSpanProcessor` 的批量大小为
  `LANGSMITH_FLUSH_AT`（默认 `4`），run 结束时显式 flush。
- 所有身份字段由导出器写入；导出是 best effort，失败不会改变 run 结果。导出失败会记录到
  run snapshot（`status`、`warning`、`lostSpans`）。

### 3.2 Span 树

```text
trace · <scenario> · <protocol>    根锚点（真正的根 span，零时长，langsmith.span.kind=chain）
└─ run opened                       零时长阶段锚点
   ├─ run · <scenario> · <protocol>  运行主体（最终 output/status）
   ├─ creation · <scenario> · <protocol>  creation 阶段容器
   └─ observation spans             phase carrier、协商轮次、LLM/tool/intent span
```

修正链（workflow chain）使用 `workflow · <scenario> · <protocol>` 作为根锚点，而不是
`trace · …`。根锚点的 OTel span id 会持久化为 `workflow_root_span_id`，重试时复用同一锚点，
保证仍落在同一条 LangSmith trace 上。

trace 显示名是 `langsmith.trace.name = "<scenario> · <protocol>"`（例如 `night · pure` 或
`night · a2a`）。名称里的中点 `·` 是合法的；蓝区导出器写入 `langsmith.trace.name`，而不是
`langfuse.trace.name`。

### 3.3 必需的 LangSmith 属性

根锚点 / run span：

```text
langsmith.trace.name = "<scenario> · <protocol>"
langsmith.span.kind = "chain"
langsmith.trace.session_id = "<chainId 或 conversationId>"
langsmith.metadata.runId / scenario / chainId / parentRunId / conversationId /
language / mode / protocol / transport / discovery / intentMode /
modelMode / modelLabel / runMode / sourceKind / caseId / caseName /
batchId / receivedAt / userRequest / requestRole
```

observation span：

```text
langsmith.span.kind = "llm" | "tool" | "chain"
langsmith.metadata.<field> = value
input.value / output.value                 当 A2AT_SAMPLE_LANGSMITH_CAPTURE_CONTENT=true
gen_ai.operation.name = "chat"             LLM span
gen_ai.request.model / gen_ai.response.model
gen_ai.usage.input_tokens / gen_ai.usage.output_tokens / gen_ai.usage.total_tokens
gen_ai.usage.cache_read.input_tokens
```

错误会设置 OTel status `ERROR` 和 `langsmith.metadata.error`。

### 3.4 Trace 与 span id

报文里的 id 必须是标准 OTel id：16 字节 trace id 和 8 字节 span id。不要把 32 字符 ASCII
字符串作为 trace/span id 发送；LangSmith 会把它转成类似
`33323763-6265-3961-3139-643534636537` 的 ASCII 派生 run UUID。

LangSmith 按如下规则把根 OTel span id（16 位十六进制）映射为根 run UUID：

```text
00000000-0000-0000-<span_id[0:4]>-<span_id[4:16]>
```

样例的 chain `trace_id` 仍是用于传播的 32 位十六进制 W3C trace id；上面这个 LangSmith run
UUID 是 run snapshot 暴露的 `traceId`。workflow chain 复用根锚点，因此其 LangSmith run
UUID 在重试间保持稳定。

## 4. Per-run 深链

不使用 `{traceId}` URL 模板，也不按自定义业务属性反查。

1. 导出器记录根锚点 span id（`snapshot.workflowRootSpanId` 是原始 16 位十六进制），并把派生
   的 LangSmith 根 run UUID 暴露为 `snapshot.traceId`。
2. 客户端用同一套 LangSmith 凭证解析可点击链接：

   ```text
   GET <LANGSMITH_ENDPOINT>/api/v2/runs/<root_run_id>/url
       ?project_id=<project_id>&trace_id=<trace_id>
   ```

   返回的 URL 形如：

   ```text
   https://smith.langchain.com/o/<org>/projects/p/<project_id>/trace/<trace_id>/run/<root_run_id>
   ```

3. 如果 API 暂不可用或 trace 尚未被 LangSmith 摄取（摄取是异步的），回退为：

   ```text
   A2AT_SAMPLE_LANGSMITH_UI_BASE_URL + /trace/<trace_id>/run/<root_run_id>
   ```

   `A2AT_SAMPLE_LANGSMITH_UI_BASE_URL` 要配置成完整的项目地址（以 `/projects/p/<id>` 结尾），
   而不是 `/o/<org>/a/<agent>`。

4. `project_id` 来自 `A2AT_SAMPLE_LANGSMITH_PROJECT_ID`；否则通过 `/api/v1/agents`
   （agent id + environment -> `tracer_session_id`）或
   `/api/v1/sessions?name=<project>&limit=1` 解析。

链接在 run 开始时异步解析一次，run 结束时再解析一次，更新 run snapshot
（`langfuse.url`、`langfuse.backend = "langsmith"`）并广播给 UI。`langfuse.url` 就是
`/api/runs/{id}` 和 tester 返回的链接。该后端下 UI 文案显示 `Open in LangSmith`，只有旧
snapshot 才回退到 `Open in Langfuse`。

## 5. 黄区合并清单

本提交之前，已推送代码里没有 LangSmith 信封实现。仍然把 `infra/tracing/langfuse.py` 指向
LangSmith 的分支发送的是 Langfuse 属性（`langfuse.trace.name`、`langfuse.observation.type`
等）且只有 `x-api-key`，信封无法作为 LangSmith trace 正常落库。同步本分支后：

1. 以 `A2AT_SAMPLE_TRACE_BACKEND=langsmith` 和第 2 节的 `LANGSMITH_*` 变量运行，并删除
   Langfuse 硬发 LangSmith 的临时配置：

   ```text
   LANGFUSE_BASE_URL=...
   LANGFUSE_OTEL_TRACES_EXPORT_PATH=otel/v1/traces
   A2AT_SAMPLE_LANGSMITH_TRACE_URL=...
   A2AT_SAMPLE_SDK_OTLP_HEADERS=...
   ```

2. 去掉黄区本地提交，改用蓝区等价实现：

   | 旧本地改动 | 替代实现 |
   |---|---|
   | SDK OTLP header 覆盖 | `infra/tracing/sdk.py` 按 LangSmith 配置派生 endpoint 和 headers |
   | 给 Langfuse 导出器合并显式头 / 改导出路径 | `infra/tracing/langsmith.py` + `factory.py` |
   | UI 改名 + `A2AT_SAMPLE_LANGSMITH_TRACE_URL` | `traceBackend` 界面文案 + `A2AT_SAMPLE_LANGSMITH_UI_BASE_URL` 与 URL API |
   | 终点快照套 URL 模板 | 结束时 `snapshot(resolve_url=True)` |

3. 只有在需要 SDK 协议 span 时才保留 `A2AT_SAMPLE_TRACE_SOURCE=both`。`local` 下 SDK 有意
   不上报，但样例信封仍正常上报。SDK 使用 `<LANGSMITH_ENDPOINT>/otel` 作为 base 和同一套
   LangSmith 头。需要 tester 服务端 token 列时，服务端 SDK span 保持既有的
   `OTEL_SERVICE_NAME=a2a-t-server` 约定。

4. 判断 trace 缺失前先等 LangSmith 摄取完成（实测约 2.5 分钟）。tester 读回会把尚未稳定的
   结果缓存为 unsettled，并在下次读取时刷新。

## 6. 验证参考

- run snapshot 字段：`langfuse.backend`、`langfuse.traceId`、`langfuse.workflowRootSpanId`、
  `langfuse.url`、`langfuse.status`、`langfuse.warning`、`langfuse.exportedSpans`、
  `langfuse.deliveredSpans`、`langfuse.lostSpans`。
- tester 读回调 `GET /api/v2/traces/<trace_id>/runs`（不可用时回退 legacy v1）；缓存为兼容
  旧实现仍放在 `runs/<runId>/langfuse-export/metrics.json`，并记录 `backend`，LangSmith 与
  Langfuse 缓存不共用。
- 单元测试：`tests/infra/tracing/test_langsmith_tracing.py`、
  `tests/infra/tracing/test_trace_factory.py`、`tests/console/tester/test_langsmith_export.py`。
- 2026-12-22 只读实测确认：在已配置 project 上 `/api/v1/runs/query` 和
  `/api/v2/runs/<id>/url` 均可正常调用；项目里同时存在 `run · …` / `night · …` span 和旧
  Langfuse 硬发方案留下的 ASCII id 记录。

## 7. tester 报表 trace 指标列

tester 报表只保留一种导出：`GET /api/tester/batches/<batch_id>/export.xlsx`（已移除
`export.json`）。其中的 17 个 trace 指标列按配置的 trace 后端读取；列布局和 fail-open 行为与
后端无关。

- `A2AT_SAMPLE_TRACE_BACKEND=langsmith`（默认）走 `console/tester/langsmith_export/`。
  Langfuse 路径（`console/tester/langfuse_export/`）仍可选择，但绝不与 LangSmith 的凭据、
  端点或属性混用。
- LangSmith 读回优先请求 v2 trace 端点并带自动 400 天时间窗，按 run id 去重、5000 行封顶
  （截断时记 warning）；遇到 `400/404/405/422/501` 回退 legacy `POST /api/v1/runs/query`。
  鉴权与网络错误不会被回退隐藏。
- project 解析顺序：`A2AT_SAMPLE_LANGSMITH_PROJECT_ID` → agent addressing（`/api/v1/agents`）
  → project 名（`/api/v2/sessions`，不可用回退 `/api/v1/sessions`，只接受精确名称；UUID
  直接使用）。
- 若 snapshot 里的 trace id 是 OpenTelemetry 32 位十六进制 id 而不是 LangSmith trace id，
  读回会通过一次 `POST /api/v2/runs/query`（过滤 `metadata.OTEL_TRACE_ID`，已知项目时限定
  在该项目）解析出真正的 LangSmith trace 后再拉取。若给的是子 run id，则先经
  `GET /api/v1/runs/<id>`（可回退 `/api/v2/runs/<id>?project_id=...`）拿到其 trace id。
  也支持 UI URL（含 `?traceId=` 与 project hint）。
- 原始 LangSmith run（v1/v2 形态）先映射为 vendored observation 行，再由
  `console/tester/langfuse_export/metrics.build_metrics` 计算 A2A token/协商指标。metadata
  合并 `extra.metadata` 与顶层 `metadata`；父节点/trace id 支持
  `parent_run_id`/`parent_run_ids`/`dotted_order` 回退。
- 服务端 span 的识别范围是 `scope.name` / `resourceAttributes.service.name` /
  `otel.resource.service.name` 中包含 `a2a-t-server` 或 `ran-energy-saving-agent*`（Issue #17）；
  服务端 `SendMessage*` 行映射为 `AGENT` 且 `side=server`。prompt input 只解析一次
  （Issue #16）；当 `SendMessage` 父级下的 `SendMessage-pushNotification` /
  `SendMessage-negotiation` 子 generation 有真实用量时计子级、跳过父级估算值（与真实 LLM
  调用一致）。
- 已结算缓存只有在 `cacheVersion` 和 `backend` 都匹配时才会命中；切换后端会重新抓取，不会
  误用另一后端的指标。
