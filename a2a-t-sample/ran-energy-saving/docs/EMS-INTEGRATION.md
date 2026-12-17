# Connecting the sample to a real EMS

This guide is for engineers who have the sample code and need to run it against a customer's
live EMS: what to request, how to fill `.env`, which interfaces the client calls, and which
failures most often block an integration. Values use `<...>` placeholders; never commit real
credentials.

## 1. Information to request

| # | Information | Why | Key |
|---|---|---|---|
| 1 | EMS northbound address and **complete A2A URL** (for example `/a2a/json`) | every call targets it | `A2AT_SAMPLE_EMS_A2A_BASE` |
| 2 | **Complete session-token URL** | obtains the bearer token | `A2AT_SAMPLE_EMS_TOKEN_URL` |
| 3 | Northbound user and password | exchanged for a token | `A2AT_SAMPLE_EMS_TOKEN_USER` / `_VALUE` |
| 4 | **Callback URL reachable from the customer network** | the EMS pushes Task state asynchronously | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` |
| 5 | Served region name | region profile and Modify baseline | `A2AT_SAMPLE_EMS_REGION` |
| 6 | Whether the TLS certificate is self-signed | decides TLS verification | `A2AT_SAMPLE_EMS_VERIFY_TLS` |
| 7 | Supported protocol: A2A-T or standard A2A | decides `--protocol` | CLI flag |
| 8 | Whether the EMS deduplicates by `messageId` | safe retry after a conflict | integration question |

> Items 1 and 2 are the most common mistakes. Deployments often put A2A and session endpoints on
> different ports (field examples: `31127` for A2A, `27417` for sessions). Ask for complete URLs;
> do not assemble them.

### 1.1 Verify the token first

```bash
curl -sk -X PUT '<A2AT_SAMPLE_EMS_TOKEN_URL>' \
  -H 'Content-Type: application/json' \
  -d '{"grantType":"password","userName":"<user>","value":"<password>"}'
```

- Success: HTTP 200 with `accessSession` and `expires` (seconds, commonly 1800).
- Failure: `{"exceptionId":"user.login.user_or_value_invalid",...}` means wrong credentials or a
  locked account. This is not a code problem.

### 1.2 Verify the A2A endpoint

```bash
curl -sk '<A2AT_SAMPLE_EMS_A2A_BASE>/tasks' \
  -H "Authorization: Bearer <accessSession>" -H 'Accept: application/json'
