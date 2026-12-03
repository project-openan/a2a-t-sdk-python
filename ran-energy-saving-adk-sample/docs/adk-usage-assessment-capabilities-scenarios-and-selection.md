# ADK Usage Assessment: Capabilities, Scenario, and Choices

* Date: 2026-12-03 (includes the P1 runtime hardening)
* Subject: `a2a-t-sample/ran-energy-saving` (A2A / A2A-T OSS Agent client)
* ADK version: `google-adk 2.12.0`
* Audience: engineering managers and project colleagues (no prior ADK knowledge required; this is an internal architecture review. Publishing it outside the team requires the redaction and general-delivery wording described in the appendix)
* Note: code-level issues are handled in a separate audit; this document only discusses architectural choices

---

## 0. Conclusions

1. **ADK is an agent runtime and orchestration framework, not a protocol runtime.** It is strongest at "define what one agent does, connect a model, manage a session, and orchestrate multiple steps inside a single run". It does not own external protocol state machines, cross-process business lifecycles, or day-scale long tasks.
2. **Our product is an A2A/A2A-T protocol client.** One run spans network round trips, human approval, process restarts, and long tasks lasting hours to days. We therefore place ADK at the **cognition boundary** (read the request, make a decision) and keep the protocol, run lifecycle, and long-task recovery in deterministic code.
3. **This is not "just one LlmAgent".** Beyond the two single-responsibility agents, we use ADK's per-run `Runner`/`App`, a process-wide shared decision `SessionService`, durable sessions scoped to `(run, negotiation)`, plugin-based tracing, structured output, error/event semantics, an explicit `RunConfig` call bound, and deterministic tests against a real Runner. The correction loop and fallbacks are also owned by deterministic code. These are ADK's runtime contracts, and they are harder than piling up feature points.
4. **Most ADK orchestration capabilities do not match our scenario.** The reason is not unfamiliarity but a different execution boundary: ADK's unit of orchestration is the **invocation** (one `run_async` stream), while our unit is the **run** (one work order spanning many calls, several people, and several days).
5. **No ADK orchestration capability has a net benefit in the current scenario.** A checkpoint on a decision turn is worth very little; the side-effect-free pre-send segment has only limited benefit and does not justify a workflow runtime; the whole run conflicts with the hard constraints. We therefore do not recommend an orchestration migration, nor a POC just to "use Workflow". ADK depth should continue to live in the runtime contracts.

---

## 1. What ADK Is (a Five-Minute Primer)

### 1.1 Five Layers

| Layer | What it provides | Typical capabilities |
| --- | --- | --- |
| Model access | Connect to an LLM | Gemini, LiteLlm, OpenAI-compatible; timeouts/retries/capability declarations |
| Agent definition | Describe what one agent does | `LlmAgent`, instruction, tools, `output_schema`, sub-agents |
| Runtime | Run one agent | `Runner`, `App`, invocation, session, event, state |
| Orchestration | Run multiple steps/agents | Graph, Dynamic Workflow, prebuilt Workflow Agents (deprecated in current `google-adk`) |
| Integration and observability | Connect external systems and operations | A2A bridge, callbacks/plugins, OTel, eval |

### 1.2 Four Key Concepts (the premise of every conclusion below)

| Concept | Plain-language meaning | Boundary |
| --- | --- | --- |
| **Invocation** | One "request-response" | One `run_async` stream; when the stream ends, the invocation ends |
| **Session** | The context of a conversation | Events are stored by session id; it is not the business run |
| **Event / State** | The runtime fact stream / session-scoped key-value store | Events are facts; State is a lightweight KV store, not a place for large objects (avoid carrying large payloads or heavy business objects) |
| **Node / Workflow** | One step / one flow in orchestration | Still executed **inside a single invocation** |

**In one sentence:** ADK's "one run" is an invocation, not "one business work order". This is the key to every "not applicable" judgment below.

### 1.3 What ADK Is Good At, and What It Is Not

| Good at | Not good at (you write it yourself) |
| --- | --- |
| Model calls and tool orchestration for one or many agents | External protocol state machines (A2A-T performatives, rounds, terminal states) |
| Structured output and schema validation | Cross-network, cross-process business run lifecycles |
| Multi-turn context within a session | Waking a workflow from external events (webhook/push) |
| Plugin-based observability, callback guards | Durable timers, day-scale long tasks |
| Graph/dynamic orchestration inside one invocation | Multi-process workers, distributed scheduling |

