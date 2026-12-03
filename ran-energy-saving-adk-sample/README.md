# RAN energy saving — A2A-T client for real-EMS integration

This sample is the client side of a RAN energy-saving integration: an ADK agent reads the
operator's request, the A2A-T SDK produces the Task-T, and the client negotiates
with the vendor EMS (or with the local reference RAN server) until the Task is accepted and
executed. Every decision is model-driven; there is no scripted/offline decision mode.

The client has one inbound surface: a **Web UI** (presentation) operated by an engineer.

It also ships a **local RAN reference server** so the client can be exercised without a vendor.

## Scope

### Scenarios

The scenarios are wireless energy-saving use cases built around creating and modifying
energy-saving tasks issued in natural language. Two use cases are defined:

- **UC1 — different throughput targets.** Energy-saving zones are categorized by scenario. Each
  scenario has its own peak and off-peak hours and its own target network throughput, so the
  energy-saving target differs per zone.
- **UC2 — service resilience.** Energy transition, infrastructure conditions, climate challenges
  and geopolitics cause regional power outages. The energy-saving target of the affected zones
  must be modified to extreme energy saving for the outage period.

This sample is an SDK acceptance/integration bed, not a customer-deployed product. It ships source
and a launcher, not an offline package, backup/upgrade or permission model.

```mermaid
flowchart LR
    engineer(["Engineer"])

    subgraph ui["OSS Agent — :8080"]
        presentation["Presentation"]
        agent["OSS Agent core<br/>workflow + negotiation decider"]
        tester["/tester acceptance console"]
        presentation --> agent
        tester --> agent
    end

    ems["RAN Agent<br/>A2A-T / standard A2A"]
    ref["Mocked RAN Agent<br/>:8000<br/>(optional)"]

    engineer --> presentation
    agent -->|"A2A-T: Task-T + Negotiation-T<br/>or A2A: message + INPUT_REQUIRED"| ems
    agent -->|"same protocols, pre-lab only"| ref
    ems -.->|"webhook push by taskId / contextId"| agent
```


## Repository layout

| Path | Role |
|---|---|
| `ossagent/` | the OSS Agent itself; `composition.py` is its entry module |
| `ossagent/understanding/` | request understanding: the ADK step reads the operator text into business fields (display and approval 1 only) |
| `ossagent/decision/` | negotiation decision model: principles, prompts, pure-A2A strategy and its guards |
| `ossagent/runtime/` | deterministic runtime: A2A/A2A-T flow, EMS transport, discovery, run/service layer and client store |
| `ossagent/business/` | business assets: scenarios, run catalog, served areas and run specification |
| `web/` | Web presentation layer of the OSS Agent: run control, `/tester` wiring and `/status` |
| `testing/mock_ems/` | local reference RAN Agent: server agent, negotiation policy and task execution |
| `testing/tester/`, `testing/corpus/` | acceptance console and its hand-maintained YAML case corpus |
| `protocol/` | shared A2A/A2A-T vocabulary only: messages, negotiation kinds, target grammar |
| `shared/` | configuration, tracing, webhook and other cross-cutting infrastructure |
| `run_demo.py` | launcher for the UI and the reference server |

The product layer is `ossagent/`; everything under `testing/` and `web/` is a demo/testing
surround. Performatives, rounds and Task lifecycles stay in deterministic runtime code; the
decision model only authors decisions.

## Documentation

| Document | Purpose |
|---|---|
| [`docs/TECHNICAL.md`](docs/TECHNICAL.md) | process topology, protocol paths, decision ownership, persistence |
| [`docs/EMS-INTEGRATION.md`](docs/EMS-INTEGRATION.md) | customer EMS setup, `.env`, interface whitelist, common failures |
| [`docs/TESTER-ARCHITECTURE.md`](docs/TESTER-ARCHITECTURE.md) | `/tester` batches, corpus and reports |
| [`docs/TRACE-METRICS.md`](docs/TRACE-METRICS.md) | trace, Langfuse and metrics |
| [`docs/adk-usage-assessment-capabilities-scenarios-and-selection.md`](docs/adk-usage-assessment-capabilities-scenarios-and-selection.md) | ADK capabilities and scenario fit |

Every document has a `-zh` Chinese pair.

## 1. Quick start (real EMS)

1. Copy `env.example` to `.env` and fill in:
   - `ADK_MODEL_*` (required) and, when different, `A2AT_LLM_*` for the SDK structured calls;
   - `A2AT_SAMPLE_EMS_*` (A2A surface, token endpoint, user/password, served region and sites);
   - `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` when the EMS reaches this host through NAT/proxy.
