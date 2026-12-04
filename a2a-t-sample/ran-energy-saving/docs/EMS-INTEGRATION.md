# Connecting the RAN energy-saving sample to a real EMS

This guide is for engineers who have the sample code and need to run it against a customer's live
EMS. It covers what to ask the customer for, how to fill `.env`, why
each item is needed, and the problems that most often block an integration.

Example values use `<...>` placeholders. Never write real credentials into a document or a commit.

## 1. Information to request from the customer

Ask for these in order; the sample cannot start without them.

| # | Information | Why | Configuration key |
|---|---|---|---|
| 1 | EMS northbound address (IP/host) | Every call targets it | See #2 and #3 |
| 2 | **A2A endpoint path** (for example `/a2a/json`) | Message entry point | `A2AT_SAMPLE_EMS_A2A_BASE` |
| 3 | **Session token endpoint URL** | Obtains the auth token | `A2AT_SAMPLE_EMS_TOKEN_URL` |
| 4 | **Northbound user + password** | Exchanges for a token | `A2AT_SAMPLE_EMS_TOKEN_USER` / `_VALUE` |
| 5 | **Reachable callback URL** (the customer network can reach this host) | The EMS pushes Task state asynchronously | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` |
| 6 | **Region name** | Region in the request body | `A2AT_SAMPLE_EMS_REGION` |
| 7 | Whether the certificate is self-signed | Decides whether TLS verification is disabled | `A2AT_SAMPLE_EMS_VERIFY_TLS` |
| 8 | Supported protocol: A2A-T or standard A2A | Decides `--protocol` | command-line flag |

> **#2 and #3 are the two most commonly wrong items.** Many EMS deployments put the A2A endpoint
> and the authentication endpoint on **different ports** (field deployments commonly use `31127`
> for A2A and `27417` for sessions). Ask the customer for the **complete URLs**; do not assemble
> them yourself.

### 1.1 Verify the token first

Verify the token on its own before debugging the A2A endpoint:

```bash
# Replace <...> with the customer's values.
curl -sk -X PUT '<A2AT_SAMPLE_EMS_TOKEN_URL>' \
  -H 'Content-Type: application/json' \
  -d '{"grantType":"password","userName":"<user>","value":"<password>"}'
```

- **Success**: the JSON response carries `accessSession` and `expires` (seconds, commonly 1800).
- **Failure**: the response is `{"exceptionId":"user.login.user_or_value_invalid",...}` — the user
  or password is wrong, or the account is locked. **This is a credential problem, not a code
  problem**; do not spend time debugging the sample.

### 1.2 Verify the A2A endpoint

Use the `accessSession` to verify the A2A endpoint:

```bash
curl -sk '<A2AT_SAMPLE_EMS_A2A_BASE>/tasks' \
  -H "Authorization: Bearer <accessSession>" -H 'Accept: application/json'