### 1.4 Three Common Misunderstandings

* **"Using Graph is what makes ADK usage deep."** ADK lists Graph, Dynamic, and prebuilt Workflow Agents as three styles; the prebuilt style is deprecated.
* **"One agent cannot do multiple steps."** A single agent with a long prompt/tool can; the value of Graph is precise control, not "multiple steps" as such.
* **"An A2A agent must use `to_a2a` + Graph."** A2A is only a transport/executor wrapper; `to_a2a` accepts a plain agent or a Workflow.

---

## 2. Our Scenario: Why It Is Not an Ordinary Conversational Agent

Standard A2A provides a generic Task/Message/Artifact/state model, and negotiation is usually free-text `INPUT_REQUIRED`. A2A-T (Agent-to-Agent Telecom) is the telecom extension of A2A: on top of standard A2A it adds a structured **Task-T task prompt** (template + slot/parameter model) and **Negotiation-T semantics** (the `PROPOSE`/`ACCEPT`/`REJECT`/`ABORT` performatives, explicit rounds, and the `information`/`target`/`feasibility` negotiation kinds). In this sample the Task-T describes a RAN energy-saving task; a real EMS raises negotiations about missing parameters, target values, and feasibility, and the client must answer round by round according to A2A-T, not as free-text chat.

### 2.1 System Topology

```text
Web UI / Tester
      │ run state, SSE, approval cards, recovery
      ▼
OSS Agent Runtime (deterministic)
  protocol rounds · send · terminal state · long tasks · identity routing · SQLite audit
      │ one ADK call whenever "cognition" is needed
      ▼
ADK (cognition boundary)
  intent reading → BusinessIntent    negotiation decision → NegotiationDecision
      │
      ▼
Real EMS (A2A-T) or a standard A2A server

```

### 2.2 Timeline of One A2A-T Run

| Stage | Driven by | Nature |
| --- | --- | --- |
| Intent reading | Local LLM | One ADK invocation (display/approval only) |
| Human approval 1 | Human | A real pause, up to 300 s per window |
| Task-T generation/validation | Local SDK/LLM | Expensive step |
| Initial send | External EMS | Network round trip, side effects |
| Negotiation rounds (≤16) | External EMS | One network round trip + one decision per round |
| Decision | Local LLM | One ADK invocation |
| Terminal-state decision | Local deterministic code | Must not be delegated to the LLM |
| Long-task observation | External EMS + timer | 15 s/120 s polling, possibly for days |
| Restart recovery | Local SQLite | Rehydrate from run state |

**Conclusion:** a run spans multiple invocations, people, processes, and days; ADK appears only at the two points that need cognition.

### 2.3 Four Hard Constraints

1. **Run lifetime ≠ HTTP/SSE stream lifetime.** A timeout only ends an observation window; it must not end the run.
2. **Protocol correctness must be deterministic.** Performatives, rounds, terminal states, and accept/reject must not be decided by the LLM.
3. **Single source of state.** Run state, negotiation events, and audit data live in SQLite plus the wire messages; there must be no double write. The ADK session and the business run store share the same SQLite file (without a configured DB, sessions fall back to in-process memory), but their tables are completely separate (ADK: `app_states`/`user_states`/`sessions`/`events`; business: `conversations`/`turns`/`runs`/`negotiation_events`/`workflow_roots`). The ADK session only holds the model's multi-turn context and decision audit, i.e. auxiliary context; restart recovery reads only the business run store and does not depend on the ADK session.
4. **Air-gapped field.** It must run locally and support evidence collection from the original wire messages.

---

## 3. Our Choice: Put ADK at the Cognition Boundary