2. Start the client against the vendor:

```bash
python run_demo.py --ems --ui --protocol both
```

A real `--ems` run always uses the webhook transport and requires
`A2AT_SAMPLE_LONG_TASK_TRACKING=1` in the delivered `.env` template.

3. Open `http://127.0.0.1:8080/`, choose the protocol (A2A-T or standard A2A), enter the
   operator request, and review the wire capture in `runs/<runId>/wire.jsonl`; use `/tester` for
   catalog-driven acceptance batches.

### Local reference server

```bash
python run_demo.py --ui            # local RAN server + UI, direct AgentCard discovery
python run_demo.py --stop          # stop only this instance's owned processes
python run_demo.py --stop --reclaim-port  # also reclaim this instance's orphaned Web UI
```

## 2. What the client does

1. Reads the operator request with the ADK-backed request understanding step (display and
   approval 1 only).
2. Lets the SDK produce the Task-T from the operator's **original text**; the sample never
   rewrites the request or guesses slots.
3. Runs the SDK slot extraction; a `slot.*` failure blocks before a Task-T exists, and a
   generated Task-T is recorded as local passing evidence (no second validation call).
4. Negotiates with the EMS: information / target / feasibility rounds. In automatic mode the OSS
   Agent decision model produces the reply and the decision. In confirm mode it produces a
   recommendation (action, rationale and concrete values); the engineer confirms or overrides it,
   and only that decision is sent.
5. Sends the accepted request, follows the Task to its terminal state (including long tasks),
   and publishes the report.

Business approval 1 (`--mode confirm`) is available in the Web UI; confirm mode also shows the
agent's negotiation recommendation before the engineer confirms. Manual mode stays human-only.
Execution approval belongs to the vendor EMS; the sample has no local approval/MML mock.

## 3. Tester console

`/tester` runs the case corpus (`testing/corpus/cases`) against the configured endpoint and exports
an xlsx report with per-stage evidence: Task-T, validation, send, negotiation, accepted, working,
final. The client always uses the live decision agent; the negotiation replies recorded in each
case (`expect.protocols.<protocol>.negotiation.rounds`) are expectation references only and are
never replayed.

```bash
# Start the UI first, then open /tester.
python run_demo.py --ems --ui
```

The acceptance run must target the real EMS; the local reference server is for pre-lab rehearsal
only.

### Language

The sample has one process-level language: `--language en-US|zh-CN` (also `A2AT_LANGUAGE`). The
launcher default is `en-US`. It selects the SDK prompt resources, scenario data, presentation,
`/tester` and `/status`; changing it requires a restart. The tester records the language each batch
was created in, so opening an older batch after a language change keeps that batch's messages and
export in their original language, with a notice in the console. Case text, wire/trace evidence
and protocol error text are never translated.

## 4. Observability

- `/tester` is the acceptance console: catalog-driven batches, per-case evidence and export.
- Every run writes `runs/<runId>/wire.jsonl` and `runs/<runId>/server-trace.jsonl`.
- Langfuse export is optional (`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`); without keys it is a
  no-op. It never changes a protocol result.

## 5. Configuration

All keys are documented in `env.example`. Precedence:
CLI arguments > shell environment > per-run `.env` > source `.env` > defaults.

Delivery-critical keys:

| Key | Meaning |
|---|---|
| `ADK_MODEL_*` / `A2AT_LLM_*` | model endpoint of the ADK agents and the SDK structured calls |
| `A2AT_SAMPLE_EMS_*` | vendor A2A surface, token endpoint and served inventory |
| `A2AT_SAMPLE_WEBHOOK_*` | UI callback receiver and its public URL |
| `A2AT_SAMPLE_LONG_TASK_TRACKING` | keep tracking a Task after the observation window |
| `A2AT_SAMPLE_AUTH_TOKEN` / `SERVER_AUTH_TOKEN` | bearer tokens of the UI and the local server |

## 6. Tests

```bash
PYTHONPATH=. ../../.venv/Scripts/python.exe -m pytest tests -q
../../.venv/Scripts/python.exe -m ruff check ossagent testing web protocol shared tests run_demo.py
```

Unit tests replace the model and the SDK structured calls with test-only doubles under
`tests/support/`; integration and acceptance runs use the configured live endpoint and the real
EMS. The suite is the only automated gate — CI does not run this sample.
