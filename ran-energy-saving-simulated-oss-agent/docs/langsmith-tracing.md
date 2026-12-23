# LangSmith trace export and per-run deep links

[中文版](langsmith-tracing.zh-CN.md)

This document is the integration contract for exporting the sample's run envelope, the A2A-T
SDK protocol spans and the tester's trace read-back to LangSmith. It also records the exact
cleanup expected when merging with a branch that still uses the legacy Langfuse exporter pointed
at a LangSmith OTLP endpoint.

## 1. What is enabled by default

- `A2AT_SAMPLE_TRACE_BACKEND=langsmith` (default): the sample's own run envelope is exported by
  `infra/tracing/langsmith.py` through `infra/tracing/factory.py`.
- `A2AT_SAMPLE_TRACE_BACKEND=langfuse`: the legacy Langfuse exporter remains selectable. It is
  not used for LangSmith ingestion.
- `A2AT_SAMPLE_TRACE_SOURCE=local` (default): only the sample's run envelope is exported.
  `both` adds the A2A-T SDK protocol/decision spans. `local` does not report SDK spans.
- `A2AT_SAMPLE_TRACE_SPAN_LEVEL=phase` (default): the run envelope (`trace · …`, `run opened`,
  `run · …`, `creation · …`) and every phase carrier are exported. `full` additionally exports
  the `phase · …` and `round …` container spans; `minimal` keeps only always-exported carriers.
- The tester read-back uses `console/tester/langsmith_export/` when the backend is LangSmith and
  keeps `console/tester/langfuse_export/` for the legacy backend.

## 2. Endpoint, authentication and destination routing

The exporter sends OTLP/HTTP protobuf traces to:

```text
LANGSMITH_ENDPOINT + /otel/v1/traces
```

`LANGSMITH_ENDPOINT` defaults to `https://api.smith.langchain.com`. The full URL
`https://api.smith.langchain.com/otel/v1/traces` is also accepted.

Required and optional headers:

| Header | Value | Purpose |
|---|---|---|
| `x-api-key` | `LANGSMITH_API_KEY` | LangSmith authentication. Do not use Langfuse Basic auth. |
| `X-Tenant-Id` | `LANGSMITH_WORKSPACE_ID` | Names the workspace when the key is not scoped to one workspace. |
| `Langsmith-Agent-Id` + `Langsmith-Agent-Environment` | `LANGSMITH_AGENT_ID` + `LANGSMITH_AGENT_ENVIRONMENT` | Agent-based workspace destination. |
| `Langsmith-Project` | `LANGSMITH_PROJECT` (default `default`) | Project-based workspace destination. |

Agent addressing wins when both agent variables are set; otherwise the exporter sends
`Langsmith-Project`. **Never send agent headers and `Langsmith-Project` in the same request**:
LangSmith rejects that combination. A request with only `x-api-key` has no explicit destination;
LangSmith may derive a session from resource `service.name` (for example
`ran-energy-saving-sample`) instead of landing in the configured project.

Current blue-zone deployment example (key intentionally omitted):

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

If a local HTTP proxy is used, it must forward `x-api-key`, `X-Tenant-Id`, `Langsmith-Agent-Id`
and `Langsmith-Agent-Environment` (or `Langsmith-Project`) unchanged. A proxy that keeps only
`x-api-key` removes the destination routing and reproduces the auto-session problem. Pointing
`LANGSMITH_ENDPOINT` at an OTLP-only proxy also affects REST URL resolution; see section 4.

## 3. Envelope format

### 3.1 Resource and scope

- Resource: `service.name = ran-energy-saving-sample`
- Instrumentation scope: `ran_energy_saving.trace`
- Transport: OTLP/HTTP protobuf, gzip by default, `BatchSpanProcessor` with
  `LANGSMITH_FLUSH_AT` (default `4`) spans per batch and an explicit flush at run finish.
- All identity fields are set by the exporter; the exporter is best effort and never changes a
  run result. A failed export is recorded in the run snapshot (`status`, `warning`, `lostSpans`).

### 3.2 Span tree

```text
trace · <scenario> · <protocol>     root anchor (true root, zero length, langsmith.span.kind=chain)
└─ run opened                        zero-length stage anchor
   ├─ run · <scenario> · <protocol>  run root (final output/status)
   ├─ creation · <scenario> · <protocol>  creation-stage container
   └─ observation spans             phase carriers, negotiation rounds, LLM/tool/intent spans
```

A correction/workflow chain uses `workflow · <scenario> · <protocol>` as its root anchor instead
of `trace · …`. The root anchor's OTel span id is persisted as `workflow_root_span_id`, so a retry
adopts the same anchor and stays on the same LangSmith trace.

The trace display name is `langsmith.trace.name = "<scenario> · <protocol>"` (for example
`night · pure` or `night · a2a`). Names containing the middle dot `·` are valid; the blue
exporter sets `langsmith.trace.name`, not `langfuse.trace.name`.

