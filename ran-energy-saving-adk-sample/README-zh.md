# RAN 节能 —— 面向真机网管集成的 A2A-T 客户端

本样例是 RAN 节能集成的**客户端**。工程师在 Web UI 提交自然语言请求，A2A-T SDK 用运维原文
生成 Task-T，客户端与厂商网管（或本地参考服务端）协商，直到任务被接受并执行。模型只用于读取
请求和产生协商决策；performative、轮次与 Task 状态由确定性代码控制。

本样例是 SDK 验收与集成测试床，不是客户交付产品：交付源码与启动器，不包含离线安装包、
备份/升级路径或权限模型。

## 1. 范围

| 用例 | 行为 |
|---|---|
| UC1 —— 不同吞吐量目标 | 节能区域按场景分类。每个场景有各自的峰/闲时段与目标吞吐量，因此各区域得到不同的节能目标。 |
| UC2 —— 业务韧性 | 区域停电时，受影响区域需要在停电时段切换到极限节能。 |

支持：

- 同一 UI 上运行 A2A-T（Task-T + Negotiation-T）与标准 A2A（普通消息 +
  `TASK_STATE_INPUT_REQUIRED` 续答）；
- `auto`、`confirm`、`manual` 三种决策模式；
- webhook 或 SSE 传输，同步观察窗口结束后继续跟踪长任务；
- `/tester` 的目录驱动验收批次、只读的 `/status` 页面，以及可在抽屉里新标签打开、
  也可按 run ID 直接拼 URL 的 `/runs/{runId}` 详情页；
- 用于进场前演练的本地参考 RAN 服务端。

不支持：

- 产品内的 offline / scripted 决策模式；测试替身只存在于 `tests/support/`；
- 已退役的入站 gateway、OSS 代理跳、MIE 审批 mock 与 run 控制台；
- 打包、升级、备份或权限模型。

## 2. 架构与主链路

```mermaid
flowchart LR
    engineer(["工程师"])

    subgraph ui["OSS Agent"]
        presentation["Presentation"]
        tester["/tester"]
        status["/status（只读）"]
        runtime["OSS Agent 运行时<br/>RunManager · client flow<br/>决策模型 · EMS transport"]
        store[("client-state.sqlite3<br/>wire.jsonl")]
        presentation --> runtime
        tester --> runtime
        status -.->|读取| store
        runtime --> store
    end

    ems["RAN Agent<br/>A2A-T / 标准 A2A"]
    ref["Mock RAN Agent<br/>:8000（可选）"]

    engineer --> presentation
    runtime -->|"Task-T + Negotiation-T<br/>或消息 + INPUT_REQUIRED"| ems
    runtime -->|"相同协议，仅进场前自测"| ref
    ems -.->|"按 taskId / contextId 推送 webhook"| runtime
```

一次 run 依次执行：

1. **请求读取**（可选，`A2AT_SAMPLE_INTENT_MODE=processed`）：ADK 步骤把原文读成业务字段，
   仅用于展示与 approval 1，绝不提供 Task-T 业务值。默认 `raw` 模式跳过该步骤，标准 A2A
   链路也不构建它。
2. **Task-T 生成**：SDK slot 抽取只以运维原文为输入。`slot.*` 失败会在 Task-T 存在之前拦截；
   生成成功的 Task-T 只记录为本地通过证据，不再做第二次内容校验。
3. **决策**：对每个入站提案，决策模型返回 `accept`、`counter`、`reject` 或 `abort` 及填充值。
   `confirm` 模式下模型只给建议，发送的是工程师提交的决策；`manual` 模式由运维输入决策。
4. **协议执行**：确定性代码写入 performative、回显服务端的轮次、发送消息并处理终态。A2A-T
   没有 counter performative：样例层的 counter 在 target/feasibility 下渲染为 Accept，
   在 information 下渲染为 Reject。
5. **跟踪**：run 跟踪 Task 到终态；开启长任务跟踪后，同步窗口结束仍继续轮询，UI 重启后也
   从客户端存储恢复。

## 3. 目录结构

