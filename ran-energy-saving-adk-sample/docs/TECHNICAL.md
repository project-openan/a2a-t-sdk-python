# RAN energy saving — technical notes (delivery profile)

This document describes the delivered profile: a live A2A-T / standard A2A client driven from
a Web UI, with a local reference RAN server for pre-lab runs. Offline/scripted modes, the OSS
proxy, MIE approval and the run console are not part of this profile.

## 1. Background, goal and constraints

The customer's vendor EMS is the system under test. The sample acts as a real client: it
generates a Task-T, negotiates, sends the accepted request and tracks the Task. The same code
also drives acceptance batches so field behaviour can be measured before cut-over.

Four constraints shape the design:

1. **Run lifetime is not stream lifetime.** An HTTP/SSE timeout ends an observation window,
   not the run. Only a downstream terminal state, an explicit cancel or an operator stop ends a
   run.
2. **Protocol correctness is deterministic.** Performatives, rounds, terminal states and
   accept/reject dispatch are not decided by the model.
3. **Business state has one source.** Runs, negotiation events and workflow roots live in the
   business SQLite tables; raw frames live in the per-run wire log. The ADK session shares the
   same database file but uses separate tables and is auxiliary context; recovery reads only the
   business store.
4. **The field is air-gapped and evidence-driven.** The client runs locally against an isolated
   EMS, and every exchange must be provable from the raw frames.

## 2. Architecture and boundaries

| Process | Module | Port | Role |
|---|---|---:|---|
| Web UI / OSS Agent | `web.serve` | 8080 | presentation, run APIs, `/tester`, `/status`, webhook receiver |
| Reference RAN server | `testing.mock_ran_agent.server_app` | 8000 | A2A-T + standard A2A server for pre-lab runs |
| Webhook receiver | inside the Web UI | 9000 | inbound EMS push, attributed by task/context id |

```mermaid
flowchart LR
    operator(["Engineer"])

    subgraph ui["Web UI — web.serve :8080"]
        presentation["Presentation"]
        tester["/tester"]
        status["/status"]
        runtime["RunManager<br/>client flow · decision provider<br/>EMS client · stores"]
        presentation --> runtime
        tester --> runtime
        status -.->|read-only| runtime
    end

    subgraph ems["Vendor EMS"]
        a2a["A2A endpoint"]
        token["Token endpoint"]
    end

    ref["Reference RAN server :8000<br/>(optional)"]
    langfuse["Langfuse (optional)"]

    operator --> presentation
    runtime -->|"A2A-T or standard A2A"| a2a
    runtime -.->|"session token"| token
    runtime -->|"same protocols, pre-lab"| ref
    a2a -.->|"webhook push"| runtime
    runtime -.->|"best-effort export"| langfuse
```

Boundaries:

- `ossagent/` is the product; `web/` and `testing/` are the integration surround.
- `protocol/` holds shared vocabulary only (messages, negotiation kinds, target grammar) and
  does not depend on the runtime.
- `ossagent/composition.py` is the only module that binds the business catalog and the decision
  subsystem to the runtime; the runtime does not import business assets at module import time.

A run belongs to one conversation; a conversation has at most one active run, while different
conversations may run concurrently. A tester batch runs 1–32 items at a time, and SDK stages
share a process-wide semaphore of 32. The sample is dimensioned for correctness and evidence,
not throughput.

Do not confuse run status (`running` / `finished` / `failed` / `interrupted`) with the protocol
outcome recorded as the final state.

## 3. Core flow and data

### 3.1 Run pipeline

1. **Request reading** (optional): with `A2AT_SAMPLE_INTENT_MODE=processed`, an ADK step produces
   `BusinessIntent` for display and approval 1, with at most two model calls and a fallback to the
   raw text. Default is `raw`; the standard A2A path has no intent layer.
2. **Task-T preparation**: the SDK slot extraction reads the operator's original text. A
   `slot.*` failure blocks before a Task-T exists and there is no negotiation to attempt. A
   generated Task-T is recorded as local passing evidence; the client performs no second content
   validation.
3. **Dispatch**: for A2A-T the client sends one A2A message carrying the Task-T; for standard A2A
   it sends a plain message. Modify requires both the target task id and context id; a non-Modify
   request may not carry them.
4. **Decision**: each inbound proposal is passed to the decision provider, which returns
   `accept`, `counter`, `reject` or `abort` plus filled values.
5. **Termination**: the flow maps the last phase to a final state and the run manager closes the
   run.

Final states are protocol outcomes, separate from run status:

