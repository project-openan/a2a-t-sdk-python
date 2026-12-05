# RAN energy saving — A2A-T client for real-EMS integration

This sample is the client side of a RAN energy-saving integration. An engineer submits a
natural-language request in the Web UI; the A2A-T SDK turns the original text into a Task-T;
the client negotiates with the vendor EMS (or with a local reference server) until the Task is
accepted and executed. Model calls are used only for reading the request and authoring
negotiation decisions; performatives, rounds and Task state stay in deterministic code.

The sample is an SDK acceptance and integration bed, not a customer-deployed product. It ships
source and a launcher, not an offline package, backup/upgrade path or permission model.

## 1. Scope

| Use case | Behaviour |
|---|---|
| UC1 — different throughput targets | Energy-saving zones are categorized by scenario. Each scenario has its own peak/off-peak hours and target throughput, so each zone gets a different target. |
| UC2 — service resilience | Regional outages require the affected zones to move to extreme energy saving for the outage period. |

Supported:

- A2A-T runs (Task-T + Negotiation-T) and standard A2A runs (plain message +
  `TASK_STATE_INPUT_REQUIRED` continuation) against the same UI;
- `auto`, `confirm` and `manual` decision modes;
- webhook or SSE transport, with long-task tracking after the synchronous observation window;
- catalog-driven acceptance batches in `/tester`, a read-only `/status` page and a shared
  run-detail page at `/runs/{runId}` (open in a new tab from the tester drawer);
- a local reference RAN server for pre-lab rehearsal.

Not supported:

- offline or scripted decision modes in the product; test doubles live only under `tests/support/`;
- the retired inbound gateway, OSS proxy hop, MIE approval mock and run console;
- packaging, upgrade, backup or permission models.

## 2. Architecture and key path

```mermaid
flowchart LR
    engineer(["Engineer"])

    subgraph ui["OSS Agent"]
        presentation["Presentation"]
        tester["/tester"]
        status["/status (read-only)"]
        runtime["OSS Agent runtime<br/>RunManager · client flow<br/>decision model · EMS transport"]
        store[("client-state.sqlite3<br/>wire.jsonl")]
        presentation --> runtime
        tester --> runtime
        status -.->|reads| store
        runtime --> store
    end

    ems["RAN Agent<br/>A2A-T / standard A2A"]
    ref["Mock RAN Agent<br/>:8000 (optional)"]

    engineer --> presentation
    runtime -->|"Task-T + Negotiation-T<br/>or message + INPUT_REQUIRED"| ems
    runtime -->|"same protocols, pre-lab"| ref
    ems -.->|"webhook by taskId / contextId"| runtime
```

One run executes this chain:

1. **Request reading** (optional, `A2AT_SAMPLE_INTENT_MODE=processed`): the ADK step reads the
   original text into business fields for display and approval 1. It never supplies Task-T
   values. The default `raw` mode skips it, and standard A2A never builds it.
2. **Task-T generation**: the SDK slot extraction runs on the operator's original text. A
   `slot.*` failure blocks before a Task-T exists; the generated Task-T is recorded as local
   passing evidence with no second content-validation call.
3. **Decision**: for each inbound proposal the decision model returns `accept`, `counter`,
   `reject` or `abort` plus filled values. In `confirm` mode it only recommends; the engineer's
   submitted decision is the one sent. In `manual` mode the operator authors it.
4. **Protocol execution**: deterministic code stamps the performative, echoes the server's
   round, sends the message and handles the terminal state. A2A-T has no counter performative:
   a sample-level counter is rendered as Accept for target/feasibility and Reject for
   information.
5. **Tracking**: the run follows the Task to its terminal state; with long-task tracking on, it
   keeps polling after the synchronous window, including after a UI restart.

## 3. Repository layout

