# Simulated OSS Agent

# Overview

- **Purpose**
  
  Builds a Simulated OSS Agent for RAN energy-saving use cases to showcase A2A- and A2A-T-based collaboration with a RAN Agent, supporting A2A and A2A-T lab testing.
- **Scenarios**
  
  - **UC1 — different throughput targets.** Energy-saving zones are categorized by scenario. Each scenario has its own peak and off-peak hours and its own target network throughput, so the energy-saving target differs per zone.
  - **UC2 — service resilience.** Energy transition, infrastructure conditions, climate challenges and geopolitics cause regional power outages. The energy-saving target of the affected zones must be modified to extreme energy saving for the outage period.

# Architecture

![Simulated OSS Agent architecture](docs/images/architecture.svg)

---

## Key Components & Features

**Chat UI**: Provides human-agent dialogue interaction capabilities, supporting manual entry of energy-saving task requests.

**Scripted Tester**: Provides batch test case execution capabilities. Requires no manual operation during test case execution.

**Agent Core**

- **Intent understanding**: Understands the intent of user-entered energy-saving requests and shows the detailed intent results in the Chat UI.
- **Task and session store**: Provides persistent storage capabilities for tasks and sessions using SQLite.
- **Negotiation Decider**: When receiving a negotiation request from the RAN Agent, the Simulated OSS Agent makes a negotiation decision and replies with the result. The decision-making logic is implemented by the Negotiation Decider using ADK. Furthermore, two operating modes are provided to support Chat UI and Scripted Tester:
  
  - **Auto Mode (for Scripted Tests):** Automatically sends the Negotiation Decider's decision to the RAN Agent via the A2A/A2A-T Client. This is designed for batch testing with the Scripted Tester, requiring no human chat interaction.
  - **Confirm Mode (for Chat UI):** Displays the Negotiation Decider's decision in the Chat UI for manual confirmation before sending it to the RAN Agent via the A2A/A-T Client.
- **A2A/A2A-T Client**
  
  - **A2A Client**: Dispatches user input requests to the RAN Agent over the standard A2A protocol.
  - **A2A-T Client:** Integrates the A2A-T SDK on top of the A2A Client. By invoking the A2A-T SDK APIs, it intercept requests that do not meet the template constraints and trigger a request refinement process. This ensures that the refined requests accurately, clearly, and completely express the original intent while complying with the template constraints, thereby improving the accuracy of inter-agent collaboration.
  - **Webhook Receiver**: Exposes callback interfaces on a separate listening port (default: 9000), supporting the RAN Agent in reporting notifications via Webhook callbacks.

**RAN Agent**: Implements A2A/A2A-T Server capabilities to handle Simulated OSS Agent energy-saving intents, including intent parsing, negotiation, task management, and reporting.

**Observability Backend**

- Supports OpenTelemetry integration for distributed tracing across AI agents and LLM applications. Commonly used Observability Platforms include Langfuse and LangSmith.
- Provides monitoring, debugging, and evaluation capabilities, including execution flows, latency, token usage, and cost analysis, supporting interaction evaluation between Simulated OSS Agent and RAN Agent over A2A/A2A-T.

## Limitations

- This implementation is a lightweight Simulated OSS Agent prototype and requires further enhancements in security, reliability, and negotiation decision-making.
- Currently, only Langfuse is integrated; LangSmith support will be added in the future.
- Supports only OpenAI-compatible LLMs.

# Repository layout

| Module                    | **Sub-module**         | **Directory**               | **Responsibility**                                           |
| ------------------------- | ---------------------- | --------------------------- | ------------------------------------------------------------ |
| **Chat UI**               |                        | `console/chat/`             | Main chat page providing execution controls, trace views, and task selection. |
| **Scripted Tester**       |                        | `console/tester/`           | Supports batch test case execution and generates test reports. |
| **Agent Core**            |                        | `ossagent/`                 | Core logic of the Simulated OSS Agent, split into functional modules. |
|                           | Intent Understanding   | `ossagent/intent/`          | Parses user input to extract intent and key information.     |
|                           | Task and Session Store | `ossagent/store/`           | Persists task and session data with SQLite storage support.  |
|                           | Negotiation Decider    | `ossagent/negotiation/`     | Determines how to negotiate with the peer and provides negotiation strategies and rationale. |
| **A2A/A2A-T Client**      |                        | `ossagent/a2a/`             | Communicates with the RAN Agent and receives pushed messages. |
|                           | A2A Client             | `ossagent/a2a/a2a_client/`  | A2A communication client responsible for message transport.  |
|                           | A2A-T Client           | `ossagent/a2a/a2at_client/` | Validates and builds payloads according to A2A-T protocol templates. |
|                           | Webhook Receiver       | `ossagent/a2a/webhook/`     | Receives messages pushed by the RAN Agent and dispatches them to the corresponding running task. |
| **Run Management**        |                        | `ossagent/run/`             | Manages the state, metrics, and execution records of a complete run. |
| **Component Assembly**    |                        | `ossagent/composition/`     | Creates and wires all modules together as the single assembly entry point. |
| **Scenarios**             |                        | `ossagent/scenarios/`       | Built-in scenarios and their manifest.                       |
| **Data model**            |                        | `data_model/`               | Data structures, protocol types, and constants shared across modules. |
| **Shared Infrastructure** |                        | `infra/`                    | Common capabilities including configuration, logging and tracing, model creation, metrics, and database utilities. |
| **Startup Entry Point**   |                        | `run_demo.py`               | Entry script for launching the web interface.                |