| Final state | Meaning |
|---|---|
| `task_completed` | downstream reported completion |
| `task_rejected` | downstream rejected the request |
| `task_failed` | downstream failed/cancelled, or long-task polling exhausted its retries |
| `no_task_negotiation_ended` | reject/abort ended the exchange before a Task existed |
| `no_task_negotiation_aborted` | the server sent Abort |
| `intent_not_confirmed` | approval 1 was not granted |
| `input_invalid` | the pre-send gate (SDK slot extraction) blocked before any network call |
| `decision_ungrounded` | an automatic decision carried an ungrounded value; the client aborted instead of sending |
| `incomplete` | the observation window ended without a terminal state, typically with long-task tracking off |

### 3.2 Negotiation

| Property | A2A-T | Standard A2A |
|---|---|---|
| Server turns | `PROPOSE`, `ABORT` | `INPUT_REQUIRED` question |
| Client turns | `ACCEPT`, `REJECT`, `ABORT` | continuation with `taskId` / `contextId` |
| Counter | No such performative; a sample counter becomes Accept for target/feasibility and Reject for information | A deterministic concession tier may answer first |
| Round budget | Server-owned `negotiationContext.round` / `maxRounds`; client echoes, never advances | Client loop up to 8 rounds; server reference policy uses 3 |
| Fallback budget | `maxRounds` 5 when the vendor frame has no usable context; a separate 16-exchange safety backstop | Proposal view default 3 only when metadata carries no maximum |
| Reject/abort | Terminal, creates no Task | Recorded as the run outcome |

Negotiation kinds are `information`, `target` and `feasibility`, recovered from the propose
`templateUri`, the vendor `negotiationType`, or the propose heading. A missing or invalid kind is
a hard flow error, not a guess.

### 3.3 Long-running Tasks

`A2AT_SAMPLE_LONG_TASK_TRACKING` is off by default in code and set to `1` in the delivered
`env.example`. When enabled, `RunManager._watch_long_task` takes over after the flow result is
`incomplete` and a trackable task id exists:

| Behaviour | Value |
|---|---|
| Background poll | `A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS`, default 120 s |
| Poll while a page is subscribed | `A2AT_SAMPLE_EMS_STATE_POLL_SECONDS`, default 15 s |
| Detach grace after the last viewer | 30 s |
| Consecutive poll failures before `task_failed` | 10 |
| Webhook subscription during tracking | released; the tracker polls the authoritative Task |

Without the switch a run ends at the flow boundary as `incomplete`; it does not keep following
the remote Task.

### 3.4 Restart recovery

On Web UI startup, `RunManager.recover_runs()` is the first store operation. It:

1. lists persisted runs still marked `running`;
2. skips runs owned by a live PID;
3. marks runs without a recoverable `server_task_id` as interrupted;
4. skips records older than `A2AT_SAMPLE_TASK_RETENTION_DAYS` (default 7; a recovery window for a
   dead owner, not terminal-Task retention);
5. rehydrates each remaining run into a poll-only, `detached` runtime;
6. resumes polling only when long-task tracking is enabled.

### 3.5 Persistence

| Path | Content | Writer |
|---|---|---|
| `runs/client-state.sqlite3` | `conversations`, `turns`, `runs`, `negotiation_events`, `workflow_roots`; ADK session tables in the same file | `SqliteClientStore`, `RunManager`, ADK `SqliteSessionService` |
| `runs/task-status.sqlite3` | reference-server Tasks | `SqliteTaskStore` (server only) |
| `runs/<runId>/wire.jsonl` | redacted outbound/inbound A2A frames | `HttpWireLog`, `EmsClient` |
| `runs/<runId>/wire-error.jsonl` | frames rejected before the wire log | `EmsClient` |
| `runs/<timestamp>-<scenario>.json` / `.md` | structured transcript and Markdown report | `NegotiationTranscript` |
| `runs/metrics/run-metrics.jsonl` | one metrics document per run | `append_metrics_jsonl` |
| `runs/<runId>/server-trace.jsonl` | reference-server spans, CLI mode only | `FileTraceEmitter` |

ADK sessions are durable only when a client database path is configured; the delivered launcher
always sets it to `client-state.sqlite3`. An unconfigured session service is in-memory.

## 4. Key mechanisms

### 4.1 Decision ownership

| Layer | Owns | Must not |
|---|---|---|
| Request reading | display text and `BusinessIntent` | rewrite the request or supply Task-T values |
| SDK slot extraction | Task-T values from the original text | use business intent or client guesses |
| Decision model | accept/counter/reject/abort and filled values | choose a performative, advance a round, invent entities |
| Policy and grounding | entity-field vs mutable-field boundary; drop ungrounded automatic values | ask the model to repair its own grounding |
| Deterministic runtime | performatives, rounds, Task lifecycle, terminal state, preconditions | delegate terminal judgement to the model |

Decision modes:

- `auto`: the ADK decision provider answers every proposal.
- `confirm`: the same model produces an advisory recommendation; only the operator's submitted
  decision is sent.
- `manual`: the operator authors the decision. For A2A-T an expired local window is
  observation-only (`keep_waiting`), so it does not abort the Task; standard A2A keeps the
  single-window policy.

