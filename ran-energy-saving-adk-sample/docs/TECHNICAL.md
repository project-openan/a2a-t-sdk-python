# RAN energy saving — technical notes (delivery profile)

This document describes the delivered profile: a live, agent-driven A2A-T client for a real
vendor EMS. It replaces the earlier demo-oriented notes that described offline/scripted modes,
the OSS proxy, MIE approval and the internal observation/review consoles.

## 1. Process topology

| Process | Module | Default port | Role |
|---|---|---:|---|
| OSS Agent | `web.serve` | 8080 | OSS Agent core (workflow + negotiation decider) + presentation + `/tester` + `/status` |
| Mocked RAN Agent | `testing.mock_ems.server_app` | 8000 | reference RAN server for pre-lab runs |
| Webhook receiver | inside the OSS Agent | 9000 | EMS push notifications (by taskId / contextId) |

A real deployment is `OSS Agent → RAN Agent`. The OSS Agent process is the only long-lived
client process; the local reference server is optional and only used for pre-lab runs.

```mermaid
flowchart LR
    operator(["Engineer"])

    subgraph UI["OSS Agent — :8080 (web.serve)"]
        presentation["Presentation"]
        tester["/tester acceptance console"]
        status["/status (read-only)"]
        runtime["OSS Agent core<br/>workflow + negotiation decider<br/>RunManager · client flow · EMS transport<br/>(internals in 1.1)"]
        store[("runs/client-state.sqlite3<br/>runs/runId/wire.jsonl")]
        presentation --> runtime
        tester --> runtime
        status -.->|"reads"| store
        runtime --> store
    end

    subgraph EMS["RAN Agent (vendor EMS)"]
        ems_a2a["A2A endpoint<br/>A2AT_SAMPLE_EMS_*"]
        ems_token["Token endpoint"]
    end

    subgraph REF["Mocked RAN Agent — testing.mock_ems.server_app :8000 (optional)"]
        ref_a2a["A2A-T + standard A2A"]
        ref_store[("runs/task-status.sqlite3")]
        ref_a2a --> ref_store
    end

    langfuse["Langfuse (optional OTLP)"]

    operator --> presentation
    runtime -->|"A2A-T: Task-T + Negotiation-T"| ems_a2a
    runtime -->|"standard A2A: message + INPUT_REQUIRED"| ems_a2a
    runtime -->|"A2A-T or standard A2A"| ref_a2a
    runtime -.->|"obtain token"| ems_token
    ems_a2a -.->|"webhook push by taskId / contextId"| runtime
    runtime -.->|"spans / metrics, best effort"| langfuse
```

How to read the diagram:

- A run is created in the OSS Agent process and executes the decision chain there: request
  understanding, the SDK slot extraction/validation, the decision model and the deterministic
  protocol rules.
- The client talks to the vendor EMS with **either** A2A-T (Task-T + Negotiation-T) **or**
  standard A2A (message + `TASK_STATE_INPUT_REQUIRED` continuation). The protocol is selected per
  run; `--protocol both` exposes both forms on the same agent.
- A real run receives updates through the webhook receiver built into the OSS Agent. Pushes are
  attributed by task/context id and never delivered to "the only run".
- Without `--ems` the client talks to the Mocked RAN Agent instead; it serves both the A2A-T
  extension and standard A2A.
- `runs/client-state.sqlite3` is the client source of truth (runs, negotiation events, workflow
  roots, ADK sessions); `runs/<runId>/wire.jsonl` keeps the raw exchange of each run;
  `runs/task-status.sqlite3` belongs to the local reference server.
- Trace, Langfuse and metrics export is best-effort and never changes a protocol result.

### 1.1 OSS Agent run internals

The topology above deliberately stops at the process boundary. Inside the OSS Agent process
(`ossagent/` with its `understanding/`, `runtime/`, `decision/` and `business/` subpackages;
`composition.py` is the entry module) it runs one deterministic pipeline; only the decision step
is model-backed.

```mermaid
flowchart TB
    operator(["Operator request"])

    subgraph display["Display path — never sends"]
        understanding["Request understanding<br/>ossagent/understanding<br/>display + approval 1 only"]
    end

    subgraph prepare["Task-T preparation — SDK owns the values"]
        extraction["SDK slot extraction<br/>from the operator's original text"]
        taskt["Task-T<br/>slot.* failure blocks before this point"]
        extraction --> taskt
    end

    subgraph runtime["Deterministic client runtime — ossagent/runtime"]
        manager["RunManager<br/>run lifecycle · long-task tracking"]
        flow["Client flow<br/>performatives · rounds · Task state"]
        store[("Client store<br/>client-state.sqlite3<br/>wire.jsonl")]
        transport["EMS transport<br/>SSE / webhook"]
        manager --> flow
        flow --> transport
        manager --> store
    end

    subgraph decision["Decision subsystem — ossagent/decision"]
        provider["Decision provider<br/>ADK or operator"]
        model["Decision model<br/>accept / reject / abort / counter"]
        policy["Client policy + grounding<br/>acceptance limits · ungrounded values"]
        provider --> model
        provider --- policy
    end

    ems["RAN Agent or Mocked RAN Agent"]
    report(["Run report / transcript"])

    operator --> understanding
    operator --> extraction
    taskt --> flow
    flow <-->|"one inbound proposal → one decision"| provider
    transport <-->|"A2A-T or standard A2A"| ems
    store --> report
```

Reading the pipeline:

- Request understanding is a **side path**: it produces the display/approval reading and never
  contributes Task-T values.
- The SDK extraction is the only producer of Task-T; a `slot.*` failure stops the run before a
  Task-T exists.
- `RunManager` owns the run, long-task tracking and persistence; `client_flow` owns performatives,
  rounds, preconditions and terminal handling.