# Design

## Interaction Between Agent Core, Chat UI, and Scripted Tester

The Chat UI and Scripted Tester share the same Agent Core. The following highlights the core differences in how each entry point interacts with it.

| **Interaction Stage**             | **Chat UI and Agent Core**                                   | **Scripted Tester and Agent Core**                           |
| --------------------------------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| **User Interaction**              | Users enter requests manually through the Chat UI.           | Users only select a test case in the Scripted Tester without manual input. All test case requests, conditions, and negotiation principles are preconfigured. |
| **Request Dispatch**              | The Chat UI sends the user's request to the Agent Core with decision `mode="confirm"`. | The Scripted Tester sends the preconfigured request of the test case to the Agent Core with decision `mode="auto"`. |
| **A2A-T Validation Interception** | The Agent Core validates the request using the A2A-T SDK and returns an error message to the Chat UI. The user modifies and resubmits the request. If validation fails again, the user can continue retrying through the Chat UI. | When intercepted, the Scripted Tester automatically sends an updated request without manual confirmation. If the updated request is intercepted again by the Agent Core, the Scripted Tester ends the current test case, logs the execution result, and moves on to the next case. |
| **Negotiation Reply**             | Based on decision `mode="confirm"`, the Agent Core returns the negotiation reply to the Chat UI for the user to confirm or fill in. | Based on decision `mode="auto"`, the Agent Core sends the negotiation reply directly without manual confirmation. |

**Refer to the following two sequence diagrams for detailed interaction differences:**

- **Interaction Process Between Chat UI and Agent Core**

```mermaid
sequenceDiagram
    participant Engineer as User
    participant Chat as Chat UI
    participant Core as Agent Core
    participant SDK as A2A-T SDK
    participant EMS as RAN Agent

    Engineer->>Chat: Enter request
    Chat->>Core: Send request with decision mode=confirm
    Core->>SDK: Validate and build Task-T request payload per A2A-T template
    alt Validation fails
        loop User continues retrying
            SDK-->>Core: Intercept
            Core-->>Chat: Return invalid input error message
            Chat->>Engineer: Display error and ask user to modify
            Engineer-->>Chat: Submit modified request
            Chat->>Core: Retry
            Core->>SDK: Validate and build Task-T request payload
            Note over Chat,Core: If validation still fails, continue returning error messages
        end
    end
    Core->>EMS: Send Task-T
    loop Negotiation
        EMS-->>Core: PROPOSE
        Core->>Core: Decision model provides negotiation reply
        opt confirm mode
            Note over Engineer,Chat: User confirms or fills in the negotiation reply
            Core->>Chat: Request user to confirm or fill in negotiation reply
            Chat->>Engineer: Display recommended negotiation reply
            Engineer-->>Chat: Submit confirmed or filled negotiation reply
            Chat-->>Core: Return negotiation reply
        end
        Core->>EMS: ACCEPT, REJECT, or ABORT
    end
    EMS-->>Core: Energy-saving intent understanding result
    Core-->>Chat: Return result
    Chat-->>Engineer: Display result
```

- **Interaction Process Between Scripted Tester and Agent Core**

```mermaid
sequenceDiagram
    participant Engineer as User
    participant Tester as Scripted Tester
    participant Core as Agent Core
    participant SDK as A2A-T SDK
    participant EMS as RAN Agent

    Engineer->>Tester: Select test cases and start execution
    Note over Engineer,Tester: No manual action required during test case execution
    Tester->>Core: Send test case request with decision mode=auto
    Core->>SDK: Validate and build Task-T request payload per A2A-T template
    alt Validation fails
        SDK-->>Core: Intercept
        Core->>Tester: Return invalid input error message
        Note over Tester,Core: Automatically return updated request without manual confirmation
        Tester-->>Core: Return updated request
        Core->>SDK: Validate and build Task-T request payload
        Note over Tester,Core: If validation fails again, end current test case and proceed to the next
    end
    Core->>EMS: Send Task-T
    loop Negotiation
        EMS-->>Core: PROPOSE
        Core->>Core: Decision model provides negotiation reply
        Note over Core: Automatically send negotiation reply without manual confirmation
        Core->>EMS: ACCEPT, REJECT, or ABORT
    end
    EMS-->>Core: Energy-saving intent understanding result
    Core-->>Tester: Return test case execution result
    Tester-->>Engineer: Display test case execution result
```