| 路径 | 职责 |
|---|---|
| `ossagent/composition.py` | 组合根；把业务目录与决策子系统绑定到运行时 |
| `ossagent/understanding/` | ADK 请求读取；仅展示与 approval 1 |
| `ossagent/decision/` | 决策模型、`principles.yaml`、客户端策略与 grounding 守卫、pure A2A 策略 |
| `ossagent/runtime/` | 确定性运行时：client flow、EMS client 与 transport、`RunManager`、SQLite store、指标；`assembly/` 是其 SDK/配置装配辅助 |
| `ossagent/business/` | 演示场景、区域目录、服务区域、`RunSpec` |
| `web/` | Web 呈现、run API、wire/trace API、`/status` |
| `testing/tester/` | `/tester` 控制台：批次、阶段判定、xlsx 报告 |
| `testing/corpus/` | 100 个手工维护的 YAML 用例及其契约模块 |
| `testing/mock_ran_agent/` | 本地参考 RAN 服务端：A2A-T + 标准 A2A，确定性协商 |
| `protocol/` | 仅共享 A2A/A2A-T 词汇：消息、协商类型、目标语法 |
| `shared/` | 配置、trace、webhook 接收端、模型工厂、Prometheus 指标 |
| `langfuse_export/` | 仅供 tester 报告使用的 Langfuse 指标客户端 |
| `run_demo.py` | Web UI 与参考服务端的启动器 |

`protocol/` 不依赖运行时；运行时不在模块导入时加载业务资产；
`ossagent/composition.py` 是唯一的装配点。

`testing/` 是随产品运行的演示代码，不是 pytest 测试：`testing/tester` 提供 `/tester`，
`testing/corpus` 保存验收用例，`testing/mock_ran_agent` 是本地参考服务端。pytest 测试与
test-only double 位于 `tests/` 和 `tests/support/`。

## 4. 快速开始

本目录是独立项目根，依赖声明在 `pyproject.toml`，不使用仓库根的虚拟环境。需要 Python 3.12+。
复制 `env.example` 为 `.env` 并填写：

- `ADK_MODEL_*`（必填；样例只支持 live 模型），以及需要单独配置的 `A2AT_LLM_*`（SDK 结构化调用）；
- `A2AT_SAMPLE_EMS_*`（A2A 地址、token 接口、用户名/密码、服务区域）；
- 网管经 NAT 或代理访问本机时，填写 `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`。

**uv**

```bash
uv sync
uv run run_demo.py --ems --ui --protocol both      # 对接厂商网管
uv run run_demo.py --ui                            # 本地参考服务端 + UI
uv run run_demo.py --stop                          # 只停本实例启动的进程
uv run run_demo.py --stop --reclaim-port            # 另回收本实例遗留的 UI
```

**pip**

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
source .venv/bin/activate     # Linux/macOS
pip install -e ".[dev]"
python run_demo.py --ems --ui --protocol both      # 参数与上面的 uv 命令相同
```

SDK 依赖是上游 `dev` 分支的 `a2a-t-sdk`。如果要用当前工作树的 SDK 联调，uv 用户取消
`pyproject.toml` 中 `[tool.uv.sources]` 的注释；pip 用户先执行 `pip install -e /path/to/a2a-t-sdk-python`，再执行
`pip install -e ".[dev]"`。

打开 `http://127.0.0.1:8080/`，选择协议、输入请求，在 `runs/<runId>/wire.jsonl` 或 UI 时间线
查看证据。`--ems` 强制 webhook 传输。交付的 `env.example` 设置了
`A2AT_SAMPLE_LONG_TASK_TRACKING=1`，而代码默认为关闭，真机运行请保持开启。

### 配置

优先级：**CLI 参数 > shell 环境 > 每 run `.env`（`RUN_DIR/.env`）> 源 `.env` > 默认值**。
`run_demo.py` 写每 run `.env`，并用它启动 `web.serve`。

`RUN_DIR`（默认 `%TEMP%/a2at-ran-energy-saving-adk`）放 `pids.json`、进程日志与每 run `.env`。
`RUNS_DIR`（默认 `runs/`）放 SQLite store、transcript、指标以及每个 run 的 wire 目录。