| ADK capability | How we use it | Why |
| --- | --- | --- |
| `LlmAgent` + `output_schema` | Two single-responsibility agents: intent reading and negotiation decision | Structured output; the model does not own the protocol |
| `App` + `Runner` | One `App` + `Runner` per run, reused across the decisions of that run (`structure_answer` switches the session id) | `App` binds the `root_agent` and model of this configuration; per-run construction isolates configuration and test injection; `run_async` is the invocation boundary |
| Session | Decision sessions scoped to `(run, negotiation)`; **one `SessionService` shared by the whole UI process**; cleaned up by retention | Multi-turn history without cross-run contamination; a process-level service avoids reopening SQLite and rerunning the schema per run; auditable, and not the authority for business state |
| Runtime bounds | Every invocation passes an explicit `RunConfig(max_llm_calls=...)`: 3 without tools, `max_tool_calls + 2` with tools, 2 for intent reading | Gives a pathological model a deterministic cost ceiling instead of ADK's default of 500 calls |
| Resource release | `aclosing` closes ADK/SSE/webhook streams when observation stops early | Stream closure does not wait for garbage collection; HTTP connections and framework cleanup run immediately |
| Retention protection | The sweep skips sessions of runs that are still running | A silent long task is not an abandoned one; its audit context must not be deleted early |
| Decision fallbacks | A failed parse/validation triggers exactly one corrective turn in deterministic code; error events such as `MAX_TOKENS` raise immediately; `num_retries=0` passes timeouts through; a failed confirm recommendation is emptied and handed to the human card | Control flow and fallbacks stay in deterministic code; ADK does not take over the state machine |
| Plugins | TracePlugin + TracingLlm | Best-effort observability; never changes the protocol result |
| Model factory | LiteLlm + timeouts/retries/capabilities/air-gapped | Compatibility with the field gateway |
| Event semantics | `is_final_response`, error events, thought filtering | Consistent with the ADK event model |
| Tests | Real Runner + `BaseLlm` doubles | The framework is not mocked; real behavior is verified |

**Why this is "deep":** the two agents have explicit input/output contracts; sessions are durable, scoped, retention-managed, and process-shared; correction and fallbacks close the loop in deterministic code; runtime bounds, resource release, plugins, error semantics, structured output, and deterministic tests are all wired in. These are ADK's runtime contracts, not "calling a model API once".

### 3.1 Runtime Hardening Landed in This Round (2026-12-03)

| Hardening | Effect |
| --- | --- |
| Process-wide shared decision `SessionService` | Removes per-run SQLite construction and schema DDL; sessions remain isolated per run |
| `RunConfig(max_llm_calls=...)` | Deterministic model-call ceiling for decision and intent invocations |
| `aclosing` | Deterministic closure of ADK and A2A streams when observation stops early |
| Sweep protects active runs | Decision audit for day-scale long tasks is not deleted by the retention sweep |
| Pure A2A skips the display-only intent reader | No ADK app/runner/model is built for a protocol that never uses it |

None of these changes protocol behavior. `App`/`Runner` remain per-run because `App` binds `root_agent` and the model; sharing an `App` would mean sharing a model, which conflicts with per-run configuration and test injection. The real duplication was the `SessionService`, so only that is shared.

---

## 4. Why Some Capabilities Do Not Apply (Capability Fit Matrix)

Each capability is judged in four parts: what it is / when it fits / what happens if forced into our system / when we would adopt it.

### 4.1 Graph

* **What it is:** declarative nodes/edges for deterministic multi-step flows inside one invocation.
* **When it fits:** fixed steps, precise routing, no external waits.
* **If forced:** it shares the node/event/replay machinery with Dynamic; declarative routing is an extra constraint for us and still cannot wait across the network.
* **When we would adopt it:** if the product evolves into a server-side autonomous agent that owns its lifecycle and performs plan/act/verify internally, and a flow inside one invocation has fixed steps requiring precise routing.

### 4.2 The Whole Run as a Workflow

* **What it is:** make send, wait, decision, terminal state, and long tasks all nodes.
* **When it fits:** an autonomous agent whose lifecycle it owns and which is not driven by an external protocol.
* **If forced:** external waits cannot be checkpointed; a webhook cannot wake a workflow; the "at least once" send node would create/modify Tasks repeatedly; there is no durable timer for day-scale tasks.
* **When we would adopt it:** only if the product evolves into a server-side autonomous agent whose lifecycle is no longer driven by an external EMS.

### 4.3 `RequestInput` Human Approval

* **What it is:** a workflow pauses and resumes after a human function response.
* **When it fits:** the human step is entirely inside one invocation and does not cross processes.
* **If forced:** approval state becomes part of the agent execution state; recovery after a UI restart needs an invocation id plus a durable session, creating a second authority alongside the existing run store; approval is also bound to protocol rounds and observation windows.
* **When we would adopt it:** when the human step is no longer bound to protocol rounds and does not need cross-process recovery.

### 4.4 ADK A2A Bridge

