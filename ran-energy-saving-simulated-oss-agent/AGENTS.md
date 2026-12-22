# AGENTS.md

Instructions for AI coding agents working in this repository. `AGENTS.md` is the main
hand-maintained document; the LangSmith trace contract is in `docs/langsmith-tracing.md`
(Chinese: `docs/langsmith-tracing.zh-CN.md`). Design detail lives in the code named below.

## What this project is

`ran-energy-saving-simulated-oss-agent` is the client side of a RAN energy-saving integration built on the
A2A-T SDK. An engineer submits a natural-language request in the Web UI; the SDK turns the
original text into a Task-T; the client negotiates with the vendor EMS until the Task is accepted
and executed.

It is an SDK acceptance and integration bed, not a deployed product. It is live-only: there is no
offline or scripted decision mode in the product, and a model endpoint is required.

## Setup

Requires Python 3.12+. `uv` is recommended; `pip` works too.

```bash
uv sync
cp env.example .env    # fill ADK_MODEL_* and A2AT_SAMPLE_EMS_*
```

The `a2a-t-sdk` dependency comes from the upstream `dev` branch and is not part of this repo.
For reproducible builds, pin it to a commit or tag. `uv.lock` is not committed.

## Commands

```bash
# Vendor EMS (the default)
uv run run_demo.py --protocol both

# External A2A server (direct discovery)
uv run run_demo.py --discovery direct --server-url http://127.0.0.1:8000

# Stop this instance's orphaned Web UI
uv run run_demo.py --stop

# Tests and lint
uv run pytest tests -q
uv run ruff check ossagent data_model infra console tests run_demo.py
```

Local ports: Web UI `8080`, webhook receiver `9000`. Do not run two full launchers or two full
test suites in the same workspace at once.

## Layout

| Key component | Path | Role |
|---|---|---|
| **Web Console** | `console/` | composition root of the console entries |
| Console · Chat UI | `console/chat/` | `/` page, run/trace APIs and the Running-tasks picker |
| Console · Scripted Tester | `console/tester/` | `/tester` acceptance console |
| Console · Status page | `console/status/` | process-wide running-status page at `/status` |
| Console · Acceptance corpus | `console/tester/corpus/` | YAML acceptance cases and their contract modules |
| **Core** | `ossagent/` | the vertical slices of one client run |
| Core · Intent | `ossagent/intent/` | operator-intent vocabulary, ADK reader, runtime merge |
| Core · Store | `ossagent/store/` | `ClientStore` port, record types and SQLite adapters |
| Core · Negotiation | `ossagent/negotiation/` | decision policy, grounding, principles, ADK/operator/pure providers |
| Core · A2A client | `ossagent/a2a/a2a_client/` | SDK client, discovery, transports and the wire log |
| Core · A2A-T client | `ossagent/a2a/a2at_client/` | turn loops (`flow/`) and A2A-T semantics (`protocol/`) |
| Core · Webhook | `ossagent/a2a/webhook/` | inbound push receiver and per-run router |
| Core · Run | `ossagent/run/` | `RunManager`, run state, metrics, transcript and the run spec |
| Core · Composition root | `ossagent/composition/` | the only slice that constructs adapters; `wiring/` holds the constructors |
| Core · Demo scenarios | `ossagent/scenarios/` | demo scenarios and the scenario catalog |
| Shared data model | `data_model/` | messages, negotiation kinds, target grammar, models and process constants |
| Shared infrastructure | `infra/` | config, tracing, model factory, metrics, SQLite and ADK sessions |
| Observability | `infra/tracing/` · `console/tester/{langsmith,langfuse}_export/` | LangSmith default trace export (Langfuse legacy), tester trace-metrics readers |
| RAN Agent | external | vendor EMS; no code in this repository |
| Tests | `tests/` | pytest suite and test-only doubles (`tests/support/`) |
| Launcher | `run_demo.py` | launcher for the Web UI |

`console/` is the console (Chat UI, tester, status page and corpus), not the pytest suite; tests live in `tests/`.

## Invariants