### 3.3 Required LangSmith attributes

Root anchor / run spans:

```text
langsmith.trace.name = "<scenario> · <protocol>"
langsmith.span.kind = "chain"
langsmith.trace.session_id = "<chainId or conversationId>"
langsmith.metadata.runId / scenario / chainId / parentRunId / conversationId /
language / mode / protocol / transport / discovery / intentMode /
modelMode / modelLabel / runMode / sourceKind / caseId / caseName /
batchId / receivedAt / userRequest / requestRole
```

Observation spans:

```text
langsmith.span.kind = "llm" | "tool" | "chain"
langsmith.metadata.<field> = value
input.value / output.value                 when A2AT_SAMPLE_LANGSMITH_CAPTURE_CONTENT=true
gen_ai.operation.name = "chat"             LLM spans
gen_ai.request.model / gen_ai.response.model
gen_ai.usage.input_tokens / gen_ai.usage.output_tokens / gen_ai.usage.total_tokens
gen_ai.usage.cache_read.input_tokens
```

Errors set OTel status `ERROR` plus `langsmith.metadata.error`.

### 3.4 Trace and span ids

All ids on the wire are standard OTel ids: a 16-byte trace id and an 8-byte span id. Do not send
32-character ASCII strings as trace/span ids; LangSmith converts them into ASCII-looking run
UUIDs such as `33323763-6265-3961-3139-643534636537`.

LangSmith maps a root OTel span id (`<16 hex>`) to its root run UUID as:

```text
00000000-0000-0000-<span_id[0:4]>-<span_id[4:16]>
```

The sample's chain `trace_id` remains the 32-hex W3C trace id used for propagation; the
LangSmith run UUID above is the `traceId` exposed in the run snapshot. A workflow chain reuses
its root anchor, so the LangSmith run UUID is also stable across retries.

## 4. Per-run deep links

There is no `{traceId}` URL template and no reverse lookup by a custom business attribute.

1. The exporter records the root anchor span id (`snapshot.workflowRootSpanId` is the raw
   16-hex id) and exposes the derived LangSmith root run UUID as `snapshot.traceId`.
2. The client resolves the clickable URL with the same LangSmith credentials:

   ```text
   GET <LANGSMITH_ENDPOINT>/api/v2/runs/<root_run_id>/url
       ?project_id=<project_id>&trace_id=<trace_id>
   ```

   The response URL has the form:

   ```text
   https://smith.langchain.com/o/<org>/projects/p/<project_id>/trace/<trace_id>/run/<root_run_id>
   ```

3. If the API cannot be reached or the run is not visible yet (LangSmith ingestion is
   asynchronous), the fallback is:

   ```text
   A2AT_SAMPLE_LANGSMITH_UI_BASE_URL + /trace/<trace_id>/run/<root_run_id>
   ```

   Set `A2AT_SAMPLE_LANGSMITH_UI_BASE_URL` to the full project URL ending in `/projects/p/<id>`,
   not to `/o/<org>/a/<agent>`.

4. `project_id` comes from `A2AT_SAMPLE_LANGSMITH_PROJECT_ID`; otherwise it is resolved through
   `/api/v1/agents` (agent id + environment -> `tracer_session_id`) or
   `/api/v1/sessions?name=<project>&limit=1`.

The URL is resolved asynchronously once when the run starts and again when it finishes, updates
the run snapshot (`langfuse.url`, `langfuse.backend = "langsmith"`) and is broadcast to the UI.
`langfuse.url` is what `/api/runs/{id}` and the tester return. The UI labels the link
`Open in LangSmith` for this backend (falling back to `Open in Langfuse` only for legacy
snapshots).

## 5. Yellow-zone integration checklist

The LangSmith envelope implementation is not present in commits before this change. A branch
that still points `infra/tracing/langfuse.py` at LangSmith sends Langfuse attributes
(`langfuse.trace.name`, `langfuse.observation.type`, …) and only `x-api-key`, so the envelope
cannot land as a LangSmith trace. After syncing this branch:

1. Run with `A2AT_SAMPLE_TRACE_BACKEND=langsmith` and the `LANGSMITH_*` variables in section 2.
   Remove the Langfuse-to-LangSmith workaround:

   ```text
   LANGFUSE_BASE_URL=...
   LANGFUSE_OTEL_TRACES_EXPORT_PATH=otel/v1/traces
   A2AT_SAMPLE_LANGSMITH_TRACE_URL=...
   A2AT_SAMPLE_SDK_OTLP_HEADERS=...
   ```