| 键组 | 作用 |
|---|---|
| `ADK_MODEL_*` / `A2AT_LLM_*` | ADK 回合与 SDK 结构化调用的模型端点；`A2AT_LLM_*` 留空时从 `ADK_MODEL_*` 派生 |
| `A2AT_SAMPLE_EMS_*` | 厂商 A2A 地址、token 接口、凭据、TLS 校验、区域、wire 日志 |
| `A2AT_SAMPLE_WEBHOOK_*` | 回调接收端绑定地址、公网 URL、token、空闲超时 |
| `A2AT_SAMPLE_TRANSPORT` | 本地运行用 `sse`，真机网管用 `webhook` |
| `A2AT_SAMPLE_LONG_TASK_TRACKING`、`A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS` | 继续跟踪远端 Task；后台轮询间隔（120 s） |
| `A2AT_SAMPLE_AUTH_TOKEN` / `A2AT_SAMPLE_SERVER_AUTH_TOKEN` | UI 与本地服务端的可选 bearer token；UI token 默认留空，仅在暴露到 loopback 之外时需要 |
| `A2AT_SAMPLE_TRACE_SOURCE`、`A2AT_SAMPLE_TRACE_SPAN_LEVEL` | 仅样例 trace 或 `both`（增加 SDK span）；Langfuse 导出级别 |

`A2AT_SAMPLE_AUTH_TOKEN` 留空时 UI API 开放，但仅在绑定 loopback 时成立；`--ui-host` 绑到
非 loopback 仍需要 token 或 `--allow-insecure-bind`。

webhook 地址与端口、公网 URL、token、UI 端口与每 run trace 目录都归使用它们的进程所有。
不要在共享 shell 中 export 这些键：进程环境会覆盖每 run `.env`。详见
`docs/EMS-INTEGRATION-zh.md` 第 2 节。

## 5. 测试

```bash
uv run pytest tests -q
uv run ruff check ossagent testing web protocol shared tests run_demo.py
```

使用已激活的 pip 虚拟环境时，对应命令为 `python -m pytest tests -q` 与
`ruff check ossagent testing web protocol shared tests run_demo.py`。

单元测试用 `tests/support/` 下的 test-only double 替换 ADK 模型与 SDK 结构化调用；集成与验收
使用配置的 live 端点。样例不在 CI 中运行，本地全量套件是唯一自动化门禁。

## 6. 常见修改点与排障

| 需求 | 修改位置 |
|---|---|
| 新增或修改演示场景 | `ossagent/business/scenario.py` 及其 `RunSpec` 期望 |
| 调整协商规则 | `ossagent/decision/principles.yaml`（同步升版本）与 `decision/prompts/` |
| 新增验收用例 | `testing/corpus/cases/`；遵守 `testing/corpus/README.md` 的文件名契约 |
| 调整厂商报文或传输 | `ossagent/runtime/flow/`、`ossagent/runtime/ems_client.py`、`ossagent/runtime/transport/` |
| 新增配置键 | `shared/config.py`、`env.example`、`run_demo.py` 及配置测试 |

| 症状 | 先查 |
|---|---|
| 发送前被拦截 | run 证据中的 `slot.*` 错误码；运维原文与模型端点 |
| 任务一直不结束 | 长任务开关、`A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`、`wire.jsonl` 中的入站记录 |
| 推送没有归属 | `taskId` / `contextId` 绑定；带未知身份的推送不会投给“唯一的 run” |
| UI 重启后 run 丢失 | 启动时是否执行 `RunManager.recover_runs()`；查看 `runs/client-state.sqlite3` |
| 端点不对 | 启动日志 `agent discovered` 与配置的 A2A 地址是否一致 |

## 7. 文档

| 文档 | 内容 |
|---|---|
| [`docs/GLOSSARY.md`](docs/GLOSSARY.md) | 中英对照词汇表：角色、协议、运行时、tester 与 RAN 节能术语 |
| [`docs/TECHNICAL-zh.md`](docs/TECHNICAL-zh.md) | 进程拓扑、run 流水线、决策职责、持久化、故障处理 |
| [`docs/EMS-INTEGRATION-zh.md`](docs/EMS-INTEGRATION-zh.md) | 客户网管对接、`.env`、接口白名单、现场故障 |
| [`docs/TESTER-ARCHITECTURE-zh.md`](docs/TESTER-ARCHITECTURE-zh.md) | `/tester` 批次、语料、报告工作表 |
| [`docs/TRACE-METRICS-zh.md`](docs/TRACE-METRICS-zh.md) | wire 证据、span、指标与 Langfuse |
| [`docs/adk-usage-assessment-capabilities-scenarios-and-selection-zh.md`](docs/adk-usage-assessment-capabilities-scenarios-and-selection-zh.md) | ADK 能力评估与编排取舍 |

每份文档都有对应的英文版本（去掉 `-zh`）。
