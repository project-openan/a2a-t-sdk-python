# Trace, wire evidence and metrics

The sample keeps three kinds of evidence for a run: raw wire frames, a JSON span
timeline, and optional OTel export to Langfuse. All three are best effort: a write or
export failure is logged and never changes the protocol result.

## 1. What is recorded where

| Surface | Producer | Location | Purpose |
|---|---|---|---|
| Raw exchange | `ossagent/runtime/ems_client.py`, `ossagent/runtime/wire_log.py` | `runs/<runId>/wire.jsonl` | every request/response frame, for field diagnosis |
| Rejected frames | `ossagent/runtime/ems_client.py` | `runs/<runId>/wire-error.jsonl` | frames rejected before they reach `wire.jsonl` |
| Local server spans | `shared/trace.py` (`FileTraceEmitter`) | `runs/<runId>/server-trace.jsonl` | reference-server timeline in CLI mode |
| UI timeline spans | `shared/trace.py` (`record_span` / `emit_span`) | in memory, or a persisted reconstruction; served by `/api/runs/<runId>/trace.json` | Web UI run timeline |
| Run metrics | `ossagent/runtime/run_metrics.py` | `runs/metrics/run-metrics.jsonl` | tokens, latency, negotiation, accuracy summary |
| Prometheus metrics | `shared/metrics.py` | `GET /metrics` on each process | in-memory counters and summaries, scraped per process |
| Langfuse export | `shared/langfuse_tracing.py` | Langfuse | optional OTLP export of run/phase/round spans |

The UI timeline uses the sample's own JSON span envelope, not OpenTelemetry. Real OTel
spans exist only in the Langfuse exporter and in the A2A-T SDK observability layer when
`A2AT_SAMPLE_TRACE_SOURCE=both`.

`server-trace.jsonl` exists only when the reference server writes spans through
`FileTraceEmitter` (CLI mode). In UI mode the server POSTs spans to
`/api/runs/<runId>/trace` instead, and a vendor run has no local server at all.

## 2. Span producers

| Producer | Module | Span |
|---|---|---|
| ADK model turns (decision and intent) | `shared/adk_tracing.py` (`TracingLlm`, `TracePlugin`) | one `llm` span per model turn, one `tool` span per tool call |
| SDK structured calls | `shared/traced_llm.py` | one `llm` span per `LLMClient.structured` call: Task-T slot extraction, validation, Negotiation-T extraction |
| EMS transport | `ossagent/runtime/transport/helpers.py` | `transport` spans (token, stream open, poll), exported only at `full` level |
| Reference server execution | `testing/mock_ran_agent/server_executor.py` | `execution`, `tool`, `llm`, cancelled |
| Reference server request/stage/validation | `testing/mock_ran_agent/request_trace.py` | `request`, `stage`, `validation`, `question`, `answer` |
| Reference server pre-task negotiation | `testing/mock_ran_agent/pre_task_negotiation.py` | `negotiation_started` |
| OTel vendor request child | `shared/trace_propagation.py`, `shared/langfuse_tracing.py` | one child span per outbound vendor request |
| SDK protocol spans (`both` mode) | `shared/sdk_observability.py`, `ossagent/runtime/assembly/observed.py` | `a2at_client_call` CLIENT span per send, LINK span per push |

The deterministic client flow (`ossagent/runtime/client_flow.py`) records transcript
events, not spans; it is visible in the UI timeline through those events.

## 3. Identity and propagation

Two trace contexts coexist and must not be merged:

- **Local A2A hops** (`UI → reference server`) share the run's trace and carry
  `traceparent`, `x-a2at-run-id`, `x-a2at-conversation-id`, `x-a2at-user-id`,
  `x-a2at-downstream-trace-id`, `x-a2at-workflow-trace` and `x-a2at-decision-mode`
  (`shared/trace_propagation.py`).
- **The vendor EMS hop** carries only `traceparent`, plus auth and A2A headers
  (`ossagent/runtime/ems_client.py`). No run/conversation header is sent to the vendor.

The vendor trace id is deliberately separate from the local OTel trace. It defaults to
the downstream trace id, then the run id, then a generated value. The downstream trace id
is kept stable across retries so the vendor sees one trace per work order.

When `A2AT_SAMPLE_TRACE_SOURCE=both` and the protocol is A2A-T, `_SdkObservedTransport`
opens the SDK `a2at_client_call` span and binds its `traceparent` for the duration of the
send. The vendor request then joins that span, so the vendor's SERVER span nests under the
SDK CLIENT span. Token, list and cancel calls name their own vendor span instead.