| Path | Role |
|---|---|
| `ossagent/composition.py` | composition root; binds business catalog and decision subsystem to the runtime |
| `ossagent/understanding/` | ADK request reading; display and approval 1 only |
| `ossagent/decision/` | decision model, `principles.yaml`, client policy and grounding guards, pure-A2A strategy |
| `ossagent/runtime/` | deterministic runtime: client flows, EMS client and transports, `RunManager`, SQLite store, metrics; `assembly/` holds its SDK/config wiring helpers |
| `ossagent/business/` | demo scenarios, region catalog, served areas, `RunSpec` |
| `web/` | Web presentation, run APIs, wire/trace APIs, `/status` |
| `testing/tester/` | `/tester` console: batches, staged verdicts, xlsx report |
| `testing/corpus/` | 100 hand-maintained YAML cases and their contract modules |
| `testing/mock_ran_agent/` | local reference RAN server: A2A-T + standard A2A, deterministic negotiation |
| `protocol/` | shared A2A/A2A-T vocabulary only: messages, negotiation kinds, target grammar |
| `shared/` | config, tracing, webhook receiver, model factory, Prometheus metrics |
| `langfuse_export/` | metrics-only Langfuse client used by the tester report |
| `run_demo.py` | launcher for the Web UI and the reference server |

`protocol/` does not depend on the runtime, and the runtime does not import business assets at
module import time; `ossagent/composition.py` is the only place that wires them.

`testing/` is runtime demo code, not the pytest suite: `testing/tester` serves `/tester`,
`testing/corpus` holds acceptance cases, and `testing/mock_ran_agent` is the local reference
server. The pytest suite and its test-only doubles live in `tests/` and `tests/support/`.

## 4. Quick start

This directory is its own project root. Dependencies are declared in `pyproject.toml`; the
repository virtualenv is not used. Requires Python 3.12+. Copy `env.example` to `.env` and fill in:

- `ADK_MODEL_*` (required; the sample is live-only) and, when different, `A2AT_LLM_*` for the
  SDK structured calls;
- `A2AT_SAMPLE_EMS_*` (A2A endpoint, token endpoint, user/password, served region);
- `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` when the EMS reaches this host through NAT or a proxy.

**uv**

```bash
uv sync
uv run run_demo.py --ems --ui --protocol both      # vendor EMS
uv run run_demo.py --ui                            # local reference server + UI
uv run run_demo.py --stop                          # stop this instance's processes
uv run run_demo.py --stop --reclaim-port            # also reclaim this instance's orphaned UI
```

**pip**

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
source .venv/bin/activate     # Linux/macOS
pip install -e ".[dev]"
python run_demo.py --ems --ui --protocol both      # same arguments as the uv commands
```

The SDK dependency is `a2a-t-sdk` from the upstream `dev` branch. To develop against this working
tree instead, uncomment the `[tool.uv.sources]` block in `pyproject.toml` for uv, or run
`pip install -e /path/to/a2a-t-sdk-python` before `pip install -e ".[dev]"` for pip.

Open `http://127.0.0.1:8080/`, choose the protocol, enter the request, and inspect
`runs/<runId>/wire.jsonl` or the UI timeline. `--ems` forces the webhook transport. The delivered
`env.example` sets `A2AT_SAMPLE_LONG_TASK_TRACKING=1`; the code default is off, so keep it set for
a real EMS.

### Configuration

Precedence: **CLI argument > shell environment > per-run `.env` (`RUN_DIR/.env`) > source `.env`
> default**. `run_demo.py` writes the per-run `.env` and starts `web.serve` with it.

`RUN_DIR` (default `%TEMP%/a2at-ran-energy-saving-adk`) holds `pids.json`, process logs and the
per-run `.env`. `RUNS_DIR` (default `runs/`) holds the SQLite stores, transcripts, metrics and
one wire directory per run.