1. **Slice boundaries.** `data_model` is the leaf; `infra` depends on it. The product is split into
   vertical slices: `intent`, `store`, `negotiation`, `a2a`, `run`, `scenarios` and
   `composition`. A slice imports its own package and the slices below it, never another slice's
   `adapters/`. In particular: `data_model/` imports nothing inside the sample; `intent/` and
   `store/` import only data_model and infra; `negotiation/domain` and `negotiation/ports` are the
   shared decision core; `a2at_client/protocol` may use the negotiation domain; `a2at_client/flow`
   may use the protocol and the negotiation domain/ports; `a2a_client` speaks only data_model and
   infra; `run/` may use the A2A-T flow/protocol, the negotiation domain/ports and the store port;
   the product never imports `console/`; the runtime may import `ossagent.run.spec`, not the
   concrete scenario modules. `ossagent.composition` is the only slice that constructs adapters.
   `tests/test_import_boundary.py` enforces all of it.
2. **Deterministic code owns protocol correctness.** LLM output may read the request and propose
   decisions; performatives, round numbers, Task lifecycle and terminal state are set by code.
3. **Identity is routed, never guessed.** `runId`, `conversationId`, `taskId`, `contextId` and
   `traceId` must travel end to end. A push with an unknown identity must not be delivered to
   "the only run".
4. **Run lifecycle != stream lifecycle.** A timeout ends the synchronous observation window only.
   Do not cancel the remote Task or stop tracking because an HTTP/SSE stream ended.
5. **Observability is best effort.** Trace, LangSmith/Langfuse and metric failures must not change a run
   result.
6. **Free text stays free text.** The sample's intent layer parses and displays; it must not
   rewrite the operator's original text or invent slot values. The SDK slot extraction is the
   only Task-T source.
7. **Test doubles are test-only.** Keep them in `tests/support/`; product code must not import
   them or offer offline/scripted modes.
8. **Do not change SDK behavior here.** SDK prompts, slots and negotiation semantics belong in
   the upstream `a2a-t-sdk-python` repository.

## Configuration

Precedence: **CLI argument > shell environment > per-run `.env` (`RUN_DIR/.env`) > source `.env`
> default**. `run_demo.py` writes the per-run `.env`.

Webhook bind address/port, public URL, tokens, UI port and trace directory are owned by the
process that uses them. Do not export them in a shared shell, and do not let child processes
inherit a sibling's callback settings.

Runtime data: `RUN_DIR` (default `%TEMP%/a2at-ran-energy-saving-adk`) holds UI logs and the
per-run `.env`; `RUNS_DIR` (project `runs/`) holds `client-state.sqlite3`, per-run
`wire.jsonl` and tester batches. Outbound TLS trust is set only through
`A2AT_SAMPLE_CA_BUNDLE`; `run_demo.py` derives `REQUESTS_CA_BUNDLE`, `SSL_CERT_FILE`,
`OTEL_EXPORTER_OTLP_CERTIFICATE` and `LANGFUSE_CACERT` from it. Shell-set variables win.

When adding a configuration key, update all of:

- `infra/config.py`
- `env.example`
- `run_demo.py`
- `tests/infra/test_config.py`

## Style

- Python 3.12+, full type annotations and return types, `from __future__ import annotations` at
  the top of each module.
- `ruff` must pass; line length 120, rules `E,F,I,N,W`.
- For JavaScript changes, run `node --check` and the tests under `tests/js`.

## Do not commit

`.env`, `runs/`, `docs-local/`, `uv.lock`, `.claude/`, virtualenvs and caches.
`console/tester/langfuse_export/` is a vendored subset; do not edit it unless you are deliberately
updating the export.

## Commits

Use `type(scope): short-subject`, for example `fix(console): route unattributed push to no run`.
Sign off with `git commit -s`, and stage only the files you changed.

## Where to look

| Concern | Entry point |
|---|---|
| A2A-T turns and Task-T | `ossagent/a2a/a2at_client/flow/`, `ossagent/a2a/a2at_client/protocol/` |
| Negotiation policy and grounding | `ossagent/negotiation/` |
| Wire log, discovery and transports | `ossagent/a2a/a2a_client/` |
| Run lifecycle, tracking and evidence | `ossagent/run/` |
| Tester batches, reports and corpus | `console/tester/`; case contracts: `console/tester/corpus/AGENTS.md` |
| Configuration, tracing and persistence | `infra/` |
| LangSmith export, headers and per-run deep links | `docs/langsmith-tracing.md` / `docs/langsmith-tracing.zh-CN.md` |
| Messages and protocol constants | `data_model/` |