## Simulated OSS Agent Negotiation Implementation

### Flow

The following sequence diagram illustrates how the Simulated OSS Agent processes an incoming A2A-T negotiation payload sent by the RAN Agent:

```mermaid
sequenceDiagram
    participant Core as Agent Core (flow controller)
    participant Decider as Negotiation Decider
    participant LLM as LLM
    participant SDK as A2A-T SDK
    participant EMS as RAN Agent

    EMS-->>Core: PROPOSE
    Core->>Core: Identify negotiation type
    Core->>Core: Structure proposal content
    alt auto
        Core->>Decider: Call Negotiation Decider
        Decider->>LLM: Request negotiation reply
        LLM-->>Decider: Negotiation reply
        Decider-->>Core: Recommended negotiation reply
    else confirm
        Core->>Decider: Call Negotiation Decider
        Decider->>LLM: Request negotiation reply
        LLM-->>Decider: Negotiation reply
        Decider-->>Core: Recommended negotiation reply
        Core->>Core: Wait for engineer to submit decision
    end
    Core->>SDK: Generate ACCEPT / REJECT / ABORT
    SDK-->>Core: Protocol message
    Core->>EMS: Send
```

**Notes:**

- `Agent Core (flow controller) ` is the functional block that invokes the `Negotiation Decider` upon receiving an A2A-T protocol reply, corresponding to `run_client_flow`. It identifies the negotiation type, structures the proposal, calls the Negotiation Decider, and generates and sends protocol messages. The flow component for handling standard A2A protocol replies is `run_pure_client_flow`.
- `Negotiation Decider`: Implemented based on `ADK LlmAgent`, calling the LLM to obtain a negotiation reply formatted as a JSON `NegotiationDecision`.

**Detailed Steps:**

The following sections describe in detail the key steps that `Agent Core (flow controller)` and `Negotiation Decider` perform during negotiation.

1. **Receive the RAN Agent's negotiation request**
   - Receive and parse the `PROPOSE` payload: read the negotiation content and related context fields (`templateUri`, `id`, `round`, `maxRounds`, and `performative`).
2. **Identify the negotiation type**
   - Identify whether the type is `information`, `target`, or `feasibility` from `templateUri`, the vendor's `negotiationType`, or the proposal title.
   - Return an error directly if the type cannot be identified; do not guess.
3. **Structure the proposal content**
   - Build a `NegotiationProposeView` from the RAN Agent's negotiation request and emit a `decision_requested` event so the UI displays that a decision is needed.
4. **Call the Negotiation Decider**
   - Invoke the Negotiation Decider (via `ADK LlmAgent`) to generate a recommendation.
5. **Generate the protocol message**
   - `accept`: Generate an `ACCEPT` message.
   - `reject` / `abort`: Generate the corresponding termination message.
   - Reuse the `round` value provided by the RAN Agent in the prior negotiation request without incrementing it on the client side.
6. **Send and determine whether to continue**
   - Wait for the RAN Agent's response after sending.
   - `reject` / `abort`: End the negotiation.
   - `accept`: If the response contains a new `PROPOSE`, continue to the next round; otherwise, conclude based on the task state.

### Negotiation Decider Data Model Definition

The Negotiation Decider returns one `NegotiationDecision` per round, and its data model is as follows:

| **Field**             | **Description**                                              |
| --------------------- | ------------------------------------------------------------ |
| `action`              | Supported values include `accept`, `reject`, `abort`, and `counter`. |
| `rationale`           | Human-readable reason shown in the Web UI.                   |
| `filled_params`       | Shared by A2A-T and A2A; structured data corresponding to the negotiation reply, used for internal data verification and confirmation. |
| `confirmed_intent`    | Used only by A2A-T; carries the negotiation reply when handling target negotiation with `action` set to `accept`. |
| `feasibility_summary` | Used only by A2A-T; carries the negotiation reply when handling feasibility negotiation with `action` set to `accept`. |
| `counter_proposal`    | Used only by A2A; carries the negotiation reply for target and feasibility negotiations. |
| `counter_params`      | Used only by A2A; structured data corresponding to `counter_proposal`, used for internal data verification and confirmation. |