| Key group | Effect |
|---|---|
| `ADK_MODEL_*` / `A2AT_LLM_*` | model endpoint for ADK turns and SDK structured calls; blank `A2AT_LLM_*` derives from `ADK_MODEL_*` |
| `A2AT_SAMPLE_EMS_*` | vendor A2A surface, token endpoint, credentials, TLS verification, region, wire log |
| `A2AT_SAMPLE_WEBHOOK_*` | callback receiver bind address, public URL, token, idle timeout |
| `A2AT_SAMPLE_TRANSPORT` | `sse` for local runs, `webhook` for a real EMS |
| `A2AT_SAMPLE_LONG_TASK_TRACKING`, `A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS` | keep tracking a remote Task; background poll interval (120 s) |
| `A2AT_SAMPLE_AUTH_TOKEN` / `A2AT_SAMPLE_SERVER_AUTH_TOKEN` | optional bearer tokens of the UI and the local server; the UI token is empty by default and only needed beyond loopback |
| `A2AT_SAMPLE_TRACE_SOURCE`, `A2AT_SAMPLE_TRACE_SPAN_LEVEL` | sample-only trace vs `both` (adds SDK spans); Langfuse export level |

An empty `A2AT_SAMPLE_AUTH_TOKEN` keeps the UI API open, but only while the UI is bound to
loopback. A non-loopback `--ui-host` still needs a token or `--allow-insecure-bind`.

Webhook address and port, public URL, token, UI port and the per-run trace directory are owned
by the process that uses them. Do not export them in a shared shell: process environment
overrides the per-run `.env`. See `docs/EMS-INTEGRATION.md` §2.

## 5. Tests

```bash
uv run pytest tests -q
uv run ruff check ossagent testing web protocol shared tests run_demo.py
```

With an activated pip virtualenv, the same commands are `python -m pytest tests -q` and
`ruff check ossagent testing web protocol shared tests run_demo.py`.

Unit tests replace ADK models and SDK structured calls with test-only doubles from
`tests/support/`; integration and acceptance runs use the configured live endpoint. The sample
is not part of CI, so the local suite is the only automated gate.

## 6. Common changes and troubleshooting

| Task | Where to change |
|---|---|
| Add or edit a demo scenario | `ossagent/business/scenario.py` plus its `RunSpec` expectations |
| Change negotiation rules | `ossagent/decision/principles.yaml` (bump its version) and `decision/prompts/` |
| Add an acceptance case | `testing/corpus/cases/`; follow the filename contract in `testing/corpus/README.md` |
| Change vendor framing or transport | `ossagent/runtime/flow/`, `ossagent/runtime/ems_client.py`, `ossagent/runtime/transport/` |
| Add a configuration key | `shared/config.py`, `env.example`, `run_demo.py`, and the config tests |

| Symptom | First check |
|---|---|
| Run blocked before send | `slot.*` code in the run evidence; operator text and model endpoint |
| Task never finishes | long-task switch, `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`, inbound records in `wire.jsonl` |
| Push not attributed | `taskId` / `contextId` binding; unknown identities are not delivered to "the only run" |
| Run gone after a UI restart | `RunManager.recover_runs()` ran on startup; see `runs/client-state.sqlite3` |
| Wrong endpoint | startup log `agent discovered`; compare with the configured A2A base |

## 7. Documentation

| Document | Purpose |
|---|---|
| [`docs/GLOSSARY.md`](docs/GLOSSARY.md) | bilingual glossary: actors, protocols, runtime, tester and RAN terminology |
| [`docs/TECHNICAL.md`](docs/TECHNICAL.md) | process topology, run pipeline, decision ownership, persistence, failure handling |
| [`docs/EMS-INTEGRATION.md`](docs/EMS-INTEGRATION.md) | customer EMS setup, `.env`, interface whitelist, field failures |
| [`docs/TESTER-ARCHITECTURE.md`](docs/TESTER-ARCHITECTURE.md) | `/tester` batches, corpus, report sheets |
| [`docs/TRACE-METRICS.md`](docs/TRACE-METRICS.md) | wire evidence, spans, metrics and Langfuse |
| [`docs/adk-usage-assessment-capabilities-scenarios-and-selection.md`](docs/adk-usage-assessment-capabilities-scenarios-and-selection.md) | ADK capability assessment and orchestration trade-offs |

Every document has a `-zh` Chinese pair.
