# Langfuse metrics for the tester report

This package is a metrics-only Langfuse client used by `/tester`. It does one thing: turn one
Langfuse trace id into the metrics document the arbitration sheet consumes
(`console/tester/langfuse_columns.py`). It is not a general exporter — there is no CLI, no
transcript / raw-row / manifest / zip output, and no media download.

## API

```python
export_metrics(config, trace_id, *, run_id=None, expand_metadata=None)
    -> {"metrics": ..., "warnings": [...]}
```

- `export_metrics` writes nothing to disk and prints nothing; the caller turns the result into
  report cells and notes.
- A trace that cannot be found raises; the tester renders an empty cell and appends the warning.
- `trace_id` accepts a raw id or a Langfuse trace URL; the URL host becomes the fetch host.
- Response caching belongs to the caller: settled results are stored under
  `runs/<runId>/langfuse-export/metrics.json`, and a fetch taken too soon after the run finished is
  cached as unsettled and refreshed later.

## Modules

| File | Purpose |
|---|---|
| `config.py` | `Config` / `ConfigError` / `load_config` (credentials, host, proxy, TLS) |
| `client.py` | Basic-auth HTTP client with bounded retries and cursor pagination |
| `backend.py` / `backend_v4.py` | observations-first backend (`/api/public/v2/observations`, `/api/public/v3/scores`) |
| `normalize.py` | raw rows → observation tree, summary, scores, metadata-truncation detection |
| `metrics.py` | run-level token / negotiation / latency / interception metrics |
| `models.py` | the observation / score / summary models the paths above use |
| `export.py` | public entry: `export_metrics(...)` |

## Configuration

`Config` carries the host, the public/secret key pair, an optional proxy (mutually exclusive with
`no_proxy`), an optional CA bundle and an `insecure` switch. Keys are read from `LANGFUSE_*` flags,
the environment or `.env`; the caller resolves the precedence. Both keys are required.

## Backend

The deployment is Langfuse 5.x, i.e. the observations-first public API, so only
`backend_v4.V4Backend` is implemented. `backend.py` is the interface it satisfies.

## Token accounting

- Usage is read per generation row; `cachedInput` is a subset of the input tokens, reported
  separately and never added to the total.
- Prompt input is resolved once (OTel `input_tokens` → `usageDetails.input` when `inputUsage`
  is the `input + input_cached` aggregate → `inputUsage` → `input + input_cached`), so the cache
  is never added twice (Issue #16).
- A server `SendMessage` parent is an estimate; when its nested
  `SendMessage-pushNotification` / `SendMessage-negotiation` generation reports usage, count the
  generation and skip the parent (child-first, based on live trace `af289498` where the parent
  differed from the real LLM call and parent-first undercounted). Identical sibling usage under
  one parent is still counted once; a nested generation under any other parent is counted
  normally.
- Server rows are recognized when any of `scope.name`, `resourceAttributes.service.name` or
  `otel.resource.service.name` contains `a2a-t-server` or `ran-energy-saving-agent*` (Issue #17);
  missing this would classify new RAN agent deployments as client rows.
- Rows are deduplicated by observation id, so a re-sent observation does not double-count.

## Negotiation timing

- a2a-t negotiation latency is `S3 + S4 + S8 + S7` over complete rounds. S4/S7
  count the union of leaf client activity inside the window: structural
  container spans (`run ·`, `workflow ·`, `creation ·`, `phase ·`, `round N`,
  Langfuse app root) are excluded, and the client decision-agent LLM
  (`kind=llm`, `stage=client_decision_agent`) is excluded from S4 (and any
  `client_decision*` stage from S7). `s4ExcludedMs` / `s7ExcludedMs` keep the
  removed amount.
- pure A2A negotiation latency stays the sum of server `SendMessage` durations.
- The client decision agent is reported separately: `negotiation.decisionAgentMs`
  is the sum of `LLM call · client_decision_agent` span durations,
  `decisionAgentCalls` their count, `decisionAgentSpans` each span (round +
  timestamps + duration) and `roundsDetail[].decisionAgentMs` /
  `decisionAgentCalls` the per-round sums. It is not part of negotiation
  latency, so report authors can combine the two columns as they need.

## Changing it

- Keep it metrics-only: the tester reads `result["metrics"]` and `result["warnings"]` and nothing
  else.
- Run `pytest tests/console/tester/langfuse_export tests/tests/console/tester/test_tester_langfuse_columns.py` after any change to
  `metrics.py`, `normalize.py` or `export.py`.
- The package is excluded from `ruff` in `pyproject.toml`; minimal, targeted edits are
  preferred over reformatting it.
