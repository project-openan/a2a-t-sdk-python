# 1 a2a-t-sdk-python Developer Guide

| Category     | Description                                                              |
| -------- |-----------------------------------------------------------------|
| Target readers | Developers, integration and deployment engineers, and project O&M personnel who build multi-agent protocol interactions based on the A2A-T SDK |
| Purpose | This document describes the complete installation, parameter configuration, and minimal practices of the A2A-T SDK, helping you complete SDK integration, feature development, and rollout quickly and consistently. |
| Prerequisites | Familiar with the data model definitions and usage of the A2A multi-agent protocol, the AgentCard model definition and usage, and registry-center-related functions |

## 1.1 Feature Introduction

### 1.1.1 A2A-T Capabilities
A2A-T (Agent-to-Agent Telecom) is a multi-agent interconnection protocol for the telecom domain built on the A2A protocol, designed specifically for complex collaboration scenarios in the telecom domain.

Business scenarios in the telecom domain are complex and demanding, so the interconnection and collaboration of O&M agents require a dedicated protocol. Based on the A2A protocol, the A2A-T solution focuses on application extensions for enhanced capabilities such as information models, task negotiation, and collaboration security for telecom business flows.

a2a-t-sdk-python is a Python SDK for telecom agent collaboration scenarios. It is used to generate, validate, and negotiate task prompts in A2A-T interactions. The SDK is suitable for integration by client Agents, server Agents, and upper-layer orchestration systems.

Main capabilities include:

- **Client template message generation**: the client generates A2A-T-conformant protocol messages from natural-language or structured input.
- **Server template message validation**: the server validates whether the A2A-T protocol messages submitted by clients match the scenario, template, and slot constraints.
- **Negotiation content API**: supports `information`, `feasibility`, and `target` negotiation types plus `abort` termination messages, with template-driven negotiation message generation and validation; negotiation session state travels in the message metadata (`negotiationContext`) and the SDK itself is stateless.
- **Template resource management**: built-in scenario, slot, template, vocabulary, and system prompt resources, supporting both the `packaged` built-in source and the `local_file` local-file source.
- **LLM adaptation**: connects to external large language models through OpenAI-compatible call chains.
- **Structured, bilingual error model**: 42 fixed machine-readable error codes (with the parameters needed to render their messages) and bilingual message templates.
- **Observability**: automatically records traces, duration metrics, and structured logs of A2A interactions based on OpenTelemetry; one integration step on each of the client and the server, with no business code changes (see 1.7).

For the complete API list and usage, see [API_Reference.md](API_Reference.md).

### 1.1.2 Relationship Between the A2A-T SDK and the A2A SDK

The A2A-T protocol is an extension of the A2A protocol. The A2A-T SDK is provided for the extended protocol content, supporting rapid construction of agents for complex collaboration scenarios in the telecom domain.

The A2A-T SDK is independent of the A2A SDK. By integrating both the A2A-T SDK and the A2A SDK, you can build agents that support the A2A-T protocol, enabling deterministic, highly reliable, efficient, and secure collaboration among multiple agents in the telecom domain. The A2A SDK to pair with in the Python ecosystem is the official `a2a-sdk`.

```mermaid
flowchart LR
    subgraph Server["Server Agent"]
        B0["Server agent business code"]
        B1["A2A Server SDK<br><br>1. Receive requests<br>2. Task management and event queue management<br>..."]
        B2["A2A-T Server SDK<br><br>1. Template compliance validation and parameter extraction<br>2. Negotiation message validation<br>..."]
        B0 --receive response--- B1
        B0 --A2A-T message validation and parameter extraction--- B2
    end

    subgraph Client["Client Agent"]
        A0["Client agent business code"]
        A1["A2A-T Client SDK<br><br>1. Provide A2A-T prompt templates<br>2. Generate A2A-T protocol template messages<br>3. Negotiation message generation<br>..."]
        A2["A2A Client SDK<br><br>1. Provide the A2A standard data object model<br>2. Task management and event queue management<br>3. Send requests with multiple protocol support: JSON-RPC, HTTP/REST<br>..."]
        A0 --generate A2A-T protocol messages--- A1
        A0 --carry A2A extensions when sending requests--- A2
    end

    Client -- HTTPS A2A-T request--> Server
    Server -- HTTPS A2A-T response--> Client
```

### 1.1.3 Typical A2A-T SDK Interaction Scenarios

A typical multi-agent collaboration interaction involves at least three components: the client Agent, the server Agent, and the registry center;

the relationships among the components are shown below:

```mermaid
flowchart TD
    subgraph Client["Client Agent"]
        A1["A2A-T Client SDK<br><br>Prompt generation: generate_*_prompt_from_text / _from_data_with_schema"]
        A2["A2A Client SDK<br><br>Send requests over the HTTP/REST protocol"]
        A1 --> A2
    end

    subgraph Server["Server Agent"]
        B1["A2A-T Server SDK<br><br>Compliance validation and parameter extraction: validate_*_prompt_and_data_filling"]
        B2["A2A Server SDK<br><br>Receive requests"]
        B2 --> B1
    end

    Registry["Registry center (registry-center)"]

    A2 -- HTTPS --> B2
    Client -. Register / Discover .-> Registry
    Server -. Register / Discover .-> Registry
```

## 1.2 Constraints and Limitations

1. Python 3.12+ is required.
2. `pip install a2a-t-sdk` alone is enough for prompt generation/validation and does not install `a2a-sdk`. For full multi-agent protocol interaction, run `pip install "a2a-t-sdk[a2a]"`, which installs the official `a2a-sdk` (declared range `>=1.1.0,<2`, minimum 1.1.0) in the same command — no separate `pip install a2a-sdk` needed.
3. The SDK is stateless: negotiation session state travels with the A2A-T metadata (`negotiationContext`) of each message and is not stored inside the SDK. Read the context of an incoming message with `NegotiationContext.from_metadata(metadata)`: numbers inside `metadata` travel in a protobuf `Struct` and may arrive as integral floats such as `1.0`, which the reader accepts and returns as `int`, while it rejects fractional numbers, strings and booleans.
4. The legacy state-machine negotiation demo (`start_negotiation` / `receive_negotiation` / `continue_negotiation` and the `negotiation/{types,store,runtime,handling}` packages): the state-machine negotiation APIs were deprecated since v1.1.0, emitted a `DeprecationWarning` when called, and were removed in v1.2.0.
5. The A2A-T SDK does not provide an agent HTTP service framework, a registry-center client, or authentication and key management capabilities; these must be integrated by the business system.

## 1.3 Environment Preparation

### 1.3.1 Environment Requirements

| Item       | Requirement                                     |
| -------- | ---------------------------------------- |
| Python   | Python 3.12+                             |
| Dependency manager | `uv` recommended                            |
| LLM      | An accessible OpenAI-compatible service and API key required (not needed for offline tests and samples) |
| Operating system | Linux, Windows, and macOS are all suitable for development and integration |

### 1.3.2 Setting Up the Environment

The following uses a Windows 11 64-bit amd64 development environment as an example.

**Install Python 3.12**

1. Official download: https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe

2. Run `python-3.12.10-amd64.exe` as an administrator

3. **Make sure to check**: Add Python 3.12 to PATH

4. After installation, open a terminal and verify:

   ```shell
   python --version
   # Expected output: Python 3.12.10
   ```

**Install uv**

1. After installing Python, install uv with pip: run `python -m pip install uv` in a terminal

2. After installation, verify:

   ```shell
   uv --version
   # Expected output: uv 0.12.1 (329541a50 2026-07-31 x86_64-pc-windows-msvc)
   ```

3. Install the project dependencies and run the tests:

   ```shell
   cd {project path}/a2a-t-sdk-python
   uv sync --dev
   uv run pytest -q
   ```

## 1.4 Basic Development Sample

Purpose: help you get familiar with the SDK integration flow quickly and consistently through sample client and server code, accelerating feature development and rollout.

### 1.4.1 Sample API Description

This basic sample mainly uses the following two A2A-T SDK APIs. In actual development, select the appropriate APIs based on your business requirements:

**1. A2A-T Client SDK**

API definition and function description: generates a notification subscription prompt message from natural-language text with the specified Notification-T template (skipping scenario recognition). It runs one LLM slot-extraction step and then renders the template deterministically; the generation phase performs built-in slot schema validation.

```python
def generate_notification_prompt_from_text(self, text: str, template_uri: str | TemplateUri) -> MetadataContent
```

Sample call:

```python
from pathlib import Path

from a2a_t.client.a2at_client import A2ATClient

client = A2ATClient(env_path=Path("package_data/.env"))

metadata = client.generate_notification_prompt_from_text(
    "Generate an Incident event subscription task: the notification topic is Incident, "
    "the subscription levels are critical, medium, high, and low, and the notification "
    "data format is DataPart",
    "Notification-T/network-layer/subscribe-incident/v1",
)

print(metadata.prompt_text)              # the rendered prompt message
print(metadata.build_metadata_content()) # the A2A-T metadata map ready to send

"""Output of the generated notification subscription prompt message (metadata.prompt_text;
the actual text varies with the LLM slot-extraction result):
## Subscription Description
Based on the following <Notification Topic>, <Subscribe Condition>, <Notification Data Format>, and <Expected Output> information, complete the network-side intelligent fault Incident subscription and reporting task.

## Notification Topic
The name of this topic is "Incident"

## Subscribe Condition
The fault levels are "critical", "medium", "high", "low"

## Notification Data Format
Report Incident data via DataPart

## Expected Output
1. Subscription result, success or failure
2. Reason for subscription failure (optional)
"""
```

**2. A2A-T Server SDK**

API definition and function description: validates whether a Notification-T notification subscription prompt message matches the template and slot constraints, and extracts parameters (subscription topic, subscription condition, notification data format, etc.) per the caller's schema.

```python
def validate_notification_prompt_and_data_filling(
    self,
    prompt: str,
    schema: Mapping[str, object],
    template_uri: str | TemplateUri,
) -> FilledParamData
```

Sample call: validates the notification subscription message sent by the client and extracts the subscription parameters