`principles.yaml` (`negotiation-principles/v1`, versioned) is the shared decision basis and is
loaded with a SHA-256 check. Per-run facts are injected through the dynamic instruction by
default (`A2AT_SAMPLE_DECISION_INSTRUCTION_MODE=dynamic`); the legacy `prompt` mode puts them in
each turn's prompt.

### 4.2 Identity and webhook routing

- Local A2A hops carry `traceparent`, `x-a2at-run-id`, `x-a2at-conversation-id`,
  `x-a2at-user-id`, `x-a2at-downstream-trace-id`, `x-a2at-workflow-trace` and
  `x-a2at-decision-mode`.
- The vendor hop carries only `traceparent` plus auth and A2A headers.
- `taskId` and `contextId` travel in the A2A message, not in headers.
- One process-level webhook receiver keeps one queue per run. Bindings index task/context ids;
  a push with an unknown identity is buffered, never delivered to "the only run".
- A push repeating a message id already seen in the synchronous reply is written with
  `dropped="duplicate"` and ignored; the reply is never dropped.
- The push configuration is registered only on the Task-creating send. Modify reuses the
  registration; a negotiation answer creates no Task.

### 4.3 Transport and retries

- SSE is for local runs; `--ems` forces webhook.
- The session token is refreshed 60 s before expiry (`token_refresh_skew`).
- A `TASK_STREAM_CONFLICT` (HTTP 409) is retried twice, after 2 s and 4 s, reusing the same
  message id so a vendor that deduplicates does not apply the answer twice.
- An `Agent SSE lock already held` (HTTP 500) is not retried: a retry could apply the same answer
  twice, so the error is reported to a human.

### 4.4 Configuration ownership

Precedence is CLI argument > shell environment > per-run `.env` > source `.env` > default.
Process environment always wins over the per-run file, so these keys must not be exported in a
shared shell:

| Keys | Owner |
|---|---|
| `A2AT_SAMPLE_WEBHOOK_HOST`, `_PORT`, `_PUBLIC_URL`, `_TOKEN`, TLS/auth keys | the Web UI process that binds the receiver |
| `A2AT_SAMPLE_UI_PORT`, `_UI_HOST`, `_UI_BRAND` | the launcher / UI |
| `A2AT_SAMPLE_TRACE_URL`, `_TRACE_TOKEN`, `_TRACE_DIR` | the launcher, pinned per run |
| `A2AT_SAMPLE_DISCOVERY`, `_PURE_HOP`, `_DIRECT_SERVER_URL` | the launcher, pinned per run |

Webhook port and public URL are validated together; a mismatch is reported unless the explicit
escape hatch is used.

## 5. Failure handling

| Failure | Behaviour |
|---|---|
| EMS credentials rejected | startup/run fails with `EmsConfigError` or `EmsAuthError`; the client cannot work around a locked account |
| Webhook not reachable from the customer network | pushes are lost; the task appears to hang; the wire log shows outbound frames without inbound ones |
| Duplicate reply and webhook for one status | deduped by message id; both frames stay in the wire log |
| Push with unknown task/context | buffered, not delivered to the only run |
| `TASK_STREAM_CONFLICT` 409 | two retries with backoff, same message id |
| EMS 500 `Agent openTaskStream failed` | reported; usually an EMS-side stream/quota problem |
| EMS never pushes a terminal state | long-task polling continues; detail in `wire.jsonl` and `status.timestamp` |
| LLM parse/validation failure | one corrective turn, bounded by `RunConfig(max_llm_calls=...)`; then the decision fails closed |
| UI restart | `recover_runs()` rehydrates runs; runs without a task id become interrupted |
| Webhook port occupied | the launcher refuses to adopt an unmanaged process; change the port or stop the owner |

## 6. Observability and operations

- `/status` and `/api/status` are read-only: batches, SDK pool, runs holding a remote Task,
  detached runs, process start time.
- `/metrics` is Prometheus text per process; `/health` and `/ready` are liveness/readiness.
- Every run keeps `wire.jsonl`; the tester and wire inspector never cap the frame list.
- Langfuse export is optional and best effort; `A2AT_SAMPLE_TRACE_SPAN_LEVEL` selects
  `full` / `phase` (default) / `minimal`.
- `A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS` (code default 7, `env.example` 14) keeps decision
  sessions; the sweep skips sessions of runs still running.
- Trace, metric and export failures never change a protocol result.

## 7. Test gate

- Unit tests: `pytest tests -q` with the test-only doubles in `tests/support/`.
- Acceptance: `/tester` against the real EMS, covering UC1 and UC2; the reference server is for
  rehearsal only.
- Lint: `ruff check ossagent testing web protocol shared tests run_demo.py`.
- The sample is not part of CI; the local suite is the only automated gate.
