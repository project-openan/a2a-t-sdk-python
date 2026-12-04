# ADK usage assessment: capabilities, scenario and choices

- Date: 2026-12-03 (updated after the P1 runtime hardening)
- Subject: `a2a-t-sample/ran-energy-saving`
- ADK version: `google-adk 2.12.0`
- Audience: engineering and project colleagues; no prior ADK knowledge assumed
- Scope: architectural choice only. Code-level findings are handled by a separate audit.

## 1. Problem and scope

The sample already uses ADK for two cognition points: reading the operator request and authoring
a negotiation decision. The open question is whether ADK's orchestration layer — Graph, Dynamic
Workflow, prebuilt workflow agents — should take over more of the run.

A run is not one request-response. It spans:

| Stage | Driven by | Nature |
|---|---|---|
| Request reading | local model | one ADK invocation, display/approval only |
| Approval 1 | human | a real pause, up to 300 s per window |
| Task-T generation | local SDK/model | expensive, side-effect free |
| Initial send | external EMS | network round trip with side effects |
| Negotiation rounds | external EMS | one round trip plus one decision per round |
| Terminal decision | local deterministic code | must not be delegated |
| Long-task observation | external EMS and timers | 15 s / 120 s polling, possibly for days |
| Restart recovery | local SQLite | rehydrate from the run store |

In scope: whether to adopt ADK orchestration, and which ADK runtime contracts are worth using.
Out of scope: protocol design, vendor EMS defects, and code-level cleanup.

Four constraints decide the fit:

1. **Run lifetime ≠ HTTP/SSE stream lifetime.** A timeout ends an observation window, not the run.
2. **Protocol correctness is deterministic.** Performatives, rounds and terminal states are not
   model decisions.
3. **One source of business state.** Business tables and wire frames own run state; the ADK
   session is auxiliary context with separate tables in the same database.
4. **Air-gapped field.** The client runs locally and must be provable from raw frames.

## 2. Options and decision

| Option | What it would buy | Why it was rejected or kept |
|---|---|---|
| A. Cognition boundary (current) | model only reads and decides; deterministic runtime owns the run | kept: matches the constraints and keeps recovery independent of ADK |
| B. Graph for the pre-send segment | declarative routing of intent → Task-T → validation → approval | no external wait is removed; adds a routing layer and a second recovery surface for little benefit |
| C. Whole run as a Dynamic Workflow | node identity, replay of completed nodes | external waits cannot be checkpointed; a webhook cannot wake it; send side effects are at-least-once; no durable timer for day-scale tasks |
| D. `RequestInput` for approval | pause/resume inside the workflow | ties approval to an invocation and a durable session, creating a second authority beside the run store |
| E. ADK A2A bridge (`to_a2a`) | standard A2A transport | models standard A2A, not A2A-T performatives/rounds; the vendor webhook and long-task contract must stay ours |

Decision: **keep option A**. No ADK orchestration capability has a net benefit in this scenario.
ADK depth stays in runtime contracts: structured output, per-run Runner, durable scoped sessions,
explicit call bounds, resource release, plugins, event semantics and deterministic tests.

The reasoning is an execution-boundary mismatch, not unfamiliarity. ADK's orchestration unit is
the **invocation** (one `run_async` stream); this product's unit is the **run** — a work order
spanning many invocations, several people, process restarts and days.

## 3. How ADK is used

| ADK capability | Usage | Constraint it satisfies |
|---|---|---|
| `LlmAgent` + `output_schema` | two single-responsibility definitions: intent reading (opt-in `processed` mode) and negotiation decision | structured output; the model never owns the protocol |
| `App` + `Runner` | one App/Runner per run, reused across that run's decisions; `run_async` is the invocation boundary | per-run configuration isolation and test injection |
| `Session` | decision sessions scoped to `(run, negotiation)`; one process-wide `SessionService` | multi-turn context without cross-run contamination; process-level service avoids reopening and re-migrating SQLite per run |
| Runtime bounds | explicit `RunConfig(max_llm_calls=...)`: 3 for the tool-less decision turn, `max_tool_calls + 2` with tools, 2 for intent reading | deterministic cost ceiling instead of ADK's default of 500 calls |
| Resource release | `aclosing` closes ADK/SSE/webhook streams when observation stops early | HTTP connections and framework cleanup run immediately, not at garbage collection |
| Retention | the sweep skips sessions of runs still running; `A2AT_SAMPLE_ADK_SESSION_RETENTION_DAYS` bounds the rest | a silent long task is not an abandoned one |
| Decision fallbacks | one corrective turn on parse/validation failure; `MAX_TOKENS` raises immediately; `num_retries=0` passes timeouts through; a failed confirm recommendation is emptied and handed to the human card | control flow stays in deterministic code |
| Plugins | `TracePlugin` + `TracingLlm` | best-effort observability, never a protocol result |
| Model factory | LiteLlm with timeouts, retries, capability declarations and the field gateway | air-gapped compatibility |
| Event semantics | `is_final_response`, error events, thought filtering | consistent with the ADK event model |
| Tests | a real Runner with `BaseLlm` doubles | framework behaviour is exercised, not mocked away |

The two agents have explicit input/output contracts. The decision model returns a
`NegotiationDecision` (`accept`/`counter`/`reject`/`abort`, filled values, confirmed intent,
feasibility summary). It does not stamp a performative, advance a round or own Task state; policy
and grounding checks can drop an automatic value or convert the decision before dispatch.