```python
from pathlib import Path

from a2a_t.server.a2at_server import A2ATServer

server = A2ATServer(env_path=Path("package_data/.env"))

validation_schema = {
    "type": "object",
    "properties": {
        "topic": {
            "type": "string",
            "description": "Subscription topic (required). Name of the event topic to subscribe to.",
        },
        "subscriptionCondition": {
            "type": "string",
            "description": "Subscription condition (optional). Description of the condition to subscribe to.",
        },
        "notificationDataFormat": {
            "type": "string",
            "description": "Notification data format (required). Description of the notification data format to report.",
        },
    },
    "required": ["topic", "notificationDataFormat"],
}

# prompt_text is the notification subscription prompt message text generated by the client
filled = server.validate_notification_prompt_and_data_filling(
    metadata.prompt_text, validation_schema, "Notification-T/network-layer/subscribe-incident/v1"
)

print(filled.data)
# The subscription parameters extracted per the schema, for example
# {'topic': 'Incident', 'subscriptionCondition': '', 'notificationDataFormat': 'DataPart'}
```

The corresponding pure compliance API `check_task_prompt(processed_prompt_text=...)` returns a `PromptComplianceResult`; on rejection its `failure` carries `code` / `message` / `stage`. The two can be combined — run the compliance check first and the parameter filling after compliance passes.

### 1.4.2 Development Flow

- Client development flow

```mermaid
flowchart TD
        Step1["Step1 Install dependencies"] -->
        Step2["Step2 Configure the LLM"]
        
    Step2 -- optional for secondary development --> Step3
    
        Step3["Step3 Initialize the AgentCard"] -->
        Step4["Step4 AgentCard registration and discovery"]
        
    Step2 --> Step5
    
        Step5["Step5 Initialize the A2A-T client"] -->
        Step6["Step6 Generate the A2A-T template message"] -->
        Step7["Step7 Activate the A2A-T extension in the request header"] -->
        Step8["Step8 Send the request carrying the A2A-T extension"]
```

> Secondary development refers to already having developed agents based on A2A and integrated with a registry center

- Server development flow:

```mermaid
flowchart TD
        Step1["Step1 Install dependencies"] -->
        Step2["Step2 Configure the LLM"]
        
    Step2 -- optional for secondary development --> Step3
    
        Step3["Step3 Initialize the AgentCard"] -->
        Step4["Step4 AgentCard registration and discovery"]
        
    Step2 --> Step5
    
        Step5["Step5 Initialize the A2A-T server"] -->
        Step6["Step6 The server receives and validates the message"] -->
        Step7["Step7 Internal business logic processing on the server"] -->
        Step8["Step8 Fill the A2A response header and return the response"]
```

### 1.4.3 Client Sample Development Steps

#### Step1 Install Dependencies

```bash
# Install A2A-T SDK and the official A2A Python SDK in one command
pip install "a2a-t-sdk[a2a]"

# Optional: enable the observability dependencies as well
pip install "a2a-t-sdk[a2a,observability]"
```

> - For prompt-only usage, `pip install a2a-t-sdk` is sufficient and does not install `a2a-sdk`.
> - If `a2a-t-sdk` is already installed, rerunning `pip install "a2a-t-sdk[a2a]"` just adds `a2a-sdk` without reinstalling or upgrading A2A-T itself.
> - The extra also works in project files: write `a2a-t-sdk[a2a]` in `requirements.txt`, or `"a2a-t-sdk[a2a]"` in your own `pyproject.toml` `dependencies`, then run `pip install -r requirements.txt` or `uv sync` once. `a2a-sdk` is only pulled in when `[a2a]` is present.
> - With uv the equivalent command is `uv add "a2a-t-sdk[a2a]"`.
>
> Sending A2A requests, receiving responses, and assembling server routes use the official `a2a-sdk` (its transport layer depends on `httpx`); the registry center is outside the scope of the official SDK, so this guide interacts with it directly over `httpx` — business systems may replace it with any HTTP client such as `requests`. Starting an HTTP service on the server also requires `uvicorn`:
>
> ```bash
> pip install uvicorn
> ```

#### Step2 Configure the LLM