2. Drop the yellow-zone local commits and use the blue-zone equivalents:

   | Old local change | Replacement |
   |---|---|
   | SDK OTLP header override | `infra/tracing/sdk.py` derives endpoint and headers from the LangSmith config |
   | Explicit header merge / export path on the Langfuse exporter | `infra/tracing/langsmith.py` + `factory.py` |
   | UI rename + `A2AT_SAMPLE_LANGSMITH_TRACE_URL` | `traceBackend` UI labels + `A2AT_SAMPLE_LANGSMITH_UI_BASE_URL` and the URL API |
   | Endpoint snapshot URL template | `snapshot(resolve_url=True)` at run finish |

3. Keep `A2AT_SAMPLE_TRACE_SOURCE=both` only when SDK protocol spans are required. With
   `local` the SDK is intentionally silent; the sample envelope still reports. The SDK uses
   `<LANGSMITH_ENDPOINT>/otel` as its base and the same LangSmith headers. For server-side SDK
   spans, keep the existing `OTEL_SERVICE_NAME=a2a-t-server` convention when tester
   server-token columns are expected.

4. Wait for LangSmith ingestion (observed around 2.5 minutes) before judging a trace missing.
   The tester read-back caches a not-yet-settled result as unsettled and refreshes it on the
   next read.

## 6. Verification reference

- Run snapshot fields: `langfuse.backend`, `langfuse.traceId`, `langfuse.workflowRootSpanId`,
  `langfuse.url`, `langfuse.status`, `langfuse.warning`, `langfuse.exportedSpans`,
  `langfuse.deliveredSpans`, `langfuse.lostSpans`.
- Tester read-back calls `GET /api/v2/traces/<trace_id>/runs` (with legacy v1 fallback); its
  cache is kept at `runs/<runId>/langfuse-export/metrics.json` for compatibility and records the
  `backend` so LangSmith and Langfuse caches are never shared.
- Unit coverage: `tests/infra/tracing/test_langsmith_tracing.py`,
  `tests/infra/tracing/test_trace_factory.py`, `tests/console/tester/test_langsmith_export.py`.
- Live read-only checks on 2026-12-22 confirmed `/api/v1/runs/query` and
  `/api/v2/runs/<id>/url` against the configured project; the project contained both
  `run · …` / `night · …` spans and the ASCII-id artifacts from the old Langfuse workaround.

## 7. Tester report trace columns

The tester report has one export format: `GET /api/tester/batches/<batch_id>/export.xlsx`
(`export.json` was removed). Its 17 trace metric columns are filled from the configured trace
backend; the column layout and fail-open behavior do not depend on the backend.

- `A2AT_SAMPLE_TRACE_BACKEND=langsmith` (default) reads through
  `console/tester/langsmith_export/`. The Langfuse path
  (`console/tester/langfuse_export/`) remains selectable but is never used with LangSmith
  credentials, endpoint or attributes.
- The LangSmith read-back tries the v2 trace endpoint first with the automatic 400-day window,
  deduplicates runs, caps at 5,000 rows (truncation warning) and falls back to the legacy
  `POST /api/v1/runs/query` endpoint on `400/404/405/422/501`. Authentication and network errors
  are never hidden by the fallback.
- The project is resolved from `A2AT_SAMPLE_LANGSMITH_PROJECT_ID`, then agent addressing
  (`/api/v1/agents`), then the project name via `/api/v2/sessions` with `/api/v1/sessions`
  fallback (exact name only; UUIDs are accepted).
- If the snapshot trace id is an OpenTelemetry 32-hex id rather than a LangSmith trace id, the
  read-back resolves it with one `POST /api/v2/runs/query` filtered on
  `metadata.OTEL_TRACE_ID` (scoped to the known project when available) and fetches the resolved
  LangSmith trace. A child run id is bootstrapped through `GET /api/v1/runs/<id>` (with a
  `/api/v2/runs/<id>?project_id=...` fallback) to learn its trace id. UI URLs are also accepted,
  including `?traceId=` and project hints.
- Raw LangSmith runs (v1 or v2 shapes) are mapped to the vendored observation-row shape, then
  `console/tester/langfuse_export/metrics.build_metrics` computes the A2A token/negotiation
  metrics. Metadata is merged from `extra.metadata` and top-level `metadata`; parent/trace ids
  fall back to `parent_run_id`/`parent_run_ids`/`dotted_order`.
- Server spans are recognized when `scope.name`, `resourceAttributes.service.name` or
  `otel.resource.service.name` contains `a2a-t-server` or `ran-energy-saving-agent*` (Issue #17);
  server `SendMessage*` rows map to `AGENT` and `side=server`. Prompt input is resolved once
  (Issue #16); when a nested `SendMessage-pushNotification` / `SendMessage-negotiation` generation
  reports usage under a `SendMessage` parent, the generation is counted and the parent estimate
  skipped (child-first, matching the real LLM call).
- A settled cache is served only when its `cacheVersion` and `backend` match; switching backends
  refetches instead of serving the other backend's metrics.
