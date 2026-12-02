# Field notes — real-NMS integration

Operational notes for the delivered live profile. The demo-era notes about offline/scripted runs,
the OSS proxy, MIE approval and the observation consoles no longer apply.

## Before the first run

1. Fill `env.example` → `.env`: model endpoint, `A2AT_SAMPLE_NMS_*` and the callback public URL.
2. Keep `A2AT_SAMPLE_LONG_TASK_TRACKING=1`; a real NMS Task often outlives the synchronous window.
3. Start clean: `python run_demo.py --stop`, then the target mode. Do not reuse a process started
   with another configuration.

## Evidence to collect

- `RUN_DIR/.env`, `RUN_DIR/pids.json` and the process logs;
- `runs/<runId>/wire.jsonl` (every A2A frame, verbatim);
- `runs/<runId>/server-trace.jsonl` when the local reference server is used;
- the run id, instance/port/model, the operator's original request and the observed Task-T.

## Common symptoms

| Symptom | Check |
|---|---|
| NMS pushes never arrive | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`, firewall/NAT, receiver port |
| Run ends before the NMS Task | long-task tracking and the poll interval budget |
| Task-T blocked by slot extraction | operator text, `slot.*` error code, model endpoint |
| Task stuck in `SUBMITTED` | vendor status push/subscription; wire log shows whether a push arrived |

## Run and Task states

```mermaid
stateDiagram-v2
    [*] --> Intake
    Intake --> Blocked: slot.* failure
    Intake --> TaskTReady: Task-T generated
    TaskTReady --> Dispatched
    Dispatched --> Waiting: SUBMITTED
    Waiting --> Working: WORKING
    Working --> Negotiating: INPUT_REQUIRED / Negotiation-T propose
    Negotiating --> Negotiating: next round
    Negotiating --> Working: accept
    Negotiating --> Terminal: reject / abort / round budget exhausted
    Waiting --> Terminal: FAILED / CANCELED
    Working --> Terminal: COMPLETED / FAILED / CANCELED
    Terminal --> Report
    Report --> [*]
    Blocked --> [*]
```

The run lifecycle is separate from the HTTP/SSE observation window. Long-task tracking keeps
`Waiting`/`Working` alive after the synchronous window; only a downstream terminal state, an
explicit cancel or an operator stop ends the run.

## Rules

- The operator's original text is the only Task-T input; never "fix" it in the client.
- Approvals beyond approval 1 belong to the vendor NMS.
- Trace/Langfuse/metrics failures are best effort and never change a protocol result.