## 4. Why orchestration does not fit

### 4.1 Graph

Graph provides declarative nodes and edges for a deterministic multi-step flow inside one
invocation. It fits fixed steps with precise routing and no external waits. The pre-send segment
has the shape, but its only benefit would be skipping recomputation after a restart; persisting
the products in the existing run store achieves that without a second runtime. It would not
remove the cross-network waits that define the run.

### 4.2 Whole run as a workflow

An external wait cannot be checkpointed, and a webhook cannot wake a workflow. The send node is
at-least-once on resume, which could create or modify Tasks repeatedly. There is no durable timer
for day-scale Tasks. This option conflicts with all four constraints.

### 4.3 Dynamic Workflow

What it actually provides:

- programmatic loops, branches and parallelism inside one invocation;
- node-level identity (`node_path`), timeout, retry and span;
- a "checkpoint" that is memoisation of the session event log. On resume, the same
  `invocation_id` replays the run, completed child nodes fast-forward, and the orchestrating node
  reruns from the top.

What it is not:

- not a Temporal-style durable workflow engine: no durable timers, no external signal API, no
  multi-process workers;
- it cannot be woken by a webhook; resume requires the caller to call `run_async` again;
- resume needs `ResumabilityConfig`, a durable session, the original `invocation_id` and
  deterministic call ordering;
- side effects are at-least-once.

The sample is already an imperative, externally driven state machine whose decision step happens
to be an ADK agent — the same style, without ADK's node identity and replay. The decision turn is
seconds long, so skipping completed nodes buys little; the pre-send segment does not justify a
workflow runtime; the whole run is infeasible.

### 4.4 A2A bridge and ADK eval/OTel

- `RemoteA2aAgent` / `to_a2a` model standard A2A Message/Task/status/artifact, not A2A-T
  performatives and rounds; adopting it would move the vendor webhook and long-task contract
  under a layer we do not control.
- ADK eval and OTel are complementary, not replacements. `/tester` plus the wire corpus is the
  oracle closest to the field; the custom tracing already emits finer LLM/tool spans. Adopt OTel
  semantics or eval incrementally only when there is an external consumer, to avoid double
  writing.

## 5. Risks, compatibility and re-evaluation

| Risk | Mitigation |
|---|---|
| ADK API drift | rely on stable contracts (`LlmAgent`, `Runner`, `Session`, `output_schema`, plugins), not private APIs; protocol and run state live outside ADK |
| Session loss | business recovery reads the client store only; a lost ADK session does not lose the run |
| Model regression | deterministic policy/grounding guards and the tester corpus; the model cannot invent entities |
| Orchestration scope creep | the runtime boundary is explicit; any future workflow adoption requires a new design review against the four constraints |

Re-evaluation triggers:

- the product becomes a server-side autonomous agent that owns its lifecycle and performs
  plan/act/verify internally, with no external protocol driving the run;
- node-level durability or recovery becomes a hard requirement;
- ADK becomes a mandatory deployment or observability standard.

A migration would rewrite the existing state machine and add recovery and double-write tests; it
does not remove any known field problem.

## 6. Verification

- The decision and intent agents are tested against a real ADK `Runner` with `BaseLlm` doubles;
  the framework is not mocked. A failed parse/validation takes exactly one corrective turn.
- Protocol behaviour is covered by deterministic tests over the client flow, transports and
  stores; test doubles live only in `tests/support/`.
- `/tester` measures the live system against the case corpus. ADK eval would be an additional
  signal, not a replacement for this oracle.

## Appendix: evidence

| Conclusion | Evidence |
|---|---|
| A2A-T adds Task-T and Negotiation-T to standard A2A | `protocol/messages.py`, `protocol/negotiation_kind.py`, `../../src/a2a_t/core/metadata.py` |
| Per-run App/Runner and process-wide SessionService | `ossagent/decision/provider/adk.py`, `ossagent/decision/provider/types.py`, `ossagent/composition.py` |
| Decision correction and fallbacks outside the agent | `ossagent/decision/provider/adk.py`, `ossagent/understanding/processor.py`, `shared/model_factory.py` |
| Session tables separate from business tables; recovery reads the client store | `ossagent/runtime/store/sqlite.py`, `ossagent/runtime/service/run_manager.py` |
| Call bounds and stream closure | `ossagent/decision/provider/types.py`, `ossagent/runtime/client_flow.py` |
| One ADK run is an invocation; Graph/Dynamic stay inside one stream | `adk-docs/docs/runtime/event-loop.md`, `adk-docs/docs/graphs/index.md`, `adk-docs/docs/graphs/dynamic.md` |
| Dynamic checkpoint is session-event memoisation | `adk-python` `runners.py` (`append_event`), `workflow/_dynamic_node_scheduler.py` |
| Resume prerequisites and at-least-once tools | `adk-docs/docs/runtime/resume.md`, `adk-python` `apps/_configs.py` |
| Prebuilt workflow agents are deprecated | `adk-docs/docs/agents/workflow-agents/index.md` |
| `to_a2a` accepts a plain agent or a Workflow | installed `a2a/utils/agent_to_a2a.py` |
| Node timeout/retry/parallel worker | `adk-python` `workflow/_node.py`, `_retry_config.py`, `_parallel_worker.py` |
