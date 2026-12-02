# Tester architecture (delivery profile)

**In one sentence**: the system under test is the vendor NMS that is about to go live; the OSS
Agent drives it as a real client; the tester only supplies inputs, collects evidence and judges.
The primary verdict is NMS acceptance; client decision quality gets a separate sheet.

## 1. Roles

| Party | Composition | Note |
|---|---|---|
| Tester `/tester` | case catalog, batch execution, stage verdicts, xlsx report | drives and collects evidence only |
| OSS Agent | protocol runtime, decision model, slot-extraction gate | our product; both drives the SUT and is assessed on decision quality |
| Real NMS | vendor implementation | system under test |

## 2. Execution chain

```
select cases / protocol → create batch → start one client run per case
  → SDK slot extraction / Task-T generation (before send; a slot.* failure blocks)
  → A2A-T / standard A2A negotiation (answered by the decision model)
  → accepted / working / final observation
  → collect wire, trace, stage verdicts → xlsx report
```

- The client decision mode is always `live`; the negotiation replies recorded in each case
  (`expect.protocols.<protocol>.negotiation.rounds`) are expectation references only and are never
  replayed.
- Every stage is judged against the case's `expect`; an interception hit records the original
  request (record-only) and does not dispatch it.
- Acceptance must target the real NMS; the local reference server is for pre-lab rehearsal only.

## 3. Report

The xlsx contains: case results, stage details, intent comparison, the client decision-quality
sheet, interception evidence, the batch plan (environment / model / principles version / NMS
version) and cross-round stability. Wire evidence in the report must be verbatim, frame by frame,
never truncated.

- The "interaction frames" column is one JSON document per row (`runId` / `frameCount` / `sources`
  / `frames[]`); every frame keeps all recorded fields (request line, headers, body, each SSE
  event, webhook pushes and SDK-rejected frames), while the trace column stays a per-frame summary.
  When a cell exceeds the Excel limit it becomes a JSON pointer and the complete frame-by-frame JSON
  moves to the "interaction frames" sheet (one frame per row, split only for a single oversized
  frame).
- The "client intercepted" / "interception comparison" / "SDK interception error" columns come
  from the run's `task_validation` evidence, not from Langfuse: the comparison uses the **original
  case's** expectation (a follow-up request after interception may pass, but the original request
  must be intercepted); "SDK interception error" shows the verdict/code of both gates, original and
  dispatched, plus the per-slot errors.
- Intent columns are "expected intent" + "intent structure" + "differences between answer and
  reference": the structure column compares key sets, hierarchy and value types recursively
  (ignoring values, key order and array order); a semantically equal but structurally different
  result is shown as "semantically equal, structurally different".
- When Langfuse is configured, five metric columns are appended at the end (input tokens / cached
  input tokens / negotiation triggered / negotiation latency / client interception count); the
  output tokens, total tokens, negotiation rounds and end-to-end latency that duplicate other
  columns were removed. Without configuration or when fetching fails they stay blank with a note.
- A Task-T that differs from the case expectation is a warning only; the case verdict follows the
  server's `serverIntent`.

## 4. State and reruns

- `/status` (`/api/status`) is a cross-browser read-only view: running batches, SDK pool usage,
  runs holding a remote Task, detached runs and the process start time. It offers no cancellation.
- While a batch is running, a case that already finished can be rerun; reruns share the batch's
  `batch.concurrency` slots and never re-execute an unfinished row.

## 5. Boundaries

- The tester does not modify the case corpus and does not rewrite the operator's text.
- The tester does not make protocol decisions for the client; it only compares observed results
  with expectations.
- The review / annotation / comparison consoles are not part of the delivery.