The SDK supports both `.env` files and OS environment variables. For file-based configuration, copy the repository root `env.example` to `package_data/.env` (the SDK's default read location) and configure the following. The default path is resolved from the SDK source tree, not from the working directory, so it only applies to a source checkout: an installed package (`pip install a2a-t-sdk`) does not ship `package_data/.env`. With an installed package, pass your file through `env_path` or set environment variables instead.

```properties
A2AT_LANGUAGE=en-US
A2AT_PROMPT_SOURCE_TYPE=packaged
A2AT_INPUT_TEXT_MAX_CHARS=16384
A2AT_LLM_PROVIDER=openai
A2AT_LLM_MODEL=deepseek-chat
A2AT_LLM_API_KEY={your_llm_api_key}
A2AT_LLM_BASE_URL=https://api.deepseek.com
A2AT_LLM_MAX_ATTEMPTS=3
```

You can also omit `.env` entirely and set the same names as environment variables, for example on Linux:

```bash
export A2AT_LLM_PROVIDER=openai
export A2AT_LLM_MODEL=deepseek-chat
export A2AT_LLM_BASE_URL=https://api.deepseek.com
export A2AT_LLM_API_KEY='your-api-key'
```

Then construct `A2ATClient()` or `A2ATServer()` directly without `env_path`; the default `package_data/.env` file is not required.

Configuration rules:

1. Precedence is **keys defined in `.env` > same-named OS environment variables > SDK defaults**.
2. `A2AT_LLM_PROVIDER`, `A2AT_LLM_MODEL`, and `A2AT_LLM_API_KEY` are required and must not be empty. Other settings keep their existing defaults unless configured.
3. A file entry such as `KEY=` is an explicit empty value and does not fall back to the environment. To read a value from the environment, remove the key from the file or use interpolation, for example `A2AT_LLM_API_KEY=${LLM_API_KEY}`.
4. An explicitly supplied `env_path` must exist, while a missing default file is allowed. Configuration is read when the Client/Server is constructed; after changing environment variables at runtime, reconstruct the instance for the changes to take effect.

> `A2AT_LLM_API_KEY` is the key used to **call the external LLM**; keep it safe
>
> The SDK connects to external LLMs through OpenAI-compatible APIs; `A2AT_LLM_PROVIDER` currently supports only `openai`. When connecting to DeepSeek and other OpenAI-compatible services, use `A2AT_LLM_BASE_URL` for the service endpoint and `A2AT_LLM_MODEL` for the model name.
>
> Since 1.1.0 the default of `A2AT_PROMPT_SOURCE_TYPE` is `packaged` (it was `local_file` before 1.1.0); see 1.5 for the semantics of the resource sources and the migration path.

**Cloud Run file-less deployment example**

Inject ordinary settings as environment variables and expose the API key from Secret Manager as an environment variable with the same name:

```bash
gcloud run deploy SERVICE \
  --image=IMAGE_URL \
  --update-env-vars=A2AT_LLM_PROVIDER=openai,A2AT_LLM_MODEL=deepseek-chat,A2AT_LLM_BASE_URL=https://api.deepseek.com \
  --update-secrets=A2AT_LLM_API_KEY=LLM_API_KEY_SECRET:1
```

The application still constructs `A2ATClient()` or `A2ATServer()` directly. The runtime service account needs the `Secret Manager Secret Accessor` role; pin the secret version and deploy a new revision after rotation. The SDK only reads the process environment injected by Cloud Run and requires no Google Cloud-specific dependency. Do not put a `.env` containing secrets in the image or log merged configuration or the complete environment. If a `.env` is still mounted, its same-named keys take precedence.

#### Step3 Initialize the AgentCard

Sample client AgentCard definition reference:

> The supported A2A-T templates can be declared in `extensions`

```json
{
  "agentCards": [
    {
      "name": "Transmission workbench agent",
      "description": "Transmission network O&M management agent, providing O&M capabilities such as circuit recovery verification, base station outage root cause analysis, and network element hidden danger inspection",
      "supportedInterfaces": [
        {
          "url": "http://10.xx.xx.xx:26335/a2a/v1",
          "protocolBinding": "HTTP+JSON",
          "protocolVersion": "1.0"
        }
      ],
      "provider": {
        "organization": "ZzNode"
      },
      "version": "1.0.0",
      "capabilities": {
        "streaming": true,
        "pushNotifications": false,
        "extensions": [
          {
            "uri": "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Task-T/v1",
            "description": "Extension of structured prompt Task-T requests."
          },
          {
            "uri": "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1",
            "description": "Extension of structured prompt Notification-T requests."
          }
        ],
        "extendedAgentCard": false
      },
      "securitySchemes": {
        "bearerAuth": {
          "httpAuthSecurityScheme": {
            "description": "After querying an accessSession through the login interface with a username and password, use that accessSession for bearer authentication.",
            "scheme": "Bearer"
          }
        }
      },
      "defaultInputModes": [
        "application/json",
        "text/plain"
      ],
      "defaultOutputModes": [
        "application/json",
        "text/plain"
      ],
      "skills": [
        {
          "id": "ne-hidden-danger",
          "name": "Network element hidden danger inspection agent",
          "description": "Network element hidden danger inspection skill. Based on the input network element name, inspect whether the network element still has new hidden dangers.",
          "tags": [
            "Network element inspection",
            "Hidden danger inspection",
            "NE-inspection"
          ],
          "examples": [
            "Check whether network element QZHA-HAZBYSDGG-HRHH still produces new hidden dangers"
          ],
          "inputModes": [
            "application/json",
            "text/plain"
          ],
          "outputModes": [
            "application/json",
            "text/plain"
          ]
        }
      ]
    }
  ]
}
```

AgentCards in the registry center are stored as JSON. When constructing the official A2A client or assembling the server routes, convert them to the official SDK's `a2a.types.AgentCard` object:

```python
from a2a.types import AgentCard
from google.protobuf.json_format import ParseDict

agent_card = ParseDict(agent_card_dict, AgentCard())
```

#### Step4 AgentCard Registration and Discovery

- **AgentCard registration**: publish the client AgentCard to the registry center; the registry center address and URI depend on the actual deployment

```python
import httpx

AGENT_CARD = {...}  # the AgentCard JSON defined in Step3

def register_agent_card(registry_url: str, agent_card: dict) -> None:
    resp = httpx.post(
        registry_url,
        json=agent_card,
        timeout=10,
    )
    resp.raise_for_status()
```

- **AgentCard discovery**: query the registry center for the AgentCard of the target agent by name or skill, and get its `url` and supported skills

```python
import httpx

def discover_agent(discover_url: str, task: str) -> dict:
    resp = httpx.post(
        discover_url,
        params={"task": task},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["agentCards"][0]
```

The discovery result is the JSON structure returned by the registry center. Because the official `ClientFactory` takes an `a2a.types.AgentCard` object, convert it to the official AgentCard model (see the `ParseDict` usage in Step3).

#### Step5 Initialize the A2A-T Client

```python
from pathlib import Path
from a2a_t.client.a2at_client import A2ATClient

client = A2ATClient(env_path=Path("package_data/.env"))
```

Both `A2ATClient` and `A2ATServer` accept `env_path`. The example above uses an explicit file; for environment-only configuration, use `A2ATClient()` instead. When `env_path` is omitted, the SDK attempts to read the default `package_data/.env`, which may be absent, and merges it with same-named OS environment variables using the precedence described in Step2. An explicitly supplied missing path still raises an error. Configuration is read at construction; later runtime changes do not update an existing instance.

#### Step6 Generate the A2A-T Template Message

The client generates a Notification-T subscription message (processed_prompt) with the A2A-T Client SDK API `generate_notification_prompt_from_text`, then sends it to the target agent as part of the A2A message metadata:

```python
from pathlib import Path
from a2a_t.client.a2at_client import A2ATClient
from a2a_t.core.standard_templates import SUBSCRIBE_INCIDENT_URI

client = A2ATClient(env_path=Path("package_data/.env"))

# Generate the A2A-T notification subscription prompt message
# (a PromptGenerationError carrying code and message is raised on generation failure)
metadata = client.generate_notification_prompt_from_text(
    "Generate an Incident event subscription task: the notification topic is Incident, "
    "the subscription levels are critical, medium, high, and low, and the notification "
    "data format is DataPart",
    SUBSCRIBE_INCIDENT_URI,
)

processed_prompt = metadata.prompt_text
extension_uri = metadata.extension_uri          # A2A-T extension URI, used in message metadata and headers
```

#### Step7 Activate the A2A-T Extension in the Request Header

The A2A protocol carries the protocol version and extension declarations in HTTP headers. The following headers are required:

| Header           | Direction   | Required            | Value                                              |
| ---------------- | ------ | --------------- | ------------------------------------------------- |
| `A2A-Version`    | request header | Yes              | Protocol version, e.g. `1.0` (the client must carry it with every request)    |
| `A2A-Extensions` | request header | Required when A2A-T is used | Comma-separated list of extension URIs declaring the extensions used in this request |

Client request header example: with the official A2A Client, request headers are passed through `ClientCallContext.service_parameters` (the key-value pairs are sent as HTTP headers with the request); protocol headers such as `A2A-Version` are carried automatically by the official client:

```python
from a2a.client.client import ClientCallContext

NOTIFICATION_PROMPT_EXT = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"

ACCESS_TOKEN = "{your_access_token}"

context = ClientCallContext(
    service_parameters={
        "A2A-Extensions": NOTIFICATION_PROMPT_EXT,
        "Authorization": f"Bearer {ACCESS_TOKEN}",
    },
)
```

#### Step8 Send the Request Carrying the A2A-T Extension

Create the A2A client with the official `ClientFactory`, build the request with `SendMessageRequest` (the processed prompt goes into `message.metadata` keyed by the extension URI), and declare the extension request header through `ClientCallContext`:

```python
import uuid

from a2a.client.client import ClientCallContext, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.types import AgentCard, Role, SendMessageRequest
from a2a.utils.constants import TransportProtocol

from pathlib import Path
from a2a_t.client.a2at_client import A2ATClient
from google.protobuf.json_format import ParseDict

NOTIFICATION_PROMPT_EXT = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"

ACCESS_TOKEN = "{your_access_token}"

# 1) Generate the A2A-T prompt (see Step6)
client = A2ATClient(env_path=Path("package_data/.env"))
metadata = client.generate_notification_prompt_from_text(
    "Generate an Incident event subscription task: the notification topic is Incident, "
    "the subscription levels are critical, medium, high, and low, and the notification "
    "data format is DataPart",
    "Notification-T/network-layer/subscribe-incident/v1",
)

# 2) Construct the official A2A client (the AgentCard comes from the registry center, see Step4)
agent_card = ParseDict(agent_card_dict, AgentCard())
a2a_client = ClientFactory(
    ClientConfig(
        supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
        use_client_preference=True,
    )
).create(agent_card)

# 3) Build the request (the headers declare the extension, the message body carries the A2A-T metadata)
request = SendMessageRequest()
request.message.message_id = str(uuid.uuid4())
request.message.role = Role.ROLE_USER
request.message.parts.add().text = "Create an intelligent fault incident reporting task"
for key, value in metadata.build_metadata_content().items():
    request.message.metadata[key] = str(value)

# 4) Declare the A2A-T extension request header through ClientCallContext (see Step7)
context = ClientCallContext(
    service_parameters={
        "A2A-Extensions": NOTIFICATION_PROMPT_EXT,
        "Authorization": f"Bearer {ACCESS_TOKEN}",
    },
)

# 5) Send the request and consume the response stream (StreamResponse: status_update / artifact_update / message)
async for stream_response in a2a_client.send_message(request, context=context):
    if stream_response.HasField("status_update"):
        print("status:", stream_response.status_update.status.state)
    elif stream_response.HasField("artifact_update"):
        print("artifact:", stream_response.artifact_update.artifact.name)
    elif stream_response.HasField("message"):
        print("message:", stream_response.message.parts[0].text)

await a2a_client.close()
```

#### Complete Client Sample Code

```python
import asyncio
import uuid
from pathlib import Path

import httpx
from a2a.client.client import ClientCallContext, ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.types import AgentCard, Role, SendMessageRequest
from a2a.utils.constants import TransportProtocol
from a2a_t.client.a2at_client import A2ATClient
from google.protobuf.json_format import ParseDict

NOTIFICATION_PROMPT_EXT = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"

ACCESS_TOKEN = "{your_access_token}"

AGENT_CARD = {...}  # the AgentCard JSON defined in Step3

def register_agent_card(registry_url: str, agent_card: dict) -> None:
    resp = httpx.post(
        registry_url,
        json=agent_card,
        timeout=10,
    )
    resp.raise_for_status()

def discover_agent(discover_url: str, task: str) -> dict:
    resp = httpx.post(
        discover_url,
        params={"task": task},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["agentCards"][0]

async def main() -> None:
    # 1) Register the client AgentCard and discover the server AgentCard
    #    (the registry center is a business-system-side component)
    register_agent_card("{ip:port}/rest/v1/registry-center/agent-cards", AGENT_CARD)
    agent_card_dict = discover_agent("{ip:port}/rest/v1/registry-center/agent-cards/semantic-query", task="fault subscription needed")

    # 2) Generate the A2A-T prompt with the SDK capabilities
    client = A2ATClient(env_path=Path("package_data/.env"))
    metadata = client.generate_notification_prompt_from_text(
        "Generate an Incident event subscription task: the notification topic is Incident, "
        "the subscription levels are critical, medium, high, and low, and the notification "
        "data format is DataPart",
        "Notification-T/network-layer/subscribe-incident/v1",
    )

    # 3) Construct the official A2A client
    agent_card = ParseDict(agent_card_dict, AgentCard())
    a2a_client = ClientFactory(
        ClientConfig(
            supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
            use_client_preference=True,
        )
    ).create(agent_card)

    # 4) Build the request (the headers declare the extension, the message body carries the A2A-T metadata)
    request = SendMessageRequest()
    request.message.message_id = str(uuid.uuid4())
    request.message.role = Role.ROLE_USER
    request.message.parts.add().text = "Create an intelligent fault incident reporting task"
    for key, value in metadata.build_metadata_content().items():
        request.message.metadata[key] = str(value)

    context = ClientCallContext(
        service_parameters={
            "A2A-Extensions": NOTIFICATION_PROMPT_EXT,
            "Authorization": f"Bearer {ACCESS_TOKEN}",
        },
    )

    # 5) Send the request and consume the response stream
    async for stream_response in a2a_client.send_message(request, context=context):
        if stream_response.HasField("status_update"):
            print("status:", stream_response.status_update.status.state)
        elif stream_response.HasField("artifact_update"):
            print("artifact:", stream_response.artifact_update.artifact.name)
        elif stream_response.HasField("message"):
            print("message:", stream_response.message.parts[0].text)

    await a2a_client.close()

asyncio.run(main())
```

### 1.4.4 Server Sample Development Steps

#### Step1-Step5 Preliminary Steps

The steps of installing dependencies, configuring the LLM, initializing the AgentCard, and AgentCard registration and discovery all follow the [client implementation](#143-client-sample-development-steps); the differences are:

- Initialize the A2A-T server

```python
from pathlib import Path
from a2a_t.server.a2at_server import A2ATServer

server = A2ATServer(env_path=Path("package_data/.env"))
```

- Initialize the AgentCard; sample server AgentCard definition reference:

```json
{
  "agentCards": [
    {
      "name": "RAN Domain Agent",
      "description": "RAN Domain Agent",
      "provider": {
        "organization": "Huawei",
        "url": "https://www.huawei.com"
      },
      "version": "1.0.0",
      "capabilities": {
        "streaming": true,
        "pushNotifications": false,
        "extendedAgentCard": false,
        "extensions": [
          {
            "description": "Extension of structured prompt TASK-T requests.",
            "required": false,
            "uri": "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Task-T/v1"
          },
          {
            "description": "Extension of structured prompt Notification-T requests.",
            "required": false,
            "uri": "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"
          }
        ]
      },
      "defaultInputModes": [
        "application/json",
        "text/plain"
      ],
      "defaultOutputModes": [
        "application/json",
        "text/plain"
      ],
      "skills": [
        {
          "id": "ran-incident-subscription",
          "name": "Incident reporting",
          "description": "Supports Incident reporting, providing fault intelligent identification and diagnosis capabilities",
          "tags": [
            "Incident reporting"
          ],
          "examples": [
            "## Subscription Description\nBased on the following <Notification Topic>, <Subscribe Condition>, <Notification Data Format>, and <Expected Output> information, complete the network-side intelligent fault Incident subscription and reporting task.\n## Notification Topic\nThe name of this topic is \"Incident\"\n## Subscribe Condition\nThe fault level is \"high\"\n## Notification Data Format\nReport Incident data via DataPart\n## Expected Output\n1. Subscription result, success or failure\n2. Reason for subscription failure (optional)"
          ],
          "inputModes": [
            "application/json",
            "text/plain"
          ],
          "outputModes": [
            "application/json",
            "text/plain"
          ]
        }
      ],
      "securitySchemes": {
        "bearerAuth": {
          "httpAuthSecurityScheme": {
            "scheme": "Bearer",
            "description": "After querying an accessSession through the login interface with a username and password, use that accessSession for bearer authentication."
          }
        }
      },
      "securityRequirements": [],
      "supportedInterfaces": [
        {
          "protocolBinding": "JSONRPC",
          "url": "https://10.xx.xx.xx:27417/a2a/v1",
          "tenant": "",
          "protocolVersion": "1.0"
        },
        {
          "protocolBinding": "HTTP+JSON",
          "url": "https://10.xx.xx.xx:27417/a2a/json",
          "tenant": "",
          "protocolVersion": "1.0"
        }
      ]
    }
  ]
}
```

#### Step6-Step7 The Server Receives and Validates the Message

The official A2A Server calls back the business logic through an `AgentExecutor`. In the `execute` callback: first check the extension request headers declared by the client in the `RequestContext`, then take the processed task prompt from `message.metadata` (keyed by the extension URI), hand it to `A2ATServer.check_task_prompt` for the compliance check and to `validate_notification_prompt_and_data_filling` for parameter extraction, and finally push task statuses to the `EventQueue` based on the validation result:

```python
import uuid

from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.types import Artifact, Message, Role, Task, TaskState, TaskStatus, TaskStatusUpdateEvent
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Value

from pathlib import Path
from a2a_t.core.errors.exceptions import ContentValidationError
from a2a_t.server.a2at_server import A2ATServer

NOTIFICATION_PROMPT_EXT = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"
NOTIFICATION_TEMPLATE_URI = "Notification-T/network-layer/subscribe-incident/v1"

PARAM_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "description": "Subscription topic (required)"},
        "notificationDataFormat": {"type": "string", "description": "Notification data format (required)"},
    },
    "required": ["topic", "notificationDataFormat"],
}

class NotificationAgentExecutor(AgentExecutor):
    """Server-side executor handling Notification-T extension requests"""

    def __init__(self, prompt_server: A2ATServer) -> None:
        self._prompt_server = prompt_server

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or ""
        context_id = context.context_id or ""

        # 1) Validate the A2A-T extension declared by the client (the A2A-Extensions request header)
        if NOTIFICATION_PROMPT_EXT not in context.requested_extensions:
            raise ValueError("missing Notification-T extension")

        # 2) Extract the processed task prompt from message.metadata
        if context.message is None or context.message.metadata is None:
            raise ValueError("missing A2A-T task prompt")
        processed_prompt = str(MessageToDict(context.message.metadata).get(NOTIFICATION_PROMPT_EXT, ""))

        # 3) Push the SUBMITTED status
        task = Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(
                state=TaskState.TASK_STATE_SUBMITTED,
                message=self._build_message(task_id, context_id, "subscription accepted"),
            ),
        )
        context.current_task = Task()
        context.current_task.CopyFrom(task)
        await event_queue.enqueue_event(task)

        # 4) Run the completeness check with the A2A-T SDK (compliance check, reporting the result through the return value)
        check_result = self._prompt_server.check_task_prompt(processed_prompt_text=processed_prompt)
        if not check_result.success:
            # Validation failed: push REJECTED (the failure carries code, message, and stage)
            await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_REJECTED, f"prompt validation failed: {check_result.failure}")
            return

        # 5) Validation passed: extract the subscription parameters (raises on failure)
        try:
            filled = self._prompt_server.validate_notification_prompt_and_data_filling(
                processed_prompt, PARAM_SCHEMA, NOTIFICATION_TEMPLATE_URI
            )
        except ContentValidationError as exc:
            await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_REJECTED, f"parameter extraction failed: {exc.code_str}")
            return

        # 6) Run the business and push the artifact, then COMPLETED
        await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_WORKING, "incident reporting in progress")

        artifact = Artifact(artifact_id=str(uuid.uuid4()), name="faultManagement.Incident")
        artifact.parts.add(data=ParseDict(execute_business(filled.data), Value()))
        await event_queue.enqueue_event(
            TaskArtifactUpdateEvent(task_id=task_id, context_id=context_id, artifact=artifact, last_chunk=True)
        )

        await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_COMPLETED, "task completed")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return None

    @staticmethod
    def _build_message(task_id: str, context_id: str, text: str) -> Message:
        message = Message(task_id=task_id, context_id=context_id, role=Role.ROLE_AGENT)
        message.parts.add(text=text)
        return message

    async def _emit_status(
        self,
        event_queue: EventQueue,
        task_id: str,
        context_id: str,
        state: TaskState,
        text: str,
    ) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task_id,
                context_id=context_id,
                status=TaskStatus(state=state, message=self._build_message(task_id, context_id, text)),
            )
        )
```

#### Step8 Fill the A2A Response Header and Return the Response

| Header           | Direction   | Required            | Value                                      |
| ---------------- | ------ | --------------- | ----------------------------------------- |
| `A2A-Extensions` | response header | Required when A2A-T is used | Comma-separated list of extension URIs the server actually participated with |

When the server is hosted by the REST routes of the official A2A Server (`create_rest_routes`), the protocol layer (validation of the request protocol version and extension declarations, task and event management, SSE streaming responses) is handled by the official SDK, and the business side only pushes task status and result events through the `EventQueue`; if the business system implements the HTTP hosting itself, it must fill the `A2A-Extensions` header into the response per the table above.

#### Complete Server Sample Code

The complete server code is the assembly of the parts above: the `AGENT_CARD` JSON of the preliminary steps, the `NotificationAgentExecutor` of Step6-Step7, and the server application assembly — assemble the request handler with the official SDK's `DefaultRequestHandler` and generate the protocol routes (AgentCard queries, task/message send and receive, SSE streaming push, etc.) with `create_agent_card_routes` and `create_rest_routes`; the protocol header parsing and responses are handled by the official SDK, so the business side does not need to process HTTP messages manually:

```python
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import AgentCard
from google.protobuf.json_format import ParseDict
from starlette.applications import Starlette

agent_card = ParseDict(AGENT_CARD["agentCards"][0], AgentCard())

request_handler = DefaultRequestHandler(
    agent_executor=executor,       # the NotificationAgentExecutor defined in Step6-Step7
    task_store=InMemoryTaskStore(),
    agent_card=agent_card,
)

app = Starlette(routes=[
    *create_agent_card_routes(agent_card),
    *create_rest_routes(request_handler),
])
```

The complete runnable code (the assembly above plus startup) is as follows:

```python
import uuid
from pathlib import Path

import httpx
import uvicorn
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import AgentCard, Artifact, Message, Role, Task, TaskState, TaskStatus, TaskStatusUpdateEvent
from a2a_t.core.errors.exceptions import ContentValidationError
from a2a_t.server.a2at_server import A2ATServer
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.struct_pb2 import Value
from starlette.applications import Starlette

NOTIFICATION_PROMPT_EXT = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Notification-T/v1"
NOTIFICATION_TEMPLATE_URI = "Notification-T/network-layer/subscribe-incident/v1"

AGENT_CARD = {...}  # the AgentCard JSON defined in the preliminary steps

PARAM_SCHEMA = {
    "type": "object",
    "properties": {
        "topic": {"type": "string", "description": "Subscription topic (required)"},
        "notificationDataFormat": {"type": "string", "description": "Notification data format (required)"},
    },
    "required": ["topic", "notificationDataFormat"],
}

def register_agent_card(registry_url: str, agent_card: dict) -> None:
    resp = httpx.post(registry_url, json=agent_card, timeout=10)
    resp.raise_for_status()

class NotificationAgentExecutor(AgentExecutor):
    """Server-side executor handling Notification-T extension requests"""

    def __init__(self, prompt_server: A2ATServer) -> None:
        self._prompt_server = prompt_server

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task_id = context.task_id or ""
        context_id = context.context_id or ""

        if NOTIFICATION_PROMPT_EXT not in context.requested_extensions:
            raise ValueError("missing Notification-T extension")
        if context.message is None or context.message.metadata is None:
            raise ValueError("missing A2A-T task prompt")
        processed_prompt = str(MessageToDict(context.message.metadata).get(NOTIFICATION_PROMPT_EXT, ""))

        task = Task(
            id=task_id,
            context_id=context_id,
            status=TaskStatus(
                state=TaskState.TASK_STATE_SUBMITTED,
                message=self._build_message(task_id, context_id, "subscription accepted"),
            ),
        )
        context.current_task = Task()
        context.current_task.CopyFrom(task)
        await event_queue.enqueue_event(task)

        check_result = self._prompt_server.check_task_prompt(processed_prompt_text=processed_prompt)
        if not check_result.success:
            await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_REJECTED, f"prompt validation failed: {check_result.failure}")
            return

        try:
            filled = self._prompt_server.validate_notification_prompt_and_data_filling(
                processed_prompt, PARAM_SCHEMA, NOTIFICATION_TEMPLATE_URI
            )
        except ContentValidationError as exc:
            await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_REJECTED, f"parameter extraction failed: {exc.code_str}")
            return

        await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_WORKING, "incident reporting in progress")
        artifact = Artifact(artifact_id=str(uuid.uuid4()), name="faultManagement.Incident")
        artifact.parts.add(data=ParseDict(execute_business(filled.data), Value()))
        await event_queue.enqueue_event(
            TaskArtifactUpdateEvent(task_id=task_id, context_id=context_id, artifact=artifact, last_chunk=True)
        )
        await self._emit_status(event_queue, task_id, context_id, TaskState.TASK_STATE_COMPLETED, "task completed")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return None

    @staticmethod
    def _build_message(task_id: str, context_id: str, text: str) -> Message:
        message = Message(task_id=task_id, context_id=context_id, role=Role.ROLE_AGENT)
        message.parts.add(text=text)
        return message

    async def _emit_status(
        self,
        event_queue: EventQueue,
        task_id: str,
        context_id: str,
        state: TaskState,
        text: str,
    ) -> None:
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task_id,
                context_id=context_id,
                status=TaskStatus(state=state, message=self._build_message(task_id, context_id, text)),
            )
        )

# 1) Register the server AgentCard (the registry center is a business-system-side component)
register_agent_card("{ip:port}/rest/v1/registry-center/agent-cards", AGENT_CARD)

# 2) Initialize the A2A-T server and the executor
server = A2ATServer(env_path=Path("package_data/.env"))
executor = NotificationAgentExecutor(prompt_server=server)

# 3) Assemble the official A2A server application
agent_card = ParseDict(AGENT_CARD["agentCards"][0], AgentCard())
request_handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=InMemoryTaskStore(),
    agent_card=agent_card,
)
app = Starlette(routes=[
    *create_agent_card_routes(agent_card),
    *create_rest_routes(request_handler),
])

# 4) Start the service
uvicorn.run(app, host="0.0.0.0", port=8000)
```

### 1.4.5 Dependency Versions and Conflict Troubleshooting

1. Check installed versions with `python -m pip show a2a-t-sdk a2a-sdk` and environment consistency with `python -m pip check` (`uv pip check` for uv).
2. An already-installed `a2a-sdk` satisfying `>=1.1.0,<2` is normally reused; flags such as `--upgrade` may still upgrade it — trust the install log and lockfile.
3. An out-of-range version (e.g. 1.0.x) will be upgraded by the installer; if your project also pins an incompatible version (e.g. `a2a-sdk==1.0.0`), the resolver reports a conflict instead of overriding your pin — remove or relax the pin.
4. Pin resolution results with a lockfile or constraints in production; private PyPI mirrors must host `a2a-t-sdk`, `a2a-sdk` and their transitive dependencies.

## 1.5 Loading Custom Templates

### 1.5.1 Background

The SDK depends on the following resources when generating and validating A2A-T prompts: scenario catalogs (scenarios), slot definitions (slots), template bodies (templates), and the negotiation vocabulary (negotiation-vocabulary). These resources ship with the SDK as built-in resources and are read from them by default. When the business side needs its own business scenario templates (for example adding a business scenario, adjusting template wording, or changing slot constraints), it can switch the resource source to `local_file` and load custom templates from a local directory without repackaging the SDK.

**Customizable scope**:

| Resource | `local_file` mode | `packaged` mode |
| --- | --- | --- |
| Business templates/slots/scenarios (Task-T, Notification-T, Authorization-T) and negotiation resources (Negotiation-T templates and negotiation-vocabulary) | Read from the local root directory | Read from the built-in resources |
| LLM instruction prompts (the prompts directory) and error messages (errors) | Local copies are ignored with a warning; still read from the built-in resources | Read from the built-in resources |

**Local-first, built-in fallback**: in `local_file` mode, when the local root directory is missing a resource, the SDK automatically uses the built-in resource instead, so the local root only needs to carry the files to override or add. Specific rules:

1. **Fallback warning**: each path that switches to a built-in resource warns once (`prompt_resource_builtin_fallback ... source=packaged`); when a resource is missing both locally and in the built-in resources, it fails as a missing template (`template.not_found`).
2. **Template enumeration**: when listing available templates, the built-in templates and the local templates are merged, with the local copy winning on the same path.

**Key constraints**:

1. **Construction-time validation**: in `local_file` mode, the path pointed to by `A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR` must exist and be a directory, otherwise construction fails; when this setting is empty, the built-in resource directory is used by default.
2. **One-time loading**: the local root directory is read into memory once when `A2ATClient` / `A2ATServer` is constructed, and the filesystem is not accessed again afterwards; after modifying local files, the process must be restarted for the changes to take effect.

### 1.5.2 Implementation Steps

#### Step1 Prepare the Local Resource Root Directory

Following the directory structure of `src/a2a_t/prompt_resources`, place the resource files under a local root directory as needed:

```text
<local resource root directory>/
├── templates/
│   └── <Extension-T>/<scenario path>/v1/<language>/template.md
│       for example templates/Task-T/network-layer/ran-energy-saving/v1/en-US/template.md
├── slots/
│   └── <Extension-T>/<scenario path>/v1/<language>/slot.json
├── scenarios/
│   └── <language>/scenarios.json
└── negotiation-vocabulary/           # optional; only needed when overriding the vocabulary
    └── <language>/vocabulary.json
```

Notes:

1. `<Extension-T>` supports `Task-T`, `Notification-T`, `Authorization-T`, and `Negotiation-T`; the template version segment is fixed at `v1`; the built-in languages are `zh-CN` and `en-US`.
2. The `<scenario path>` of Task-T / Notification-T is `network-layer/<scenario code>` (for example `network-layer/ran-energy-saving`); for Negotiation-T it is `<negotiation type segment>/<negotiation phase segment>` (for example `information-negotiation/propose`); Authorization-T carries no domain segment.
3. If the local root directory contains `prompts/` or `errors/` directories, they are ignored at construction with a warning log (these two kinds of resources are read only from the built-in resources).

#### Step2 Author the Resource Files

**Template body template.md**: a Markdown file referencing slots with `{{slot name}}` placeholders, for example:

```markdown
## Operation Type

{{operation_type}} (required)
```

**Slot definition slot.json**: in JSON Schema (draft 2020-12) format; declare each slot's type, `description`, and `examples` under `properties`, and optionally use the extension field `x-a2at-value-constraint` for additional value constraints (used by LLM extraction and semantic validation), for example:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "additionalProperties": false,
  "properties": {
    "operationType": {
      "type": "string",
      "description": "Please provide the operation type. Allowed values: create, modify",
      "examples": ["create"],
      "x-a2at-value-constraint": "Allowed values: create, modify"
    }
  }
}
```

**Scenario catalog scenarios.json**: top-level `scenarios` array; each entry contains `scenario_code`, `scenario_name`, `description`, and `example` fields, for example:

```json
{
  "scenarios": [
    {
      "scenario_code": "ran-energy-saving",
      "scenario_name": "Energy efficiency optimization task dispatch",
      "description": "Used to generate A2A-T task requests for energy efficiency optimization tasks in the telecom network management system.",
      "example": "Reduce the energy consumption of the Songshan Lake campus by 30% while keeping the guaranteed rate no lower than 10 Mbps."
    }
  ]
}
```

#### Step3 Configure the Resource Source

Set the following in `package_data/.env` (or the file pointed to by `env_path`), or use same-named OS environment variables, to switch the resource source to local files and specify the root directory:

```properties
A2AT_LANGUAGE=en-US
A2AT_PROMPT_SOURCE_TYPE=local_file
A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR=/opt/a2at/prompt_resources
```

Notes:

1. `A2AT_PROMPT_SOURCE_TYPE` takes `packaged` (default since 1.1.0) or `local_file`; any other value fails at construction with `Unsupported prompt source type`.
2. In `local_file` mode, the path pointed to by `A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR` must exist and be a directory, otherwise assembly fails; when this setting is empty, the built-in resource directory is used by default.
3. When a `.env` is loaded, a relative local root directory is resolved against the directory containing that file; when no `.env` is loaded, it is resolved against the process working directory. Absolute paths are recommended.
4. In `packaged` mode, a configured local root directory is ignored: the configuration parsing logs a warning.

**templateUri mapping**

The `generate_*_prompt_from_text` APIs skip scenario recognition; the template is specified explicitly by the caller through `template_uri`. `template_uri` and local directories correspond one to one; the mapping rule is:

```text
Local file: <local resource root directory>/templates/<extensionName>/<pathSegments>/<templateVersion>/<language>/template.md
templateUri: <extensionName>/<pathSegments>/<templateVersion>
```

For example, when the local file is `<local resource root directory>/templates/Task-T/network-layer/site-inspection/v1/en-US/template.md`, the corresponding `template_uri` is `Task-T/network-layer/site-inspection/v1`:

```python
from a2a_t.client.a2at_client import A2ATClient

client = A2ATClient(env_path=...)

# Raw URI strings are accepted directly
metadata = client.generate_task_prompt_from_text(
    "Please run an on-site inspection of base station xx, focusing on alarm and performance indicators",
    "Task-T/network-layer/site-inspection/v1",
)
```

The failure policy for `template_uri`: `None` raises `TypeError`; a blank or malformed URI (fewer than three segments, or a segment that is not a simple segment) raises `ValueError` with the message `Unparseable template URI: <input>`.

To override a built-in template (for example `PRIVATE_LINE_COMPLAINT_URI`), place `template.md` and `slot.json` under the same relative path in the local root directory and keep using the original constant in the code. In `local_file` mode the local copy wins; a file the local root does not carry falls back to the built-in resources with a one-time `prompt_resource_builtin_fallback` warning per resource path. Only when a file is missing both locally and in the built-in resources does the generation chain raise `PromptGenerationError` and the validation chain raise `ContentValidationError`, both with the `template.not_found` code.

#### Step4 Verification and Troubleshooting

After starting the client or the server, confirm and troubleshoot as follows:

1. **Missing resources**: when a template is not found, the generation chain raises `PromptGenerationError` and the validation chain raises `ContentValidationError`, both with the `template.not_found` code; in `local_file` mode the template resolves local-first with the built-in fallback, so the file must exist under the local root at the exact `template_uri` path or in the built-in resources — complete the directory structure per the hint.
2. **Content not updated**: changes to local files do not take effect without a restart; restart the SDK process and reconstruct.
3. **LLM instructions and error messages cannot be customized**: `prompts/` and `errors/` are read only from the built-in resources; local copies are ignored with a warning.

> Once your custom template is in place and you want the negotiation capability on top of it, see the [ran-energy-saving sample README](../../a2a-t-sample/ran-energy-saving/README.md) — its Negotiation-T chapter (§4) walks the end-to-end negotiation integration path per negotiation kind (what the reference code does, what you can copy as-is, what you must write yourself), together with the client negotiation-response provider, the error-code mapping, the transports, and the demo-to-production checklist, with the sample as the worked example.

## 1.6 Logging Configuration and Integration Guide

### 1.6.1 Logging Mechanism Overview

The SDK's LLM call logs are emitted through the Python standard library `logging` module using the **dedicated logger** `a2a_t.llm.call`, decoupled from other business logs of the application, making level control and filtering easy:

| Log category | Level | Content | Controlled by a switch |
| --- | --- | --- | --- |
| Call summary logs (`llm_call event=request` / `event=response` / `event=error`) | DEBUG | Timestamp, model, message count/character count, elapsed time (elapsed_ms), input/output/total tokens (prompt_tokens/completion_tokens/total_tokens), response content length (content_chars), response_id; **no message content** | No, emitted at the DEBUG level |
| Full message logs (`llm_call event=request_body` / `event=response_body`) | DEBUG | Complete request messages and response content, **not truncated** | Yes, controlled by `A2AT_LLM_DETAIL_LOG_ENABLED`, off by default |

Summary log example:

```text
llm_call event=response ts=2026-09-14T08:12:36.012Z provider=openai model=deepseek-v3 elapsed_ms=2556.4 prompt_tokens=512 completion_tokens=120 total_tokens=632 content_chars=344 response_id=chatcmpl-abc123
```

Key points:

1. **No message content is printed by default**: `A2AT_LLM_DETAIL_LOG_ENABLED` defaults to `false`; the summary logs are visible only when the integrator opens the dedicated logger to DEBUG, and at the production default INFO/WARN level the SDK produces no extra output.
2. **Two-level control**: first set the `a2a_t.llm.call` level to DEBUG through the application's logging configuration (deciding whether the summary logs are visible), then set `A2AT_LLM_DETAIL_LOG_ENABLED=true` as needed (deciding whether full messages are printed).
3. **Risk warning**: enabling the switch prints detailed LLM interaction content, which may print sensitive information (business templates, slots, negotiation messages, model responses, etc.) or consume large amounts of log space; **use it only during the project DEBUG phase and keep the config off in production**.

### 1.6.2 Configuration

Add the following to `.env` (`package_data/.env` or the file pointed to by `env_path`), or set the same-named OS environment variable:

```properties
# Whether to print the complete LLM request and response messages (not truncated). Default false.
# Risk warning: enabling this prints detailed LLM interaction content, which may expose
# sensitive information or consume log space; use it only during the project DEBUG
# phase and keep this config off in production.
A2AT_LLM_DETAIL_LOG_ENABLED=false
```

| Value | Behavior |
| --- | --- |
| `false` (default, unset, or empty) | Does not print complete request/response messages |
| `true` | Prints full messages on top of the DEBUG-level logs, with no truncation |

`true`/`false` is case-insensitive; any other invalid value is recorded as a configuration parsing error and the SDK raises `LLMConfigError` at construction.

### 1.6.3 Integration Configuration Guide

Opening LLM call logs requires cooperation from the application side (recommended only in joint debugging environments). The log level (logger) and the output location/rotation (handler) are the two layers of logging configuration: the level decides which log events are produced, and the handler decides which file the events are written to and how they rotate. Common configurations are:

**Option A: global DEBUG (affects all application modules, joint debugging only)**

```python
import logging

logging.basicConfig(level=logging.DEBUG)
```

**Option B: only enable the SDK LLM call logs (recommended, output path + rotation)**

```python
import logging
from logging.handlers import RotatingFileHandler

call_logger = logging.getLogger("a2a_t.llm.call")
call_logger.setLevel(logging.DEBUG)

# Output path and rotation: 100 MB per file, keeping 7 historical copies
handler = RotatingFileHandler(
    "logs/llm-call.log", maxBytes=100 * 1024 * 1024, backupCount=7, encoding="utf-8"
)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
call_logger.addHandler(handler)
# Stop propagating to the root logger to avoid duplicating console output
call_logger.propagate = False
```

For daily rotation, use `TimedRotatingFileHandler("logs/llm-call.log", when="midnight", backupCount=7)` instead.

**Typical troubleshooting scenarios**:

| Goal | Action |
| --- | --- |
| Observe the token usage and elapsed time of each LLM call | Set the dedicated logger to DEBUG, keep the switch at the default `false` |
| Confirm the request construction and model response content | Set the dedicated logger to DEBUG + `A2AT_LLM_DETAIL_LOG_ENABLED=true`, restore `false` and the logger level after troubleshooting |
| Inspect messages by file | Look at `logs/llm-call.log` (historical rotation files are `llm-call.log.1`, `llm-call.log.2`, ...); may be cleaned manually after troubleshooting |
| Production environment | Keep the logger at the default (INFO and above) and the switch at `false`; both off |

> Note: the SDK only produces log events and configures no handler/level; the log output path and rotation policy are entirely decided by the integrator's configuration (the examples above are suggestions only). Once `A2AT_LLM_DETAIL_LOG_ENABLED` is enabled, every LLM call outputs its complete message; set per-file size limits and retention counts as in the examples to avoid filling the disk. If the integrator does not configure logging at all, Python by default sends only WARNING and above to stderr, so the DEBUG-level `llm_call` logs are invisible.

## 1.7 Observability Integration Guide

### 1.7.1 Capability Overview

Purpose: answer the question "what happened after the request went out" during joint debugging and O&M — who called whom, which step the task has reached, how long each step took, and how many rounds a negotiation went through. The SDK's observability module is based on OpenTelemetry (the industry-standard observability data framework) and automatically records the A2A interaction process. The recorded data falls into three categories:

| Data type | Description | Typical use |
| --- | --- | --- |
| Traces | The complete course of one interaction from the client initiating the request to the server finishing the processing, broken down into per-step records: the client sending the request, the server handling the request, and each streamed event are each a record | Troubleshoot "where the request is stuck" and confirm whether the records from both ends correlate |
| Metrics | Time-aggregated values, such as the task request duration and the number of negotiation rounds to convergence | Observe overall trends and configure alerts |
| Logs | Structured records (JSON) of key events, automatically carrying the trace identity | Look up the detailed messages and status changes of one interaction by the trace identity |

Integration: **register once on the client `ClientFactory` and wrap the request handler once on the server**; afterwards the SDK records the data above automatically — no business code changes and no hand-written OpenTelemetry code are needed. Without a data collection endpoint, the records go to the console (directly visible during joint debugging); with an endpoint configured, they are exported to an OpenTelemetry collector and viewed in a backend (such as Jaeger or Langfuse).

Notes:

1. Observability is an optional capability installed through the extra dependency `a2a-t-sdk[observability]`; without it the SDK behavior is unaffected.
2. The observability logic has zero impact on the business flow: a recording failure only produces a warning log and never interrupts request processing; it can be switched off entirely or per data type.
3. Difference from section 1.6: section 1.6 covers the SDK-internal LLM call logs (for prompt tuning), while this section covers the full A2A interaction chain, whose data can be exported to a unified observability backend.

### 1.7.2 Integration Steps

#### Step1 Install Dependencies

The observability module's code ships with `a2a-t-sdk` — no separate package is needed; however, the OpenTelemetry components it relies on at runtime are optional dependencies that `pip install a2a-t-sdk` does not install — without them the observability logic silently disables itself (no records are produced and the business flow is unaffected), so the extra dependency is needed to fill the gap:

```bash
pip install a2a-t-sdk[observability]
```

> If the environment already has the OpenTelemetry components installed (for example, other observability capabilities are integrated), this step can be skipped.

#### Step2 Client Integration

Before creating clients with the official `ClientFactory`, register the factory once; every client produced by that factory is then observed automatically:

```python
from a2a.client.client import ClientConfig
from a2a.client.client_factory import ClientFactory
from a2a.utils.constants import TransportProtocol
from a2a_t.observability import register_client_factory

factory = ClientFactory(
    ClientConfig(
        supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
        use_client_preference=True,
    )
)
register_client_factory(factory)  # register once; no other business code changes
a2a_client = factory.create(agent_card)
```

After registration the client automatically: records the request initiation, records each streamed event it receives, and injects the trace identity (`traceparent`) into the request headers to correlate with the server-side records.

#### Step3 Server Integration

Wrap the official request handler with `A2ATRequestHandlerDecorator`, then assemble the routes as usual:

```python
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_rest_routes
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a_t.observability import A2ATRequestHandlerDecorator
from starlette.applications import Starlette

request_handler = A2ATRequestHandlerDecorator(  # one wrapper around the original handler
    DefaultRequestHandler(
        agent_executor=executor,
        task_store=InMemoryTaskStore(),
        agent_card=agent_card,
    )
)

app = Starlette(routes=[
    *create_agent_card_routes(agent_card),
    *create_rest_routes(request_handler),
])
```

After wrapping, the server automatically: records the request handling (extracting the trace identity from the request headers to join the client records into the same trace), records each streamed event it sends, and records push notification deliveries.

> Both the official `DefaultRequestHandler` (a2a-sdk 1.1.x) and the `LegacyRequestHandler` can be wrapped directly.

#### Step4 Configure the Data Destination

Observability configuration is read only from **OS environment variables** (the business configuration in section 1.8 supports both `.env` files and OS environment variables, with same-named file keys taking precedence). The SDK completes its initialization automatically on the first observed call. Common settings:

| Environment variable | Default | Description |
| --- | --- | --- |
| `A2AT_OBSERVABILITY_ENABLED` | `true` | Master switch; set to `false` and the module becomes fully transparent, producing no records |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Data collection endpoint address. When unset, records are printed to the console for direct inspection during joint debugging |
| `OTEL_SERVICE_NAME` (or `A2AT_SERVICE_NAME`) | `a2a-t-agent` | The service name of this process shown in the backend; use different values for the client and the server |
| `A2AT_EXPORTER_PROTOCOL` | `grpc` | Export protocol; `http/protobuf` is also supported |

Notes:

1. If the application has already initialized OpenTelemetry itself (for example, other observability components are integrated), the SDK does not override the existing configuration.
2. Initialization can also be done explicitly in code: `from a2a_t.observability import setup; setup(endpoint=..., service_name=...)`; the passed arguments take precedence over environment variables.
3. For the complete configuration list (per-data-type switches, message payload logging switches, etc.), see 1.7.4.

#### Step5 Verify the Integration

Without `OTEL_EXPORTER_OTLP_ENDPOINT` configured, both consoles print the JSON of every trace record for direct inspection. The repository ships a runnable end-to-end sample (with three scenarios — task dispatch, LLM prompt generation, and multi-round negotiation — plus instructions for connecting a Langfuse backend); run the sample before integrating into your own project:

```bash
cd a2a-t-sample
# PowerShell: $env:PYTHONPATH = "$PWD\observability-sample\src"
export PYTHONPATH="$PWD/observability-sample/src"
uv run python -m obs_sample.server_main                    # terminal 1: the server (port 8100)
uv run python -m obs_sample.client_main --scenario=native  # terminal 2: the client
```

For details, see [observability-sample/README.md](../../a2a-t-sample/observability-sample/README.md).

### 1.7.3 What Gets Recorded Automatically

After integration, no observability code is needed; the SDK records automatically per interaction action:

| Interaction action | What is recorded automatically |
| --- | --- |
| The client initiates a request (SendMessage / SendStreamingMessage, etc.) | The client entry record, with the trace identity injected into the request |
| The server receives and handles the request | The server entry record, joined with the client entry record into the same trace |
| The server streams out events (status changes, result artifacts, completion, etc.) | One record per event, carrying the event kind (`streaming.event.kind`) and the task status (`task.status`) |
| Negotiation messages (Negotiation-T) sent or received | A negotiation record carrying the negotiation identity (`negotiation.id`), the current round (`negotiation.round`), and the negotiation action (`negotiation.performative`); when the negotiation reaches agreement or terminates, the converged-rounds metric `a2at.negotiation.total_rounds` is reported automatically |
| The server delivers a push notification | A push record (`SendMessage-pushNotification`) |
| A task request finishes processing | The duration metric `a2at.task.request.duration` (recorded on both ends, told apart by the `a2at.span.side` attribute) |
| The LLM is called through an SDK facade such as `A2ATClient` | The input/output token usage is recorded automatically onto the subsequent trace |
| Key events (task status changes, result artifacts, etc.) | Structured JSON logs on the logger `a2at.observability`, automatically carrying `trace_id` / `span_id` for looking up logs by the trace identity |

The trace records also automatically carry A2A-T business attributes (prefixed with `gen_ai.agent.a2at.`), which the backend can filter and aggregate by. Common attributes:

| Attribute | Description | Source |
| --- | --- | --- |
| `extension.name` | The A2A-T extension type of this interaction (Task-T / Negotiation-T / Notification-T / Authorization-T) | Extracted from the extension URI in the message metadata |
| `task.type` | The task type (for example "configuration dispatch") | Extracted from the message body by the template section heading |
| `notification.topic` | The notification subscription topic | Same as above |
| `authorization.policy.operation.type` | The operation type of the authorization policy | Same as above |
| `negotiation.id` / `negotiation.round` | The negotiation identity and the current round | Extracted from the `negotiationContext` in the message metadata |

For example, filtering by `extension.name=Task-T` in the backend shows only the traces of task-dispatch interactions; querying by `negotiation.id` reconstructs the complete course of a multi-round negotiation.

### 1.7.4 Configuration Reference

All observability configuration items are read from OS environment variables (not from the `.env` file):

| Environment variable | Default | Description |
| --- | --- | --- |
| `A2AT_OBSERVABILITY_ENABLED` | `true` | Master switch; `false` makes the module fully transparent |
| `A2AT_TRACE_ENABLED` / `A2AT_METRIC_ENABLED` / `A2AT_LOG_ENABLED` | `true` | Per-data-type switches; for example, metrics and logs keep working with traces switched off |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Data collection endpoint; when unset, records go to the console (joint-debugging mode) |
| `A2AT_CONSOLE_EXPORTER` | `true` | Set to `false` to turn off the console output of the joint-debugging mode (no output at all when no collection endpoint is configured) |
| `OTEL_SERVICE_NAME` (or `A2AT_SERVICE_NAME`) | `a2a-t-agent` | Service name |
| `A2AT_AGENT_ROLE` | unset | Process role marker (such as `client` / `server`), written into the resource attribute `agent.role` |
| `A2AT_EXPORTER_PROTOCOL` | `grpc` | Export protocol; `http/protobuf` is also supported |
| `OTEL_EXPORTER_OTLP_HEADERS` | unset | OTLP exporter authentication headers for authenticated collectors, standard `key1=value1,key2=value2` format; an explicit `otlp_headers` config value takes precedence |
| `A2AT_EVENT_SPAN_ENABLED` | `true` | Per-event span switch; `false` turns off only the one-record-per-streaming-event spans — entry / negotiation / push records and the event logs stay on (see 1.7.10) |
| `A2AT_EXTRACT_REQUEST` / `A2AT_EXTRACT_RESPONSE` | `false` | Whether to write the request/response message payload into the attributes of the trace records (JSON, truncated per the same rule as the payload logs) |
| `A2AT_LOGS_PAYLOAD_ENABLED` | `false` | Whether to include the message payload in the structured logs |
| `A2AT_LOGS_PAYLOAD_MAX_LENGTH` | `4096` | Maximum length (characters) of one payload entry; the excess is truncated and marked with `[truncated]` |
| `OTEL_INSTRUMENTATION_A2AT_SDK_ENABLED` | `true` | Hard switch; `false` disables all observability logic at module load time |

> Risk warning: with `A2AT_EXTRACT_REQUEST` / `A2AT_EXTRACT_RESPONSE` or `A2AT_LOGS_PAYLOAD_ENABLED` enabled, the request and response payloads (including the prompt content) enter the trace attributes or the logs and may contain sensitive information — use them only during joint debugging and keep them off in production; long payloads also increase the data volume significantly, so control them with `A2AT_LOGS_PAYLOAD_MAX_LENGTH`. For redaction, pass a custom `payload_redactor` function when constructing `A2ATObservabilityConfig` (redaction runs before truncation), and pass the config through `register_client_factory(factory, config=...)` or `A2ATRequestHandlerDecorator(handler, config=...)`.

Beyond environment variables, fine-grained code-level control is passed through `A2ATObservabilityConfig` constructor arguments (explicit arguments > env vars > defaults) — via `register_client_factory(factory, config=...)`, `A2ATRequestHandlerDecorator(handler, config=...)`, `wrap_client(client, config=...)`, or `a2at_client_call(..., config=...)`. The fields added by the observability integration layer (existing fields such as the per-data-type switches and `payload_redactor` are covered above):

| Field | Description |
| --- | --- |
| `otlp_headers` | OTLP exporter authentication headers (such as `{"authorization": "Bearer ..."}`) for authenticated collectors; excluded from `repr` so secrets never leak into logs or exception traces; an explicit value beats the `OTEL_EXPORTER_OTLP_HEADERS` env var |
| `parent_context_provider` | Server-side parent-context callback `Callable[[context], Context \| SpanContext \| str \| None]` — called per request, so it must be fast and non-blocking; see 1.7.8 |
| `event_span_enabled` | Per-event span switch, the code-level counterpart of `A2AT_EVENT_SPAN_ENABLED`; see 1.7.10 |
| `span_filter` | Creation-time SDK-span filter `(span_name, attributes) -> bool`; `False` skips the span; see 1.7.10 |
| `scope_allowlist` | Instrumentation-scope allowlist, honored only for the SDK auto-installed providers; see 1.7.10 |
| `sampler` | Pass-through OTel `Sampler`, honored only for the SDK auto-installed providers; see 1.7.10 |
| `attribute_provider` | Extra server entry-record attributes `(span_name, attribute_snapshot) -> Mapping`; see 1.7.12 |

### 1.7.5 Adding Observability Data in Business Code (Optional)

Beyond the automatic records, the SDK provides three additional entry points for use as needed:

**1. Add business attributes to the current step**

In business code such as `AgentExecutor.execute`, call `current_span()` to get a view of the current step and append custom attributes (for example, a business order number):

```python
from a2a_t.observability import current_span

span = current_span()
if span is not None:
    span.set_attribute("biz.order_id", order_id)
```

It returns `None` when observability is not integrated or no trace is in progress; the caller just checks for `None`.

**2. Record a piece of business processing manually**

Use `A2ATSpan` to record the duration and attributes of a piece of business processing:

```python
from a2a_t.observability import A2ATSpan

with A2ATSpan("query-ne-config") as span:
    span.set_attribute("ne.name", ne_name)
    query_ne_config(ne_name)
```

**3. Record SDK facade calls**

Wrap an `A2ATClient` / `A2ATServer` instance with `trace_facade` to record one step per SDK-internal processing such as prompt generation and message validation (named like `a2at.sdk.client.generate_task_prompt_from_text`):

```python
from pathlib import Path
from a2a_t.client.a2at_client import A2ATClient
from a2a_t.observability import trace_facade

client = trace_facade(A2ATClient(env_path=Path("package_data/.env")))
```

> The entry points above automatically become no-ops (producing no records) when the observability dependencies are not installed or the master switch is off, so the business code needs no extra checks.

### 1.7.6 Transport-Agnostic Client Call

Requests that do NOT travel through the official a2a-sdk client — a hand-rolled httpx transport, a vendor SDK, or a message queue — get one-line wrapping via `a2at_client_call`: the call produces the same client entry record as the official client (operation name, identifiers, extension / negotiation attributes, dual duration metrics, status set by outcome) and has `traceparent` injected into the outgoing headers. The context manager yields `A2ATClientCall(span, headers)`:

```python
import httpx
from a2a_t.observability import a2at_client_call

with a2at_client_call(
    "SendMessage",                              # span / operation name
    headers={"Authorization": "Bearer ..."},    # a FRESH dict per call
    task_id="task-42",
    context_id="ctx-7",
    protocol="http/json",
) as call:
    resp = httpx.post(url, json=payload, headers=call.headers)
    # "traceparent" has been injected into call.headers;
    # call.span is this step's record (None when observability is off)
```

Parameters: `operation` (span name); `headers` (the request headers dict, injected in place); `task_id` / `context_id` / `message_id` (identifiers written onto the record); `role` (message role); `message_metadata` (message metadata mapping — `extension.name`, `negotiation.*` and the regex business attributes are extracted from it); `extensions` (A2A-T extension URIs); `parts_count` (message part count); `protocol` (transport protocol name); `attributes` (extra attributes merged onto the record); `config` (optional `A2ATObservabilityConfig` override).

| Aspect | Behavior |
| --- | --- |
| Parent resolution order | An existing `traceparent` in `headers` (the call joins that trace) → the current ambient context → a new root |
| Degradation | Observability dependencies missing, master switch off, or trace off → no-op: `call.span` is `None` and `headers` is unchanged; with only trace off, the duration metrics still record |
| Headers reuse | Pass a FRESH dict per call: reusing a dict leaves the previous call's `traceparent` inside, and the next call silently becomes its child |

### 1.7.7 Traceparent Continuation (Async Callback Recovery)

Async callbacks, late push notifications, and process restarts cannot rely on the ambient context — by the time the follow-up work runs, the original step is long gone. The continuation convention:

| Scenario | API | Trace relationship |
| --- | --- | --- |
| Synchronous continuation — the new step is a child of the original one | `A2ATSpan("step", parent_traceparent=tp)` | PARENT |
| Async / late / restarted continuation — an independent branch of the same trace | `A2ATSpan("step", link_traceparents=(tp,))` | LINK (NOT parent) |

The distinction matters: a LINK keeps the two records correlated without making the late step the parent of unrelated later work. Extract the traceparent mid-processing via `current_span().traceparent` (or the `traceparent` property of a manual `A2ATSpan`); attach a link to an already-started span with `add_link_traceparent(tp)`. Invalid traceparent strings are silently ignored, never raised:

```python
from a2a_t.observability import A2ATSpan, current_span

# At request time: capture the trace identity of the in-flight step
span = current_span()
tp = span.traceparent if span is not None else None
mq.publish(request_body, properties={"traceparent": tp})

# Later, possibly in another process:

with A2ATSpan("on_task_completed", parent_traceparent=tp):   # sync follow-up → child
    notify_upstream()

with A2ATSpan("push_notification", link_traceparents=(tp,)):  # async / late → LINK
    send_push()
```

Interop helpers convert between the traceparent string and OTel objects: `span_context_from_traceparent` (string → `SpanContext`, `None` on invalid input), `traceparent_from_span_context` (the reverse), and `context_from_traceparent` (string → a `Context` usable as `start_span(context=...)`). For plain header propagation keep using `inject_traceparent(headers)` / `extract_trace_context(headers)` and the `TRACEPARENT_HEADER` constant.

### 1.7.8 Server Parent Resolution (Non-HTTP Inbound)

The server entry record resolves its parent trace in a fixed order: **request headers (`traceparent`) → the `state["a2at.parent_traceparent"]` carrier → the configured `parent_context_provider` → the ambient context**. The last two tiers serve inbound paths without HTTP headers (message-queue adapters, internal RPC):

1. **State carrier**: before handing a message to the request handler, write the upstream traceparent into the call context state — the lookup covers both `context.state` and `context.call_context.state`.
2. **`parent_context_provider`**: a config callback `Callable[[context], Context | SpanContext | str | None]`, called per request — it must be fast and non-blocking, and returning a plain traceparent string is accepted. Provider exceptions are swallowed with a WARN and the next tier applies.

```python
from a2a.server.request_handlers import DefaultRequestHandler
from a2a_t.observability import A2ATObservabilityConfig, A2ATRequestHandlerDecorator

def parent_from_envelope(context):
    # MQ adapter: the upstream traceparent rides on the call context
    return getattr(context, "envelope_traceparent", None)  # a str is accepted

config = A2ATObservabilityConfig(parent_context_provider=parent_from_envelope)
request_handler = A2ATRequestHandlerDecorator(
    DefaultRequestHandler(agent_executor=executor, task_store=store, agent_card=card),
    config=config,
)
```

The state-carrier variant, on the adapter side:

```python
# MQ adapter: stash the upstream traceparent before the handler runs
context.state["a2at.parent_traceparent"] = message.properties["traceparent"]
```

### 1.7.9 Lifecycle and Diagnostics

- `flush(timeout_seconds=5)`: flush the trace / metric / log providers installed by the SDK auto-config (user-installed providers are never touched). Call it before a quick process exit to avoid losing buffered records; one provider's flush failure is logged and does not block the others.
- `shutdown()`: shut down the SDK-installed providers (pending records are flushed); idempotent — safe to call from both atexit and tests; user-installed providers untouched.
- `otel_status() -> OtelStatus(configured, reason, provider_owner)`: three-state diagnostics answering "why is my telemetry not flowing" — `provider_owner` is `"none"` (OTel not installed, or nothing configured yet), `"user"` (a user-installed provider made the auto-config skip), or `"sdk"` (auto-configured by this SDK).
- `setup(endpoint, service_name, protocol)`: gains a `protocol` parameter taking the same values as `A2AT_EXPORTER_PROTOCOL` (`grpc` / `http/protobuf`; invalid values fall back to `grpc` with a warning).

```python
from a2a_t.observability import otel_status, setup, shutdown

setup(endpoint="http://collector:4318", service_name="my-agent", protocol="http/protobuf")
# ... at process exit:
print(otel_status())  # OtelStatus(configured=True, reason='sdk auto-configured', provider_owner='sdk')
shutdown()            # idempotent
```

### 1.7.10 Data Volume Control

Four opt-in knobs on `A2ATObservabilityConfig` trim the record volume; the defaults keep the current behavior:

| Field | Level | Behavior |
| --- | --- | --- |
| `event_span_enabled` (env `A2AT_EVENT_SPAN_ENABLED`, default `true`) | Per-event records | `false` turns off ONLY the one-record-per-streaming-event spans; entry / negotiation / push records and the event logs stay on |
| `span_filter` | Creation time | `(span_name, attributes) -> bool`; `False` skips the SDK-created record before it starts; a raising filter defaults to creating it |
| `scope_allowlist` | Instrumentation scope | Records from instrumentation scopes outside the allowlist are dropped; effective only for the SDK auto-installed TracerProvider |
| `sampler` | Sampling | Pass-through OTel `Sampler` for the SDK auto-installed provider; combine with `scope_allowlist` to drop third-party instrumentation noise |

```python
from a2a_t.observability import A2ATObservabilityConfig

config = A2ATObservabilityConfig(
    event_span_enabled=False,                                   # stop per-event records
    span_filter=lambda name, attrs: not name.endswith("-event"),
    scope_allowlist=("a2a_t.observability",),                   # keep only SDK instrumentation
)
```

### 1.7.11 Integration Utilities

Two one-line helpers cover the remaining integration gaps:

- `wrap_client(client, config=None)`: retrofits observability onto an a2a-sdk client that was built before `register_client_factory` (or hand-constructed) — its `_transport` is replaced in place with the observability decorator. The client is returned so the call can chain onto a construction expression; idempotent; a client without `_transport` is returned as-is.
- `instrument_httpx(client, header_name="traceparent")`: appends a request event hook to an httpx `AsyncClient`-shaped object that injects the current span's W3C `traceparent` into every outbound request — A2A and non-A2A alike. Existing headers (including a caller-set `traceparent`) are never overwritten, prior event hooks are preserved, and the call is idempotent.

```python
import httpx
from a2a_t.observability import instrument_httpx, wrap_client

a2a_client = wrap_client(factory.create(agent_card))  # retrofit an already-built client
http = instrument_httpx(httpx.AsyncClient())         # outbound traceparent for ALL its requests
```

### 1.7.12 Semantic Attributes

The server entry record now also carries `message_id` and `role` (a2a-java parity; previously client-only), plus the transport marker `gen_ai.agent.a2a.transport` (read from the call context state), and — extracted from the message metadata — `gen_ai.agent.a2at.template.uri` and `gen_ai.agent.a2at.negotiation.type` (INFORMATION / TARGET / FEASIBILITY), naming the task template and the negotiation flavor of the interaction.

For business fields beyond the built-in set, the `attribute_provider` config field is the extension point: a `Callable[[span_name, attribute_snapshot], Mapping]` invoked when the server entry record writes its attributes; the items of the returned mapping are merged onto the record. The raw span object is never handed out, and a raising provider only loses its extra attributes (WARN) without touching the business flow:

```python
from a2a_t.observability import A2ATObservabilityConfig

config = A2ATObservabilityConfig(
    attribute_provider=lambda name, attrs: {
        "biz.tenant": attrs.get("gen_ai.conversation.id", "-").split(":")[0],
    },
)
```

## 1.8 Configuration Reference

The SDK provides `env.example` as a sample configuration file. Copy it to `package_data/.env`, pass another file through an explicit `env_path`, or omit files entirely and set same-named OS environment variables. The A2A-T Client and Server read configuration at construction with precedence **keys defined in `.env` > same-named OS environment variables > SDK defaults**. A missing default file is allowed when `env_path` is omitted, while an explicit path must exist. A file entry `KEY=` is an explicit empty value and does not fall back to the environment; remove the key or use `${VAR}` interpolation as described in Step2. `A2AT_LLM_PROVIDER`, `A2AT_LLM_MODEL`, and `A2AT_LLM_API_KEY` are required and must not be empty; all other settings are optional. The configuration items are:

| Configuration item                      | Description                                                         |
| ------------------------------------- | ------------------------------------------------------------ |
| `A2AT_LANGUAGE`                       | Language of the prompt resources; built-in `zh-CN` and `en-US`, default `en-US`        |
| `A2AT_PROMPT_SOURCE_TYPE`             | Source of the prompt resources; supports `packaged` (default since 1.1.0) and `local_file` |
| `A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR` | Custom local prompt resource root directory; in `local_file` mode an empty value uses the built-in resource directory, while an explicitly configured non-empty path must exist and be a directory; only the business content (templates/slots/scenarios of Task-T/Notification-T/Authorization-T plus Negotiation-T templates and negotiation-vocabulary) is read from this root, while LLM prompts and error messages are read only from the built-in resources |
| `A2AT_INPUT_TEXT_MAX_CHARS`           | Maximum character count of free-text inputs (from-text generation and message validation entry points); oversized inputs fail fast with the error code `input.text_too_long`, default `16384`; structured data that does not involve LLM calls is not limited |
| `A2AT_LLM_PROVIDER`                   | **Required and non-empty**; supported LLM protocol type, currently only `openai`        |
| `A2AT_LLM_MODEL`                      | **Required and non-empty**; model name                             |
| `A2AT_LLM_API_KEY`                    | **Required and non-empty**; LLM API key                          |
| `A2AT_LLM_BASE_URL`                   | LLM service endpoint (OpenAI-compatible)                            |
| `A2AT_LLM_MAX_TOKENS`                 | Maximum number of generated tokens for structured completion calls; default `16384` (leaves room for a reasoning model's thinking plus the JSON object); `none`/`null` disables the cap and leaves the provider parameter unset; zero, negative and non-integer values are configuration errors |
| `A2AT_LLM_TEMPERATURE`                | Sampling temperature, sample value `0`; the provider default is used when empty; a set value must be a finite number of 0 or more |
| `A2AT_LLM_TIMEOUT_SECONDS`            | LLM request timeout (seconds), sample value `60`; the provider default is used when empty; a set value must be a finite number greater than 0 |
| `A2AT_LLM_HISTORY_WINDOW`             | Number of conversation history messages to keep, default `10`                            |
| `A2AT_LLM_REASONING_EFFORT`           | Reasoning effort; values `none`/`minimal`/`low`/`medium`/`high`/`xhigh`; not set when empty |
| `A2AT_LLM_SSL_VERIFY`                 | Whether to verify the TLS certificate chain and hostname of the LLM endpoint; setting `false` disables both; prefer importing a trusted CA, use only short-term in controlled environments, default `true` |
| `A2AT_LLM_SESSION_MAX_TOTAL`          | Maximum total number of tracked sessions, default `300`                                 |
| `A2AT_LLM_SESSION_MAX_PER_PROVIDER`   | Maximum number of tracked sessions per provider, default `100`                           |
| `A2AT_LLM_MAX_ATTEMPTS`               | Maximum number of attempts for retryable LLM steps, range 1-10 (out-of-range values are clipped), default `3` |
| `A2AT_LLM_DETAIL_LOG_ENABLED`         | Whether to print the complete LLM request/response messages (not truncated), default `false`; enabling it may print sensitive information or consume log space, use only in the DEBUG phase and keep it off in production; time/token/elapsed-time summary logs are emitted at DEBUG level by the dedicated logger `a2a_t.llm.call`, see 1.6 |