* **What it is:** `RemoteA2aAgent`/`to_a2a`, making an ADK agent an A2A consumer/server.
* **When it fits:** an ADK agent doing plain standard A2A.
* **If forced:** it models standard A2A Message/Task/status/artifact, not A2A-T performatives/rounds; the real EMS's webhook and long-task contract must remain under our control.
* **When we would adopt it:** if the server moves to ADK-native A2A, or we only implement the plain standard A2A path.

### 4.5 ADK Eval / OTel

* **What it is:** generic agent evaluation and GenAI semantic spans.
* **When it fits:** model-quality regression and standardized observability.
* **Current state:** our `/tester` plus the wire corpus is an oracle closer to the field; the custom tracing already has finer LLM/tool spans. They complement each other; one does not replace the other.
* **When we would adopt it:** as an incremental addition (OTel semconv, prompt regression), without replacing the existing system; do not add it without an external observability consumer, to avoid double-writing with the existing exporter.

---

## 5. Dynamic Workflow: Why There Is No Suitable Landing Point

### 5.1 What It Actually Provides

* Programmatic orchestration inside one invocation: loops, branches, and parallelism written in the host language.
* Node-level execution identity (`node_path`) and node-level timeout/retry/span.
* **A "checkpoint" is not independent storage; it is memoization of the session event log.** Each node's output is recorded; on resume, the same `invocation_id` replays the run, completed child nodes fast-forward, and the orchestrating node itself reruns from the top.

### 5.2 What It Is Not

* **It is not a Temporal-style durable workflow engine:** no durable timers, no external signal API, no multi-process workers.
* **It cannot be woken by a webhook:** resume happens only when the caller invokes `run_async` again.
* **Resume has prerequisites:** `ResumabilityConfig` + a durable session + the original `invocation_id` + deterministic call order.
* **Side effects are at-least-once:** on resume, an interrupted node reruns from the top and earlier side effects may repeat.

### 5.3 Our Relationship to It

**Same style, different runtime.** We orchestrate complex, iterative, externally driven flows in code, which is exactly the Dynamic style; but we do not have ADK's node identity, event replay, or `RequestInput`. The accurate description is: **an imperative, externally driven state machine whose decision step happens to be an ADK agent.**

### 5.4 Landing-Point Assessment

| Landing point | Verdict | Reason |
| --- | --- | --- |
| Decision turn | Not recommended | One LLM call plus one correction, nodes are seconds long; the benefit of skipping completed nodes is tiny, while an extra event/resume layer is added |
| Side-effect-free pre-send segment (intent → Task-T → validation → approval; no real control/change command is sent to the external EMS) | **Unnecessary** | The shape matches (no wire side effects + expensive steps + a real pause), but the only benefit is "one less recomputation after a restart", which does not justify a workflow runtime; if it matters, persist the products in the existing run store instead of adding a second recovery authority |
| The whole run | Not feasible | External waits cannot be checkpointed; webhooks cannot wake it; send side effects are at-least-once; there is no durable timer for day-scale tasks |

**Conclusion:** Dynamic Workflow's capabilities are real, but we have no contiguous segment where using it is "clearly better without adding risk". A POC for a runtime with limited benefit and a larger maintenance surface does not fit the current "field acceptance first" cadence.

## 6. Recommendation

* **Keep the current architecture:** ADK continues to own the two structured cognition points; the protocol, run lifecycle, long tasks, and identity routing remain deterministic.
* **Do not migrate orchestration, and do not run a POC for it:** the benefit does not cover the added runtime, resume semantics, and maintenance surface.
* **If we want to "go deeper with ADK":** prefer runtime capabilities that do not change the execution boundary — OTel semantic spans, complementary ADK eval use, and callbacks — and only when there is a concrete observability/evaluation need.
* **Server-side autonomous agents are a conditional projection:** if the product evolves into a server-side autonomous agent that owns its lifecycle and performs plan/act/verify internally, then revisit Graph/Dynamic Workflow.

**Re-evaluation triggers:** a server-side autonomous agent direction where run lifecycle is no longer driven by an external protocol and node-level durability/recovery is required; or ADK becoming a mandatory deployment/observability standard.

---

## 7. One-Liner and Q&A