- The decision provider is model-backed in automatic and confirm modes. In confirm mode the model
  produces an advisory recommendation; the operator's submitted decision is the only one sent.
  Manual mode is operator-backed. The provider never emits a performative or advances a round.
- The pure A2A hop uses `ossagent/runtime/pure_client_flow.py` and `ossagent/decision/pure/` but
  keeps the same ownership split.

### 1.2 Business scenarios

The scope is wireless energy saving; tasks are created and modified from natural language. Two
use cases are defined:

| Use case | Behaviour |
|---|---|
| UC1 — different throughput targets | Energy-saving zones are categorized by scenario. Each scenario has distinct peak and off-peak hours and target network throughput, so each zone gets a different energy-saving target. |
| UC2 — service resilience | Regional power outages (energy transition, infrastructure, climate, geopolitics) require the affected zones' energy-saving target to be modified to extreme energy saving for the outage period. |

`ossagent/business/scenario.py` ships eight demonstration requests that instantiate the two use
cases: a complete segmented-rate Create, a request missing the task object (local gate), served
and unknown area confirmation, overlapping targets, outage feasibility, reject/abort outcomes,
and the planned-outage Modify of a running task.

## 2. Protocol paths

- **A2A-T**: Task-T + Negotiation-T extension. The SDK extracts the slots and generates the
  Task-T from the operator's original text; a `slot.*` failure blocks before a Task-T exists, and
  the decision model answers information/target/feasibility proposals (in confirm mode it
  recommends and the engineer confirms).
- **standard A2A**: a plain message and `TASK_STATE_INPUT_REQUIRED` continuation. Both paths use
  the same decision model and the same run/task stores.
- The pure hop is **direct**: `OSS Agent → RAN Agent` or `OSS Agent → Mocked RAN Agent`. The
  deprecated `UI → OSS Agent → downstream` proxy is not part of the delivery.

### 2.1 EMS negotiation capabilities

| Capability | Status |
|---|---|
| Negotiation-T metadata with `negotiationContext` (id / round / maxRounds / performative) | Required; the main path |
| Propose `templateUri` | Supported; a missing URI is typed from the heading when `A2AT_SAMPLE_EMS_INFER_NEGOTIATION_KIND` is enabled (the default) |
| Separate `POST /tasks/{id}/decision` endpoint | Not implemented. The client answers through the negotiation message; vendor confirmation is required before adding a second style |
| Standard A2A `message/send` + `INPUT_REQUIRED` continuation | Supported |
| Transport | SSE and webhook; long tasks continue through webhook push or polling |
| Long-task budget | Tracking after the synchronous window; no fixed 120 s task timeout |

The capability matrix is documentation, not a runtime switch. A deployment whose vendor uses a
different negotiation style needs an adapter and contract tests, not a flag in `client_flow`.

## 3. Decision ownership

1. **Request understanding** (`ossagent/understanding`): display and approval 1 only. It never
   rewrites the request and never produces Task-T values.
2. **SDK slot extraction**: the only source of the Task-T. A failed extraction blocks before a
   Task-T exists; a successful one is recorded as local passing evidence with no second content
   validation.
3. **Decision model** (`ossagent/decision/decision_model.py`): authors negotiation replies and
   the accept/reject/abort decision from the server proposal, the original request, the shared
   negotiation principles in `ossagent/decision/principles.yaml` and, in tester batches, the
   case-level conditions. The static instruction carries only the output contract and the per-turn
   prompt carries facts only, so each rule is stated once. In confirm mode the same model authors
   an advisory recommendation; the engineer confirms or overrides it, and only the submitted
   decision is sent.
4. **Deterministic runtime** (`ossagent/runtime`): owns performatives, rounds, Task lifecycle,
   terminal states and precondition checks. The reference server's
   `testing/mock_ems/negotiation_policy.py` is the server-side counterpart, not a client rule.
   The model never owns any of those.

There is no offline or scripted decision provider in the product. Unit tests use the doubles in
`tests/support/`; acceptance runs use the live endpoint.

## 4. Identity and correlation

- `runId`, `conversationId`, task/context ids and `traceparent` travel end to end.
- Webhook pushes are attributed by task/context id; a push carrying an unknown identity is never
  delivered to "the only run".

## 5. Long-running Tasks

`A2AT_SAMPLE_LONG_TASK_TRACKING=1` keeps the client observing a Task after the synchronous
window. The OSS hop and its outer-Task bindings were removed; the client tracks the vendor Task
directly. A real-EMS run is not scored against recorded demo sequences: only the terminal state
and report presence are compared.

## 6. Persistence

| File | Content |
|---|---|
| `runs/client-state.sqlite3` | conversations, turns, runs, negotiation events, workflow roots, ADK sessions |
| `runs/task-status.sqlite3` | local server Tasks |
| `runs/<runId>/wire.jsonl` | raw EMS exchange |
| `runs/<runId>/server-trace.jsonl` | local server spans |

## 7. Observability

- `/status` is the read-only tester status page (batches, runs, shared SDK pool).
- `/tester` and `/status` follow the process language (`--language`, default `en-US`, restart
  required). Tester batches record their creation language and keep their messages and export in
  it; there is no runtime language switch. Evidence and protocol errors stay verbatim.
- Langfuse OTLP export is optional and best-effort; without keys it is a no-op.
- Trace, Langfuse and metrics failures never change a protocol result.

## 8. Testing

- Unit tests: `pytest tests -q` with the test-only model/SDK doubles.
- Acceptance: `/tester` against the real EMS, plus the two business use cases (UC1 different
  throughput targets, UC2 service resilience).
- Lint: `ruff check ossagent testing web protocol shared tests run_demo.py`.
- The sample is not part of CI; the local suite is the only automated gate.
