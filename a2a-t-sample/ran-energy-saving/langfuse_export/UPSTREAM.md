# Vendored upstream: LangfuseObserveTools (trimmed)

This directory started as a vendored copy of the `langfuse_export` package from
[LangfuseObserveTools](git@gitcode.com:xflyer/LangfuseObserveTools.git), version `0.5.1`
(commit `69bd7e6`). It is now a **local metrics-only subset**, not a byte-for-byte copy.

| Item | Value |
|---|---|
| Source repo | `git@gitcode.com:xflyer/LangfuseObserveTools.git` |
| Semantic base | `0.5.1` (`69bd7e6`) + the `metrics.py` backport from upstream `b190cc9` (0.12.1) |
| Used by | `demo/web/tester/langfuse_columns.py` (Langfuse columns of the arbitration sheet) |
| Config used by | `demo/web/app.py` / `demo/web/tester/routes.py` / `service.py` |

## What was removed

The sample only needs “one trace id → metrics document”. The CLI, directory export and
media/transcript/manifest/zip paths were removed:

- `cli.py`, `__main__.py` — no command-line entry point;
- `table.py` — the tester workbook is built by `demo/web/tester/report.py`;
- `render.py`, `writer.py` — no `transcript.md`, raw rows, manifest or zip;
- `backend_v3.py` — the deployment is Langfuse 5.x (observations-first API), so only
  `backend_v4.V4Backend` is kept;
- media download (`LangfuseClient.download`, media assets), session/project lookups,
  legacy trace folding, and the CLI-only network notices/summary.

## Kept modules

| File | Purpose |
|---|---|
| `config.py` | `Config` / `ConfigError` / `load_config` (credentials, host, proxy, TLS) |
| `client.py` | Basic-auth HTTP client with bounded retries and cursor pagination |
| `backend.py` / `backend_v4.py` | observations-first backend (`/v2/observations`, `/v3/scores`) |
| `normalize.py` | raw rows → observation tree, summary, scores, metadata-truncation detection |
| `metrics.py` | run-level token / negotiation / latency / interception metrics |
| `models.py` | the observation/score/summary models the paths above use |
| `export.py` | public entry: `export_metrics(config, trace_id, *, run_id, round_mode, expand_metadata)` |

`export_metrics` performs no disk writes and prints nothing. A caller turns its
`{"metrics": ..., "warnings": [...]}` result into report cells and notes.

## Syncing upstream

Do **not** replace the directory with an upstream snapshot. When upstream changes
`metrics.py` or `normalize.py`, replay the changed semantics into the kept modules and
run `tests/langfuse_export` plus `tests/test_tester_langfuse_columns.py`. CLI, renderer,
writer and v3-backend changes upstream are intentionally ignored.

Historical note: prior snapshots mentioned a `demo/web/observe/table.py`; the observe
console has been removed, so that path no longer exists.

## Semantic backport from 0.12.2 (2026-11-30)

`metrics._token_sums` now carries upstream `7decadc` (0.12.2, R13): the parent-wins rule covers
`SendMessage-negotiation` as well as `SendMessage-pushNotification`, and it only applies when the
parent observation (which must itself report usage) is named `SendMessage`. The same LLM call is
repeated on the negotiation child with the same input/output but a different `cachedInput`
definition, so the earlier "identical usage dict" dedupe missed it and a trace could count the
call twice. A nested generation under any other parent is counted normally.

The vendored copy keeps its local `row_id` guard and the `a2at-observability` scope filter in the
skip loop; behaviour is unchanged. `__version__` stays `0.5.1` and the file layout is unchanged.