> **One-liner:** ADK is an agent runtime, not a protocol runtime. We place ADK at the cognition boundary and leave the protocol and run lifecycle in deterministic code; this lets ADK's core capabilities do real work without letting the framework take over the part that must not fail. We evaluated both Graph and Dynamic Workflow item by item, but in the current scenario neither has a landing point that is "clearly better without adding risk", so we do not migrate orchestration; if the product evolves into a server-side autonomous agent, we will re-evaluate host orchestration.

**Q: Other projects use Graph/Workflow; why don't we?**
A: Graph/Workflow solve "multi-step orchestration inside one invocation". Our difficulty is the cross-network, cross-process, cross-human run lifecycle; Workflow does not remove those difficulties and would instead conflict with the four hard constraints.

**Q: Is it because the team does not know how to use Workflow?**
A: No. We checked each claim: Dynamic Workflow's checkpoint depends on the session event log, the invocation id, and deterministic call order; it cannot be woken by a webhook and has no durable timers. The decision turn has little benefit, the pre-send segment does not justify a runtime, and the whole run is infeasible. These conclusions are backed by the documentation and the source code.

**Q: How do you estimate the cost/benefit?**
A: Based on rewriting/retrofitting the existing state machine and adding recovery and double-write fallback tests, a mainline migration is roughly 25–40 person-days plus field verification, and it does not eliminate any known problem. Even a local pipeline still means maintaining a second node/resume semantics for limited benefit. The best return today is **not migrating**, and spending the effort on field acceptance and runtime contracts.

**Q: What if the ADK API changes next year?**
A: We rely on stable contracts (`LlmAgent`, `Runner`, `Session`, `output_schema`, plugins), not private APIs; the protocol and run state are not inside ADK, so upgrades do not touch the mainline. The smaller the Workflow surface, the smaller the upgrade surface.

**Q: Can someone else maintain this?**
A: The protocol logic is an ordinary Python state machine plus roughly 1,950 deterministic tests; ADK only handles the two structured model calls. That is easier to take over than hiding the whole flow inside a framework.

---

## Appendix: Main Evidence

| Conclusion | Evidence |
| --- | --- |
| A2A-T extension semantics (Task-T, Negotiation-T performatives and the three negotiation kinds) | `README_zh.md:37`; `src/a2a_t/core/metadata.py:84-99`; `protocol/negotiation_kind.py:20-32`; `protocol/messages.py:1-10` |
| Per-run Runner construction/reuse and the process-wide shared SessionService | `ossagent/decision/provider.py:180-241,517-624`; `ossagent/runtime/service/run_manager.py:1777`; `ossagent/composition.py:24-137`; `ossagent/runtime/client_runtime.py:305-372`; `web/app.py:343-345` |
| Decision correction/fallback outside the agent | `ossagent/decision/provider.py:854-902`; `shared/model_factory.py:95-112`; `ossagent/understanding/processor.py:120-150` |
| Session sharing one database but not the tables, auxiliary-context role, and recovery via `ClientStore` | `ossagent/decision/provider.py:180-241,529-624`; `ossagent/runtime/store/store.py:68-144`; `ossagent/runtime/service/run_manager.py:730-832,1468-1494` |
| Explicit model-call bounds and deterministic closure | `ossagent/decision/provider.py:887-899`; `ossagent/understanding/processor.py:126-140`; `ossagent/runtime/client_flow.py:503-520,609-615` |
| One ADK run is an invocation; Graph/Dynamic live inside one stream | `adk-docs/docs/runtime/event-loop.md`; `graphs/index.md`, `graphs/dynamic.md` |
| Dynamic Workflow's checkpoint is session-event-log memoization | `runners.py` (append_event); `workflow/_dynamic_node_scheduler.py` |
| Resume requires `ResumabilityConfig` + a durable session + invocation id | `adk-docs/docs/runtime/resume.md`; `apps/_configs.py` |
| Tools are "at least once" on resume | `adk-docs/docs/runtime/resume.md` |
| Prebuilt Workflow Agents are deprecated | `adk-docs/docs/agents/workflow-agents/index.md` |
| `to_a2a` accepts a plain agent or a Workflow | installed package `a2a/utils/agent_to_a2a.py` |
| Node-level timeout/retry/parallel worker | `workflow/_node.py`, `_retry_config.py`, `_parallel_worker.py` |
| Current ADK call surface | `ossagent/understanding/reader.py`, `ossagent/decision/decision_model.py`, `ossagent/decision/provider.py`, `ossagent/understanding/processor.py`, `shared/adk_tracing.py`, `shared/model_factory.py` |