## A2A/A2A-T Client

The Simulated OSS Agent directly integrates the **A2A Client SDK** and **A2A-T Client SDK**, rather than using the wrapped A2A Client capabilities in **ADK**.

Based on **ADK 2.16**, the wrapped A2A Client capabilities have the following limitations:

- ADK's `RemoteA2aAgent` does not support direct extension activation. The `RequestInterceptor` is required for indirect activation.
- ADK's `RemoteA2aAgent` does not support sending the `Push Notification Config` directly.
- When converting A2A Server responses into ADK Events, ADK does not retain non-standard A2A metadata. As a result, the Simulated OSS Agent cannot receive metadata defined by A2A-T.

# Prerequisites

- Python 3.12 or higher
- UV package manager
- LLM API Key

# Quick start

## Setup & Running

1. **Navigate to the samples directory**
   
   ```bash
   cd ran-energy-saving-simulated-oss-agent
   ```
2. **Configure environment variables**

Create a `.env` file based on `env.example` file and configure the following key settings:

- LLM and Observability Platform Integration Configuration

| Configuration Item      | Description                                                  |
| ----------------------- | ------------------------------------------------------------ |
| `ADK_MODEL_NAME`        | Model used by ADK for decision-making, intent understanding, and planning. |
| `ADK_MODEL_API_BASE`    | OpenAI-compatible model endpoint URL.                        |
| `ADK_MODEL_API_KEY`     | Model API key.                                               |
| `A2AT_LLM_MODEL`        | Model used by the SDK for structured calls (Task-T slot extraction and validation). |
| `A2AT_LLM_BASE_URL`     | Endpoint URL for SDK structured calls.                       |
| `A2AT_LLM_API_KEY`      | API key for SDK structured calls.                            |
| `LANGFUSE_PUBLIC_KEY`   | Langfuse project public key.                                 |
| `LANGFUSE_SECRET_KEY`   | Langfuse project secret key.                                 |
| `LANGFUSE_BASE_URL`     | Langfuse service URL.                                        |
| `A2AT_SAMPLE_CA_BUNDLE` | CA bundle covering OTel exports, the Langfuse SDK, and tester readbacks. |

- RAN Agent Integration Configuration

| Configuration Item               | Description                                     |
| -------------------------------- | ----------------------------------------------- |
| `A2AT_SAMPLE_WEBHOOK_HOST`       | Listening address for the callback receiver.    |
| `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` | Public callback URL reachable by the RAN Agent. |
| `A2AT_SAMPLE_EMS_A2A_BASE`       | RAN Agent A2A endpoint URL.                     |
| `A2AT_SAMPLE_EMS_TOKEN_URL`      | RAN Agent authentication token URL.             |
| `A2AT_SAMPLE_EMS_TOKEN_USER`     | RAN Agent northbound account username.          |
| `A2AT_SAMPLE_EMS_TOKEN_VALUE`    | RAN Agent northbound account password.          |

3. **Install the dependencies**

```bash
uv sync
```

4. **Run the agent**

```bash
uv run run_demo.py --ui-port 8080
```

## How to use

### Chat UI

1. **Open the Chat UI:** Open `http://127.0.0.1:8080`.
2. **Choose the protocol:** Select **A2A-T** or **A2A**.
3. **Enter the request:** Select a sample test case message, click **Edit request**, and edit the RAN energy-saving request.
4. **Send the request:** Execute the **Send to the Simulated OSS Agent** action.
5. **Confirm the message:** Confirm the message if a confirmation dialog is shown in the Chat UI.
6. **Wait for the response:** Wait for a response confirming that the task creation/modification completion notification was received.
7. **Cancel the task:** Execute the **Cancel Task** action so that subsequent energy-saving test cases can be run.
8. **View observability data:** Log in to the Observability Platform (such as LangSmith or Langfuse) to view the complete trace records and observability metrics for this interaction.

### Scripted Tester

1. **Open the Scripted Tester:** Open `http://127.0.0.1:8080/tester`
2. **Select test cases:** In the **Test cases** list, check the test cases you want to run.
3. **Choose the protocol:** In **Run configuration**, select the **Protocol** (you can select both **A2A-T** and **A2A** simultaneously).
4. **Start the run:** Execute the **Start run** action to run the test cases automatically.
5. **Wait for completion:** View the execution status of each test case in the **Results** list, or export the list for inspection. For task cancellation, the Scripted Tester automatically cancels the task upon receiving the intent understanding result, requiring no manual action.
6. **View observability data:** Log in to the Observability Platform (such as LangSmith or Langfuse) to view the complete trace records and observability metrics for this interaction.