`taskId` and `contextId` are not transport headers: they travel in the A2A message and are
used to attribute webhook pushes (`ossagent/runtime/transport/webhook.py`).

## 4. Wire evidence

- Frames are written verbatim; only credentials are redacted. The wire writers do not
  truncate bodies.
- The wire inspector (`GET /api/runs/<run_id>/wire`) returns every frame from
  `wire.jsonl` and the legacy `wire-oss.jsonl`; it does not cap the frame list.
- A push that repeats a message id already seen in the synchronous reply is still written
  to `wire.jsonl` with `dropped="duplicate"` and then ignored. The reply itself is never
  dropped.
- Span payloads are capped at 256 KiB (head/tail 8 KiB with a `_traceTruncated` marker).
  This applies to `server-trace.jsonl` and UI-ingested spans, not to `wire.jsonl`.

The tester workbook has an Excel per-cell limit (32,000 characters). When a cell exceeds
it, the complete frame-by-frame JSON moves to the `Interaction messages` sheet, one frame per
row; only a single oversized frame is split. See `TESTER-ARCHITECTURE.md`.

## 5. Run metrics

`ossagent/runtime/run_metrics.py` builds one document per run and the run manager appends
it to `runs/metrics/run-metrics.jsonl` after the run finishes:

- tokens and call counts split by prompt / completion / cache hit;
- latency split into model, tool and orchestration time;
- `negotiation`: rounds, messages, observed sequence, outcome;
- `accuracy`: `finalState`, `sequence` (A2A-T only), `rounds`, `target`, `report`.

For a real EMS run the manager blanks the expected sequence and negotiation target, so
accuracy reduces to the terminal state and report presence. Nothing in the sample reads
this file back; the tester's metric columns come from Langfuse (§6).

Each process also exposes Prometheus text at `GET /metrics` (`shared/metrics.py`). The
registry is in-memory and local to the process, so a deployment scrapes the Web UI and the
reference server separately:

| Metric | Type | Meaning |
|---|---|---|
| `a2at_client_runs_total` | counter | client runs by terminal status and final state |
| `a2at_client_runs_in_flight` | gauge | client runs executing in this process |
| `a2at_client_run_duration_seconds` | summary | end-to-end run duration |
| `a2at_negotiation_rounds_total` | counter | negotiation messages by side and round |
| `a2at_server_tasks_total` | counter | reference-server task executions by terminal state |

## 6. Langfuse

Export is optional. It is active only when `A2AT_SAMPLE_LANGFUSE_ENABLED` is not false and
both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set. Without them, or when the
`langfuse` package is missing, exporter creation returns None and every export is a no-op.

| Key | Effect |
|---|---|
| `A2AT_SAMPLE_TRACE_SPAN_LEVEL` | `full`, `phase` (default) or `minimal`; selects which span kinds are exported. Markdown timeline in the UI is unaffected. |
| `A2AT_SAMPLE_LANGFUSE_CAPTURE_CONTENT` | whether prompt/response content is attached to spans |
| `A2AT_SAMPLE_LANGFUSE_ENVIRONMENT` | Langfuse environment tag |
| `LANGFUSE_BASE_URL` | Langfuse host for the exporter |

The tester reads its metric columns through the vendored `langfuse_export` reader, not
through `run-metrics.jsonl`. Each run caches the result at
`runs/<runId>/langfuse-export/metrics.json`. Missing credentials, HTTP 429 or a network
error leave the cells empty and add a note to the report.

## 7. Retention

| Key | Default | Meaning |
|---|---:|---|
| `A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS` | 7 (code); 14 in `env.example` | keeps decision-agent sessions; the sweep skips sessions of runs still running |
| `A2AT_SAMPLE_TASK_RETENTION_DAYS` | 7 | recovery window for a `running` run whose owning process died; not terminal-task retention, and not listed in `env.example` |

`runs/<runId>/` files and the SQLite stores are the durable evidence. SQLite keeps
queryable state and the negotiation audit; it does not store full prompts.

## 8. Debugging entry points

| Need | Where |
|---|---|
| What was sent and received | `runs/<runId>/wire.jsonl`; inspect rejected frames in `wire-error.jsonl` |
| Which step failed | `GET /api/runs/<runId>/trace.json` for the UI timeline |
| Reference-server detail | `runs/<runId>/server-trace.jsonl` (CLI mode) |
| Tokens / latency / accuracy | `runs/metrics/run-metrics.jsonl` |
| Tester metric columns | `runs/<runId>/langfuse-export/metrics.json` and the report notes |
| Live counters | `GET /metrics` on the Web UI and reference-server processes |

There is no metrics console in this delivery; `/metrics` is Prometheus text for scraping,
not a run history.