```

A task list means the endpoint works. This separates a wrong address from a business error
before a run.

### 1.3 Match the request text to the served network

The corpus and the presentation scenarios carry example network elements and a placeholder
region (for example `BTS59005G101_246_11_8`, `NRDT_Peru_102_63_21_15`, `LTE_81255_Lampsite`,
`LTE_RF_1039`, `A2ATestRegion`). The EMS rejects unknown sites, and a negotiation only happens
for sites it serves. Replace these names in:

- `testing/corpus/cases/*.yaml`: `user_input`, the expected intent, `task_t` and the recorded
  negotiation rounds;
- `ossagent/business/scenario.py`: the presentation requests and the Task-T feasibility context;
- any local test fixture that asserts the same text.

There is no EMS site-list configuration key: the retired `A2AT_SAMPLE_EMS_SITES` is ignored, and
site names are request content. `A2AT_SAMPLE_EMS_REGION` sets the served region used by the
region profile and the Modify baseline in `--ems` mode; update it together with the case text.

## 2. `.env` configuration

Start clean before a live attempt: `python run_demo.py --stop`, then start the target mode. Do
not reuse a process started with another configuration.

### 2.1 EMS connection

```dotenv
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions
A2AT_SAMPLE_EMS_TOKEN_USER=<northbound-user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>
A2AT_SAMPLE_EMS_VERIFY_TLS=false
A2AT_SAMPLE_EMS_REGION=<served-region>
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

The first four are required. Startup fails with `EMS discovery requires ...` when configuration
is loaded, or with `EmsConfigError: EMS configuration is missing ...` when the client builds its
EMS settings. A trailing slash on the A2A base is removed.

### 2.2 Callback receiver

A real EMS does not return the final result in the HTTP response; it pushes state to a webhook.

```dotenv
A2AT_SAMPLE_WEBHOOK_HOST=127.0.0.1
A2AT_SAMPLE_WEBHOOK_PORT=9000
A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>
A2AT_SAMPLE_WEBHOOK_IDLE_TIMEOUT=120
```

When `PUBLIC_URL` is empty the bind address is used. If the customer network cannot reach that
address, every push is lost and the task appears to never finish. If the host has no public
address, ask the customer for a reverse proxy, port mapping or callback forwarding.

`WEBHOOK_HOST`, `WEBHOOK_PORT`, `PUBLIC_URL` and `WEBHOOK_TOKEN` belong to the Web UI process.
They are written into the per-run `.env`, but a shell export overrides that file; do not export
them in a shared shell.

### 2.3 Transport and long tasks

```dotenv
# sse is for local runs only; a real EMS uses webhook.
A2AT_SAMPLE_TRANSPORT=webhook

A2AT_SAMPLE_LONG_TASK_TRACKING=1
A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS=120
A2AT_SAMPLE_EMS_POLL_AFTER_SECONDS=120
A2AT_SAMPLE_EMS_STATE_POLL_SECONDS=15
```

Long-task tracking is off in code and set to `1` in the delivered template. Without it a run
ends at the flow boundary as `incomplete` after the observation window.

### 2.4 Timeouts

| Key | Default | Meaning |
|---|---:|---|
| `A2AT_SAMPLE_EMS_REQUEST_TIMEOUT_SECONDS` | 120 | one GET / poll / cancel / token call |
| `A2AT_SAMPLE_EMS_SEND_TIMEOUT_SECONDS` | 300 | one message send |
| `A2AT_SAMPLE_EMS_IDLE_TIMEOUT_SECONDS` | 120 | how long an SSE stream may stay silent |

When the EMS-side model is slow (field calls of 70–260 s have been observed), raise the send and
request budgets.

## 3. Interface whitelist

| Method | Path | Purpose |
|---|---|---|
| PUT | `<A2AT_SAMPLE_EMS_TOKEN_URL>` | obtain a session token |
| POST | `<A2A_BASE>/message:send` | non-streaming message send |
| POST | `<A2A_BASE>/message:stream` | streaming send (SSE) |
| GET | `<A2A_BASE>/tasks` | list tasks |
| GET | `<A2A_BASE>/tasks/{taskId}` | read one task |
| POST | `<A2A_BASE>/tasks/{taskId}:cancel` | cancel a task |

Request headers: `Authorization: Bearer <accessSession>`, `X-Auth-Token`, `A2A-Version: 1.0`,
`Accept: application/json` or `text/event-stream`; A2A-T adds `A2A-Extensions` and
`X-A2A-Extensions`; traced calls add `traceparent`.

**Outbound**: this host → the EMS A2A and token ports.
**Inbound**: the EMS → `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`.
Both directions must be open.

## 4. Failures that block an integration

### 4.1 Credentials rejected

```text
EmsAuthError: EMS token request returned HTTP 400:
{"exceptionId":"user.login.user_or_value_invalid",...}
```

Wrong user/password, a locked account, or a password changed during the integration. Confirm the
credentials; the client cannot work around this. The token is refreshed 60 s before expiry, so a
long run does not break on expiry.

### 4.2 Push configuration registered only on the creating send

The client registers `taskPushNotificationConfig` only on the message that creates the Task:

- Modify continues the existing Task, so the registration stays valid;
- a second registration for the same Task makes some EMS return "config already exists";
- a negotiation answer creates no Task, so a push configuration on it is rejected.

The vendor must support "register once at creation, reuse afterwards". If their implementation
requires registration on every message, change the registration condition in
`ossagent/runtime/transport/webhook.py`.

### 4.3 Create with a push configuration returns 500

```text
HTTP 500 {"error":{"code":500,"status":"INTERNAL","message":"Agent openTaskStream failed"}}
```

This is an EMS-side task-stream failure, not a request-body problem. Prove it by sending a bare
Create without `configuration`; a 200 means the request shape is fine and the EMS stream is in a
bad state. Typical causes: stale non-terminal tasks exhausting a quota, an unreleased SSE lock,
or a restart in progress. Ask the customer to clean up tasks or restart the EMS agent service.

### 4.4 `TASK_STREAM_CONFLICT` (409)

The EMS believes the previous stream is still open. The client retries twice (2 s, 4 s) with the
same `messageId`, so a vendor that deduplicates by `messageId` does not execute the answer twice.

`Agent SSE lock already held` (HTTP 500) is not retried: a retry could apply the same answer
twice. The error is reported and left to a human.

### 4.5 A task never finishes

Check, most likely first:

1. **`WEBHOOK_PUBLIC_URL` unreachable from the customer network** → pushes are lost. Look for an
   outbound record in `wire.jsonl` without a matching inbound one.
2. **The EMS never pushes a final state**, only intermediate states → compare `status.timestamp`
   from `/tasks/{id}` across polls.
3. **The EMS replays an old state** → compare `status.timestamp` with the current request time; a
   gap of tens of minutes means a replay.

### 4.6 Idempotency

The client reuses the same `messageId` on retry. The customer EMS should deduplicate by
`messageId`; otherwise a retry after a network hiccup may execute the answer twice. Confirm this
during the integration.

## 5. Troubleshooting

### 5.1 Raw wire log

```dotenv
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

Each run then has `runs/<runId>/wire.jsonl`: one request/response per line with method, URL,
redacted headers and the complete body. Frames rejected before the log go to `wire-error.jsonl`.
Look here first.

### 5.2 Task snapshot

```text
GET <A2AT_SAMPLE_EMS_A2A_BASE>/tasks
```

The EMS usually keeps the latest 50 tasks. Check the number of non-terminal tasks (they consume
the quota) and `status.timestamp` (whether a state is a replay).

### 5.3 Layered diagnosis

```text
1. Does the token endpoint work?      -> 4.1
2. Does /tasks work?                  -> curl in 1.2
3. Does message:send work?            -> pair out/in records in wire.jsonl
4. Do webhooks arrive?                -> EMS callback log + local wire.jsonl
5. Does the task state advance?       -> status.timestamp from /tasks/{id}
```

### 5.4 Symptom table

| Symptom | Check |
|---|---|
| EMS pushes never arrive | `WEBHOOK_PUBLIC_URL`, firewall/NAT, receiver port |
| Run ends before the EMS Task | long-task tracking and the poll budget |
| Task-T blocked by slot extraction | operator text, `slot.*` code, model endpoint |
| Task stuck in `SUBMITTED` | vendor push/subscription; whether `wire.jsonl` received a push |
| 409 on a follow-up | vendor stream still open; the client retried twice |

### 5.5 Evidence to collect

- `RUN_DIR/.env`, `RUN_DIR/pids.json` and process logs;
- `runs/<runId>/wire.jsonl` (every frame, verbatim) and `wire-error.jsonl`;
- `runs/<runId>/server-trace.jsonl` when the reference server is used;
- run id, instance/port/model, the operator's original request and the observed Task-T.

## 6. Run and Task states

```mermaid
stateDiagram-v2
    [*] --> Intake
    Intake --> Blocked: slot.* failure
    Intake --> TaskTReady: Task-T generated
    TaskTReady --> Dispatched
    Dispatched --> Waiting: SUBMITTED
    Waiting --> Working: WORKING
    Working --> Negotiating: INPUT_REQUIRED / propose
    Negotiating --> Negotiating: next round
    Negotiating --> Working: accept
    Negotiating --> Terminal: reject / abort / budget exhausted
    Waiting --> Terminal: FAILED / CANCELED
    Working --> Terminal: COMPLETED / FAILED / CANCELED
    Terminal --> Report
    Report --> [*]
    Blocked --> [*]
```

The run lifecycle is separate from the HTTP/SSE observation window. Long-task tracking keeps
`Waiting`/`Working` alive after the synchronous window; only a downstream terminal state, an
explicit cancel or an operator stop ends the run.

## 7. One-page reference

```dotenv
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions
A2AT_SAMPLE_EMS_TOKEN_USER=<user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>
A2AT_SAMPLE_EMS_VERIFY_TLS=false
A2AT_SAMPLE_EMS_REGION=<region>
A2AT_SAMPLE_EMS_WIRE_LOG=1

A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>

A2AT_SAMPLE_TRANSPORT=webhook
A2AT_SAMPLE_LONG_TASK_TRACKING=1
```

After startup, confirm the log addresses:

```text
agent discovered: url=https://<ems-host>:31127/a2a/json discovery=ems
EMS webhook mode: push_url=https://<your-host>:9000/webhook run=<runId>
EMS session token acquired (ttl=...)
```

- `push_url` must be the configured public URL, not `127.0.0.1`;
- `agent discovered` must show the customer endpoint, not the reference server.

Fix configuration before debugging anything else when an address is wrong.

## 8. Rules

- The operator's original text is the only Task-T input; never "fix" it in the client.
- Approvals beyond approval 1 belong to the vendor EMS.
- Trace, Langfuse and metric failures are best effort and never change a protocol result.
