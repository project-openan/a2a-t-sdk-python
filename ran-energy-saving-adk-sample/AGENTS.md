# AGENTS.md

Instructions for AI coding agents working in this repository. See `README.md` for the
user-facing guide and `docs/` for design detail.

## What this project is

`ran-energy-saving-adk-sample` is the client side of a RAN energy-saving integration built on the
A2A-T SDK. An engineer submits a natural-language request in the Web UI; the SDK turns the
original text into a Task-T; the client negotiates with a vendor EMS or a local reference RAN
server until the Task is accepted and executed.

It is an SDK acceptance and integration bed, not a deployed product. It is live-only: there is no
offline or scripted decision mode in the product, and a model endpoint is required.

## Setup

Requires Python 3.12+. `uv` is recommended; `pip` works too.

```bash
uv sync
cp env.example .env    # fill ADK_MODEL_* and, for --ems, A2AT_SAMPLE_EMS_*
```

The `a2a-t-sdk` dependency comes from the upstream `dev` branch and is not part of this repo.
For reproducible builds, pin it to a commit or tag. `uv.lock` is not committed.

## Commands

```bash
# Local reference RAN server + Web UI
uv run run_demo.py --ui

# Vendor EMS
uv run run_demo.py --ems --ui --protocol both

# Stop this launcher's processes
uv run run_demo.py --stop
uv run run_demo.py --stop --reclaim-port

# Tests and lint
uv run pytest tests -q
uv run ruff check ossagent testing web protocol shared tests run_demo.py
```

Local ports: Web UI `8080`, reference RAN server `8000`, webhook receiver `9000`. Do not run two
full launchers or two full test suites in the same workspace at once.

## Layout

| Path | Role |
|---|---|
| `ossagent/composition.py` | composition root; the only place business assets are wired to the runtime |
| `ossagent/understanding/` | ADK request reading for display and approval only |
| `ossagent/decision/` | decision model, `principles.yaml`, policies, pure-A2A strategy |
| `ossagent/runtime/` | deterministic runtime: client flows, EMS client, transports, `RunManager`, SQLite store; `assembly/` holds wiring helpers |
| `ossagent/business/` | demo scenarios, region catalog, served areas, `RunSpec` |
| `web/` | Web presentation, run APIs, wire/trace APIs, `/status` |
| `testing/tester/` | `/tester` acceptance console |
| `testing/corpus/` | YAML acceptance cases and their contract modules |
| `testing/mock_ran_agent/` | local reference RAN server (A2A-T and standard A2A) |
| `protocol/` | shared protocol vocabulary: messages, negotiation kinds, target grammar |
| `shared/` | config, tracing, webhook receiver, model factory, metrics |
| `tests/` | pytest suite and test-only doubles (`tests/support/`) |
| `langfuse_export/` | vendored metrics-only Langfuse client for the tester report |
| `run_demo.py` | launcher for the Web UI and the reference server |

`testing/` is runtime demo code (acceptance console, corpus, reference server), not the pytest
suite; tests live in `tests/`.

## Invariants

1. **Module boundaries.** `protocol/` does not import the runtime or `web/`. Product modules
   (`ossagent`, `shared`, `protocol`) must not import `web` or `testing` at module import time.
   The runtime may import `ossagent.business.run_spec`, not the concrete catalog modules.
   `tests/test_import_boundary.py` enforces this.
2. **Deterministic code owns protocol correctness.** LLM output may read the request and propose
   decisions; performatives, round numbers, Task lifecycle and terminal state are set by code.
3. **Identity is routed, never guessed.** `runId`, `conversationId`, `taskId`, `contextId` and
   `traceId` must travel end to end. A push with an unknown identity must not be delivered to
   "the only run".
4. **Run lifecycle != stream lifecycle.** A timeout ends the synchronous observation window only.
   Do not cancel the remote Task or stop tracking because an HTTP/SSE stream ended.
5. **Observability is best effort.** Trace, Langfuse and metric failures must not change a run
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

When adding a configuration key, update all of:

- `shared/config.py`
- `env.example`
- `run_demo.py`
- `tests/shared/test_config.py`

## Style

- Python 3.12+, full type annotations and return types, `from __future__ import annotations` at
  the top of each module.
- `ruff` must pass; line length 120, rules `E,F,I,N,W`.
- Keep English/Chinese documentation pairs in sync when editing a paired document.
- For JavaScript changes, run `node --check` and the tests under `tests/js`.

## Do not commit

`.env`, `runs/`, `docs-local/`, `uv.lock`, `.claude/`, virtualenvs and caches. `langfuse_export/`
is a vendored subset; do not edit it unless you are deliberately updating the export.

## Commits

Use `type(scope): short-subject`, for example `fix(web): route unattributed push to no run`.
Sign off with `git commit -s`, and stage only the files you changed.

## Where to read more

| Document | Purpose |
|---|---|
| `README.md` | scope, quick start, configuration groups, troubleshooting |
| `docs/TECHNICAL.md` | process topology, run pipeline, persistence, failure handling |
| `docs/EMS-INTEGRATION.md` | vendor EMS setup and field failures |
| `docs/TESTER-ARCHITECTURE.md` | `/tester` batches, corpus and reports |
| `docs/TRACE-METRICS.md` | wire evidence, spans, metrics and Langfuse |
| `testing/corpus/README.md` | acceptance-case filename contract |
