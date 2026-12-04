# Tester architecture (delivery profile)

The system under test is the vendor EMS; the OSS Agent drives it as a real client. The tester
supplies inputs, runs batches, collects evidence and judges; it does not make protocol decisions.
The primary verdict is EMS acceptance; client decision quality has its own sheet.

## 1. Roles

| Party | Composition | Note |
|---|---|---|
| `/tester` | case catalog, batch execution, stage verdicts, xlsx report | drives and records only |
| OSS Agent | protocol runtime, decision model, slot-extraction gate | product under assessment; drives the SUT |
| Vendor EMS | vendor implementation | system under test |

## 2. Execution chain

```text
select cases and protocols → create batch → one client run per (case, protocol, round)
  → intent / task_t / validate (SDK stages, in process)
  → send / negotiate / accepted / working / final (runtime stages)
  → collect wire, trace and stage verdicts → xlsx report
```

- A batch has one item per `(case, protocol)` per round; rounds are expanded round-major.
- The stages are `intent`, `task_t`, `validate`, `send`, `negotiate`, `accepted`, `working`,
  `final`. `stopAfter` truncates the chain; the default is `accepted`, so a batch normally does
  not wait for the long-running Task.
- A batch stopping at an SDK stage starts no client run. Standard A2A items have no SDK stages;
  only the runtime chain applies.
- Every item run is forced to decision mode `auto`. The negotiation replies recorded in a case
  (`expect.protocols.<protocol>.negotiation.rounds`) are reference text for the report and are
  never replayed.
- A Modify case first seeds a baseline Create Task, then runs the Modify request against it.
- Missing or unknown case ids are skipped; the catalog is the only source of expectations.

### 2.1 Interception

- A blocked case with `blocked_followup` runs the original request first. The interception
  segment judges only the blocked validation; the replacement request runs only when the
  original was actually intercepted.
- If the original was not intercepted, the replacement is skipped, the validate verdict is
  demoted to `recorded`, and the case still passes. An interception miss is evidence, not a
  follow-up trigger.
- Full-flow runs record the run's own pre-send gate and follow the same hit/miss rule.

## 3. Corpus

`testing/corpus/cases/` holds 100 hand-maintained YAML files, ids 1–100. There is no index file
and no generator; the catalog reads the directory, and a contract test enforces the filename
pattern `<id>-<slug>-[blocked|pass|pass-with-terminology]-[Create|Modify].yaml`.

| Field | Content |
|---|---|
| `user_input` | operator request, used verbatim |
| `expect.intent` | 11-key structured intent contract |
| `expect.protocols.a2a-t` | `validate` outcome, `send`, `task_t` (8-section markdown), `negotiation` (`expected`, `expected_rounds`, `kinds`, reference `rounds`), `final_state`; optional `slot_errors` |
| `expect.protocols.a2a` | `negotiation` and `final_state` |
| `assert` | which stages and final states the verdict checks |
| `runner` | scenario, language, approval, timeout |
| `client_conditions` | optional natural-language client conditions (56 cases) |
| `blocked_followup` | replacement request for a blocked case (52 cases) |

`slot_errors` supports `code`, `slotName`, exact/contains message and a `facts` subset; no
current case uses it. `task_t` is present in all 100 cases.

## 4. Report

The workbook is written by `testing/tester/report.py`; labels follow the batch language.

| Sheet | When | Content |
|---|---|---|
| Arbitration | always | 28 reference columns plus 7 Langfuse columns; one row per item; adds a `Round` column for multi-round batches |
| Case results | always | identity, status, verdict reason, duration, tokens, run id, baseline, transport, discovery, interception columns, one status per stage, error |
| Stage diffs | always | field-level expected vs actual per stage |
| Summary | always | batch summary, `stopAfter`, `keepTasks`, `concurrency`, `rounds`, transport, discovery, batch id |
| Interaction messages | when an interaction cell exceeds the Excel limit | one row per frame, with a `part/total` marker for one oversized frame |
| Round summary | rounds > 1 | cross-round comparison |
| Batch plan | when a plan exists | protocol, environment, model, principles version, EMS version, stop-after, rounds |
| Client decision quality | when any item has a client-quality result | deterministic checks: expected action, dispatched performative, review, coverage |
| Client replies reference | when any item has reference replies | recorded per-round replies, export only |

Arbitration columns cover identity, expected and normalized Task-T, the original request,
interception evidence, intent reading and comparison, model answer, interaction messages,
trajectory, task state, negotiation triggered/succeeded, status, score, verdict reason and
notes.

- The interaction cell is one JSON object per row (`runId`, `frameCount`, `sources`,
  `frames[]`); every frame keeps all recorded fields. At the 32,000-character Excel limit the
  cell becomes a JSON pointer and the complete frame set moves to `Interaction messages`. Only
  a single oversized frame is split.
- Intent columns compare key sets, hierarchy and value types recursively; a semantically equal
  but structurally different answer is reported as such. Residual differences make the item
  `partial` and require review.
- A Task-T that differs from the expectation is a warning; the case verdict follows the server's
  `serverIntent`.
- The 7 Langfuse columns are input tokens, cached input tokens, output tokens, negotiation
  triggered, negotiation latency (ms), end-to-end latency (ms) and client interception count.
  Export accepts `langfuseColumns=auto|0|1`; missing credentials or a failed fetch leave blank
  cells and add a note.

## 5. State and reruns

- `/status` and `/api/status` are read-only across browsers: running batches, SDK pool usage,
  runs holding a remote Task, detached runs and process start time. There is no cancel action.
- A finished item can be rerun while the batch is running. Reruns share the batch's concurrency
  slots, release the previous remote Task, and record the previous attempt in `item.attempts`;
  an unfinished item is never re-executed.
- Concurrency defaults to 1 (max 32); rounds default to 1 (max 8). A multi-round batch cannot
  keep tasks.
- Browser consoles are isolated by the `a2at_tester_client` cookie; batch ownership follows that
  cookie.

## 6. Boundaries

- The tester does not modify the corpus or rewrite the operator's text.
- It does not decide protocol behaviour for the client; it compares observations with the case
  expectations.
- Acceptance must target the real EMS; the reference server is for pre-lab rehearsal only.
- The review, annotation and comparison consoles are not part of the delivery.
