# RAN 节能 —— 面向真机网管集成的 A2A-T 客户端

本样例是 RAN 节能集成的**客户端**：ADK agent 读取运维人员请求，A2A-T SDK 生成 Task-T，
客户端与厂商网管（或本地参考 RAN 服务端）协商，直到任务被接受并执行。所有决策均由模型产生，
不再提供 scripted / offline 决策模式。

客户端对外提供一个入口：**Web UI**（presentation），供工程师操作。

样例还附带一个**本地 RAN 参考服务端**，便于在没有厂商网管时自测。

## 范围

### 场景

场景均为无线节能用例，围绕用自然语言创建与修改节能任务展开。定义两个用例：

- **UC1 —— 不同吞吐量目标**：节能区域可按场景分类；每个场景有各自的峰/闲时段和不同的目标
  网络吞吐量，因此各区域的节能目标不同。
- **UC2 —— 业务韧性**：受能源转型、基础设施条件、气候挑战与地缘政治影响，区域停电时有发生；
  这些区域在停电时段的节能目标需要修改为极限节能。

本样例是 SDK 验收/集成测试床，不是客户交付产品：交付的是源码与启动器，不包含离线安装包、
备份/升级或权限模型。

```mermaid
flowchart LR
    engineer(["运维工程师"])

    subgraph ui["OSS Agent — :8080"]
        presentation["Presentation"]
        agent["OSS Agent 核心<br/>工作流 + 协商决策器"]
        tester["/tester 验收台"]
        presentation --> agent
        tester --> agent
    end

    ems["RAN Agent<br/>A2A-T / 标准 A2A"]
    ref["Mocked RAN Agent<br/> :8000<br/>（可选）"]

    engineer --> presentation
    agent -->|"A2A-T：Task-T + Negotiation-T<br/>或 A2A：消息 + INPUT_REQUIRED"| ems
    agent -->|"相同协议，仅进场前自测"| ref
    ems -.->|"按 taskId / contextId 推送 webhook"| agent
```


## 目录结构

| 路径 | 职责 |
|---|---|
| `ossagent/` | OSS Agent 核心；`composition.py` 是模块入口 |
| `ossagent/understanding/` | 请求理解：ADK 把运维原文读成业务字段（仅用于展示与 approval 1） |
| `ossagent/decision/` | 协商决策模型：原则、提示词、pure A2A 策略与守卫 |
| `ossagent/runtime/` | 确定性运行时：A2A/A2A-T 链路、EMS transport、发现、run/service 层与客户端 store |
| `ossagent/business/` | 业务资产：场景、run 目录、服务区域与 run spec |
| `web/` | OSS Agent 的 Web 呈现层：运行控制、`/tester` 挂载与 `/status` |
| `testing/mock_ems/` | 本地参考 RAN Agent：服务端 agent、协商策略与任务执行 |
| `testing/tester/`、`testing/corpus/` | 验收控制台与手工维护的 YAML 用例集 |
| `protocol/` | 仅共享 A2A/A2A-T 词汇：消息、协商类型、目标语法 |
| `shared/` | 配置、trace、webhook 等横切基础设施 |
| `run_demo.py` | UI 与参考服务端的启动器 |

产品层是 `ossagent/`；`testing/` 与 `web/` 下的内容都是演示/测试外围。performative、轮次与
Task 生命周期由确定性运行时控制，决策模型只负责给出决策。

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/TECHNICAL-zh.md`](docs/TECHNICAL-zh.md) | 进程拓扑、协议链路、决策职责、持久化 |
| [`docs/EMS-INTEGRATION-zh.md`](docs/EMS-INTEGRATION-zh.md) | 客户网管对接、`.env`、接口白名单、常见故障 |
| [`docs/TESTER-ARCHITECTURE-zh.md`](docs/TESTER-ARCHITECTURE-zh.md) | `/tester` 批次、语料与报告 |
| [`docs/TRACE-METRICS-zh.md`](docs/TRACE-METRICS-zh.md) | trace、Langfuse 与 metrics |
| [`docs/adk-usage-assessment-capabilities-scenarios-and-selection-zh.md`](docs/adk-usage-assessment-capabilities-scenarios-and-selection-zh.md) | ADK 能力、场景适配 |

每份文档都有对应的英文版本（去掉 `-zh`）。

## 1. 快速开始（真机网管）

1. 复制 `env.example` 为 `.env`，填写：
   - `ADK_MODEL_*`（必填），以及需要单独配置的 `A2AT_LLM_*`（SDK 结构化调用）；
   - `A2AT_SAMPLE_EMS_*`（A2A 地址、token 接口、用户名/密码、服务区域与站点）；
   - 网管经 NAT/代理访问本机时，填写 `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`。
2. 启动客户端对接厂商：

```bash
python run_demo.py --ems --ui --protocol both
```

真机 `--ems` 固定使用 webhook transport，交付 `.env` 模板中应显式设置
`A2AT_SAMPLE_LONG_TASK_TRACKING=1`。

3. 打开 `http://127.0.0.1:8080/`，选择协议（A2A-T 或标准 A2A），输入运维请求，并在页面时间线
   或 `/tester` 查看证据。