```

A task list means the A2A endpoint works. This separates "wrong A2A address" from "business
error" before a run.

### 1.3 Match the case data to the customer network

The tester corpus and the presentation scenarios ship with example network elements (NEs) and a
placeholder region, for example `BTS59005G101_246_11_8`, `NRDT_Peru_102_63_21_15`,
`LTE_81255_Lampsite`, `LTE_RF_1039` and `A2ATestRegion`. Replace them with the NEs and region the
customer's EMS actually serves before the first run: the EMS rejects unknown sites, and a
negotiation only happens for sites that exist.

- `testing/corpus/cases/*.yaml`: `user_input`, the expected intent (`Scenario-based energy
  saving`), `task_t`, and the negotiation rounds all carry the names.
- `ossagent/business/scenario.py`: the presentation scenarios' default requests and `siteList`.
- Local `tests/` fixtures that assert the same text must be updated with the cases.

The names are request content only and do not change A2A-T. `A2AT_SAMPLE_EMS_REGION` sets the
region the local reference server serves in `--ems` mode; the cases carry the region in their own
request text, so update both to match the live network.

## 2. `.env` configuration

Start clean before a live attempt: run `python run_demo.py --stop`, then start the target mode. Do
not reuse a process that was started with another configuration.

### 2.1 EMS connection (required)

```dotenv
# Complete A2A endpoint, ending in /a2a/json (a trailing slash is removed)
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json

# Session token endpoint
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions

# Northbound account
A2AT_SAMPLE_EMS_TOKEN_USER=<northbound-user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>

# Disable TLS verification for a self-signed certificate; use true for a trusted certificate
A2AT_SAMPLE_EMS_VERIFY_TLS=false

# Region served by the EMS (it overrides the scenario default in --ems mode)
A2AT_SAMPLE_EMS_REGION=<served-region>

# Raw exchange log; keep it on while integrating
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

**Four keys are required** (`A2A_BASE`, `TOKEN_URL`, `TOKEN_USER`, `TOKEN_VALUE`). If any is
missing, startup fails with:

```text
EmsConfigError: EMS configuration is missing A2AT_SAMPLE_EMS_xxx, ...
```

### 2.2 Callback receiver (required)

A real EMS does **not** return the final result in the HTTP response; it pushes state through a
webhook. The host must expose a callback address the customer network can reach.

```dotenv
# Local listener (bound to 127.0.0.1 by default)
A2AT_SAMPLE_WEBHOOK_HOST=127.0.0.1
A2AT_SAMPLE_WEBHOOK_PORT=9000

# Important: an address the customer network can reach. When it is empty the bind address is
# used; if the customer network cannot reach that address every push is lost and the task
# appears to never finish.
A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook

# Callback authentication (the EMS sends it; the sample verifies it)
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>
A2AT_SAMPLE_WEBHOOK_IDLE_TIMEOUT=120
```

> If the host has no public address, the customer must provide a reverse proxy / port mapping, or
> forward the callback from their side.

### 2.3 Transport

```dotenv
# sse is for the local demo only. A real EMS uses webhook.
A2AT_SAMPLE_TRANSPORT=webhook
```

### 2.4 Long-running task tracking

Real energy-saving tasks run for a long time; the client keeps tracking the remote Task after the
observation window:

```dotenv
A2AT_SAMPLE_LONG_TASK_TRACKING=1
A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS=120
A2AT_SAMPLE_EMS_POLL_AFTER_SECONDS=120
A2AT_SAMPLE_EMS_STATE_POLL_SECONDS=15
```

### 2.5 Timeouts (normally unchanged; raise them for a slow EMS)

| Key | Default | Meaning |
|---|---|---|
| `A2AT_SAMPLE_EMS_REQUEST_TIMEOUT_SECONDS` | 120 | Budget for one GET / poll / cancel / token call |
| `A2AT_SAMPLE_EMS_SEND_TIMEOUT_SECONDS` | 300 | Budget for one message send |
| `A2AT_SAMPLE_EMS_IDLE_TIMEOUT_SECONDS` | 120 | How long an SSE stream may stay silent |

> When the EMS-side LLM is slow (single calls of 70–260 seconds have been observed), raise
> `SEND_TIMEOUT` and `REQUEST_TIMEOUT` accordingly.

## 3. EMS interface list (whitelist)

The sample calls only these interfaces; the customer can use the list for allow-listing:

| Method | Path (relative to `A2AT_SAMPLE_EMS_A2A_BASE`) | Purpose |
|---|---|---|
| PUT | `<A2AT_SAMPLE_EMS_TOKEN_URL>` (separate URL) | Obtain a token |
| POST | `/message:send` | Send a message (Create / Modify / negotiation answer) |
| GET | `/tasks` | List tasks (progress inside the observation window) |
| GET | `/tasks/{taskId}` | Read one task's state |
| POST | `/tasks/{taskId}:cancel` | Cancel a task |

Headers: `Authorization: Bearer <accessSession>`, `Accept: application/json`; A2A-T also carries
`A2A-Extensions`.

**Outbound**: this host → the EMS `A2A_BASE` port and `TOKEN_URL` port.
**Inbound**: the EMS → this host's `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`.

Both directions must be open; opening only the outbound direction is not enough.

## 4. Problems that most often block an integration

These are ordered by how often they occur in the field.

### 4.1 The token endpoint works but the account is rejected

```text
EmsAuthError: EMS token request returned HTTP 400:
{"exceptionId":"user.login.user_or_value_invalid",...}
```

**Cause**: wrong user/password, a locked account, or a password changed during the integration.
**Action**: confirm the credentials with the customer. **The sample cannot work around this**; do
not spend time checking the code. The sample refreshes the token 60 seconds before expiry, so a
long run does not break on token expiry.

### 4.2 The webhook is registered only on the Create message

The sample registers `taskPushNotificationConfig` only on the message that **creates the Task**.
Reasons:

- Modify continues an existing Task, so the registration remains valid;
- registering a second time for the same Task makes the EMS return `"config already exists"`;
- a negotiation answer creates no Task, so the EMS rejects a push configuration on it.

The customer EMS must support **"register once at creation, reuse afterwards"**. If their
implementation requires registration on every message, change the registration condition in
`EmsClient.send` on the sample side.

### 4.3 Create with a push configuration returns 500 `Agent openTaskStream failed`

```text
HTTP 500 {"error":{"code":500,"status":"INTERNAL","message":"Agent openTaskStream failed"}}
```

This is an **EMS-side task-stream failure**, not a request-body problem. Verify by sending a bare
Create **without** `configuration`; a 200 means the request shape is fine and the EMS stream is in
a bad state.

Common EMS-side causes: stale non-terminal tasks exhausting a quota, an unreleased SSE lock, or a
service restart in progress. **Action**: ask the customer to clean up their non-terminal tasks or
restart the EMS agent service.

### 4.4 `TASK_STREAM_CONFLICT` (409)

The EMS believes the previous stream is still open. The sample **retries twice with backoff**
(2 s, 4 s), reusing the same `messageId`, so a EMS that deduplicates by `messageId` will not
execute the answer twice.

The sample does **not** retry the other form, `Agent SSE lock already held` (HTTP 500). A retry
there could apply the same answer twice; it reports the error and leaves the decision to a human.

### 4.5 A task never finishes

Three common causes, most likely first:

1. **`WEBHOOK_PUBLIC_URL` is unreachable from the customer network** → every push is lost. Check
   `runs/<runId>/wire.jsonl` for an outbound record without a matching inbound one.
2. **The EMS never pushes a final state**, only intermediate states such as `INPUT_REQUIRED` →
   check whether `status.timestamp` from `/tasks/{id}` has been unchanged for a long time.
3. **The EMS is replaying an old state** → compare `status.timestamp` with the current request
   time; a difference of tens of minutes means a replay, not this task's result.

### 4.6 Idempotency: can a retry apply the answer twice

- The sample reuses the same `messageId` when it retries.
- The customer EMS **should deduplicate by `messageId`**; otherwise a retry after a network
  hiccup may execute the answer twice.

Confirm this with the customer during the integration.

## 5. Troubleshooting

### 5.1 Turn on the raw exchange log

```dotenv
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

Each run directory then contains `runs/<runId>/wire.jsonl`: one request/response per line, with
method, URL, redacted headers and the complete body. **Look here first** for an integration
problem.

### 5.2 Task-pool snapshot

```text
GET <A2AT_SAMPLE_EMS_A2A_BASE>/tasks
```

The EMS usually keeps only the latest 50 tasks. Check two things:

- **The number of non-terminal tasks**: many `TASK_STATE_WORKING` / `SUBMITTED` /
  `INPUT_REQUIRED` tasks consume the quota;
- **`status.timestamp`**: tells whether the state is a replay.

### 5.3 Layered diagnosis

When the integration does not work, follow this order to find the failing layer quickly:

```text
1. Does the token endpoint work?      -> 4.1
2. Does A2A /tasks work?              -> the curl in 1.2
3. Does message:send work?            -> pair the out/in records in wire.jsonl
4. Do webhooks arrive?                -> EMS-side callback log + local wire.jsonl
5. Does the task state advance?       -> status.timestamp from /tasks/{id}
```

### 5.4 Symptom table

| Symptom | Check |
|---|---|
| EMS pushes never arrive | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`, firewall/NAT, receiver port |
| The run ends before the EMS Task | long-task tracking and the poll interval budget |
| Task-T blocked by slot extraction | operator text, `slot.*` error code, model endpoint |
| Task stuck in `SUBMITTED` | vendor status push/subscription; whether the wire log received a push |

### 5.5 Evidence to collect

- `RUN_DIR/.env`, `RUN_DIR/pids.json` and the process logs;
- `runs/<runId>/wire.jsonl` (every A2A frame, verbatim);
- `runs/<runId>/server-trace.jsonl` when the local reference server is used;
- the run id, instance/port/model, the operator's original request and the observed Task-T.

## 6. Run and Task states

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

## 7. One-page quick reference

```dotenv
# Connection
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions
A2AT_SAMPLE_EMS_TOKEN_USER=<user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>
A2AT_SAMPLE_EMS_VERIFY_TLS=false
A2AT_SAMPLE_EMS_REGION=<region>
A2AT_SAMPLE_EMS_WIRE_LOG=1

# Callback (must be reachable from the customer network)
A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>

# Transport
A2AT_SAMPLE_TRANSPORT=webhook
A2AT_SAMPLE_LONG_TASK_TRACKING=1
```

After startup, confirm the addresses in the log match the endpoint:

```text
agent discovered: url=https://<ems-host>:31127/a2a/json discovery=ems
EMS webhook mode: push_url=https://<your-host>:9000/webhook run=<runId>
EMS session token acquired (ttl=...)
```

- `push_url` must be the configured `WEBHOOK_PUBLIC_URL`, not `127.0.0.1`;
- `agent discovered` must show the customer's A2A endpoint, not the local reference server.

Fix the configuration before debugging anything else when an address is missing or wrong.

## 8. Rules

- The operator's original text is the only Task-T input; never "fix" it in the client.
- Approvals beyond approval 1 belong to the vendor EMS.
- Trace/Langfuse/metrics failures are best effort and never change a protocol result.