### 本地参考服务端

```bash
python run_demo.py --ui            # 本地 RAN 服务端 + UI，AgentCard 直连发现
python run_demo.py --stop          # 只停本实例启动的进程
python run_demo.py --stop --reclaim-port  # 另回收本实例遗留的 Web UI
```

## 2. 客户端链路

1. ADK intent 层读取运维请求（仅用于展示与 approval 1）。
2. SDK 从**运维原文**生成 Task-T，样例不重写请求、不猜测 slot。
3. 执行 SDK slot 抽取；`slot.*` 失败在 Task-T 生成前拦截，生成的 Task-T 只记录为本地通过证据
   （不再做第二次校验调用）。
4. 与网管协商：information / target / feasibility。自动模式下由 ADK agent 直接产生答复与决策；
   confirm 模式下 agent 产生建议（动作、理由与具体值），由工程师确认或改写，只有确认后的决策
   会发送。
5. 发送已接受请求，跟踪 Task 到终态（含长任务），发布报告。

Web UI 保留 approval 1（`--mode confirm`）；confirm 模式还会在工程师确认前展示 agent 的协商
建议。manual 模式保持纯人工。执行审批属于厂商网管，样例不再提供本地 MIE/MML 审批环节。

## 3. 测试台

`/tester` 使用用例集（`testing/corpus/cases`）对配置的端点执行验收，并导出 xlsx 报告，包含
Task-T、校验、发送、协商、accepted、working、final 各阶段证据。客户端始终使用 live 决策
agent；用例中记录的协商答复（`expect.protocols.<protocol>.negotiation.rounds`）仅作为期望
参考，不再回放。

```bash
# 先启动 UI，再打开 /tester。
python run_demo.py --ems --ui
```

正式验收必须对准真机网管；本地参考服务端只用于进场前演练。

### 语言

样例只有一种进程级语言：`--language en-US|zh-CN`（也可用 `A2AT_LANGUAGE`），启动器默认
`en-US`。它决定 SDK 提示词资源、场景数据、presentation、`/tester` 与 `/status` 的语言，修改后
需要重启。tester 会记录每个批次的创建语言；切换语言后打开旧批次，消息与导出仍使用该批次的
原语言，界面会给出提示。用例原文、wire/trace 证据与协议错误文本不做翻译。

## 4. 可观测性

- 每个 run 写入 `runs/<runId>/wire.jsonl` 与 `runs/<runId>/server-trace.jsonl`。
- Langfuse 导出可选（`LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`）；未配置时为空操作，
  且不影响协议结果。

## 5. 配置

所有键见 `env.example`。优先级：CLI 参数 > shell 环境 > 每 run `.env` > 源 `.env` > 默认值。

交付关键键：

| 键 | 含义 |
|---|---|
| `ADK_MODEL_*` / `A2AT_LLM_*` | ADK agent 与 SDK 结构化调用使用的模型端点 |
| `A2AT_SAMPLE_EMS_*` | 厂商 A2A 地址、token 接口与服务清单 |
| `A2AT_SAMPLE_WEBHOOK_*` | UI 回调接收端口及其公网 URL |
| `A2AT_SAMPLE_LONG_TASK_TRACKING` | 观察窗口结束后继续跟踪 Task |
| `A2AT_SAMPLE_AUTH_TOKEN` / `SERVER_AUTH_TOKEN` | UI 与本地服务端的 bearer token |

## 6. 测试

```bash
PYTHONPATH=. ../../.venv/Scripts/python.exe -m pytest tests -q
../../.venv/Scripts/python.exe -m ruff check ossagent testing web protocol shared tests run_demo.py
```

单元测试通过 `tests/support/` 下的 test-only double 替换模型与 SDK 结构化调用；集成与验收测试
使用配置的 live 端点与真机网管。样例不在 CI 中运行，本地全量套件是唯一自动化门禁。
