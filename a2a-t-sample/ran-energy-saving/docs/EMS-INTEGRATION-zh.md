# RAN 节能 Sample 对接真实网管环境指南

本文面向拿到 sample 代码后要在客户现网网管（EMS）上跑通的工程师，说明：**需要向客户索要
什么、`.env` 怎么填、每一项为什么需要、以及对接时最容易卡住的坑**。

示例值一律用 `<...>` 占位；本机的真实凭据不要写进任何文档或提交。

## 1. 开始前向客户索取的信息

按顺序要，缺任何一项都跑不起来。

| # | 信息 | 为什么要 | 用来填哪个键 |
|---|---|---|---|
| 1 | EMS 北向地址（IP/域名） | 所有调用都指向它 | 见 #2 #3 |
| 2 | **A2A 接口路径**（形如 `/a2a/json`） | 发消息的入口 | `A2AT_SAMPLE_EMS_A2A_BASE` |
| 3 | **会话 token 接口 URL** | 拿鉴权 token | `A2AT_SAMPLE_EMS_TOKEN_URL` |
| 4 | **北向账号 + 密码** | 换取 token | `A2AT_SAMPLE_EMS_TOKEN_USER` / `_VALUE` |
| 5 | **回调可达地址**（客户网络能访问到本机） | 网管异步推送 Task 状态 | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` |
| 6 | **区域名** | 请求体里的区域标识 | `A2AT_SAMPLE_EMS_REGION` |
| 7 | 证书是否自签 | 决定要不要关 TLS 校验 | `A2AT_SAMPLE_EMS_VERIFY_TLS` |
| 8 | 网管支持的协议：A2A-T 还是标准 A2A | 决定 `--protocol` | 命令行参数 |

> **#2、#3 是最容易要错的两项。** 很多网管把 A2A 接口和鉴权接口放在**不同端口**上
> （现场常见：A2A 在 `31127`，会话在 `27417`）。务必让客户直接给出**完整 URL**，不要自己拼。

### 1.1 先验证 token 能拿到

先单独验证 token，再去折腾 A2A 接口：

```bash
# 把 <...> 换成客户给的值后执行
curl -sk -X PUT '<A2AT_SAMPLE_EMS_TOKEN_URL>' \
  -H 'Content-Type: application/json' \
  -d '{"grantType":"password","userName":"<user>","value":"<password>"}'
```

- **成功**：返回 JSON 里有 `accessSession` 和 `expires`（秒，常见 1800）。
- **失败**：返回 `{"exceptionId":"user.login.user_or_value_invalid",...}` —— 账号或密码错，
  或账号被锁。**这是凭据问题，不是代码问题**，不要在 sample 侧排查。

### 1.2 再验证 A2A 接口

拿到 `accessSession` 后，用它验证 A2A 接口：

```bash
curl -sk '<A2AT_SAMPLE_EMS_A2A_BASE>/tasks' \
  -H "Authorization: Bearer <accessSession>" -H 'Accept: application/json'
```

返回任务列表说明 A2A 接口通。这一步能提前区分“A2A 地址错”和“业务报错”。

### 1.3 用例数据要与客户现网一致

tester 语料和 presentation 场景自带一组示例网元（NE）和占位区域，例如
`BTS59005G101_246_11_8`、`NRDT_Peru_102_63_21_15`、`LTE_81255_Lampsite`、`LTE_RF_1039` 和
`A2ATestRegion`。第一次对接前要换成客户网管实际服务的网元和区域：网管会拒绝不认识的站点，
协商也只会在真实存在的站点上发生。

- `testing/corpus/cases/*.yaml`：`user_input`、期望意图（`Scenario-based energy saving`）、
  `task_t` 和协商轮次里都带这些名字；
- `ossagent/business/scenario.py`：presentation 场景的默认请求和 `siteList`；
- 本地 `tests/` 里断言同一段文本的夹具要随用例一起改。

网元名和区域名只是请求内容，不改变 A2A-T 协议。`A2AT_SAMPLE_EMS_REGION` 是 `--ems` 模式下
本地参考服务端对外声明的区域；用例请求文本里的区域是另一处，两处都要与现网一致。

## 2. `.env` 配置清单

真机尝试前先干净重启：执行 `python run_demo.py --stop`，再按目标模式启动。不要复用另一套
配置启动的进程。

### 2.1 网管连接（必填）

```dotenv
# A2A 接口完整地址，以 /a2a/json 结尾（末尾斜杠会被自动去掉）
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json

# 会话 token 接口
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions

# 北向账号
A2AT_SAMPLE_EMS_TOKEN_USER=<northbound-user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>

# 自签证书环境设为 false；正式证书环境请改 true
A2AT_SAMPLE_EMS_VERIFY_TLS=false

# 网管服务的区域（--ems 模式下会覆盖场景默认值）
A2AT_SAMPLE_EMS_REGION=<served-region>

# 打开原始报文日志，对接问题必开
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

**四个必填项**（`A2A_BASE`、`TOKEN_URL`、`TOKEN_USER`、`TOKEN_VALUE`）缺任何一个，启动时直接报：

```text
EmsConfigError: EMS configuration is missing A2AT_SAMPLE_EMS_xxx, ...
```

### 2.2 回调接收端（必填）

真实网管**不会在 HTTP 响应里返回最终结果**，而是通过 webhook 异步推送。所以本地必须有一个
客户网络能访问到的回调地址。

```dotenv
# 本地监听（默认只绑 127.0.0.1）
A2AT_SAMPLE_WEBHOOK_HOST=127.0.0.1
A2AT_SAMPLE_WEBHOOK_PORT=9000

# 关键：客户网络能访问到的公网/内网地址。没填就用绑定地址，
# 客户网络到不了的话，网管的推送全部丢失，表现为「任务一直不结束」。
A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook

# 回调鉴权（网管推送时带上，sample 侧校验）
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>
A2AT_SAMPLE_WEBHOOK_IDLE_TIMEOUT=120
```

> 如果本机没有公网地址，需要客户提供**反向代理 / 端口映射**，或让客户侧把回调转发过来。

### 2.3 传输方式

```dotenv
# sse 只用于本地 demo。真实网管必须 webhook。
A2AT_SAMPLE_TRANSPORT=webhook
```

### 2.4 长任务跟踪

真实节能任务跑得久，观测窗口结束后还要继续跟踪远端任务：

```dotenv
A2AT_SAMPLE_LONG_TASK_TRACKING=1
A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS=120
A2AT_SAMPLE_EMS_POLL_AFTER_SECONDS=120
A2AT_SAMPLE_EMS_STATE_POLL_SECONDS=15
```

### 2.5 超时（一般不用改，网管慢的时候要调）

| 配置 | 默认 | 含义 |
|---|---|---|
| `A2AT_SAMPLE_EMS_REQUEST_TIMEOUT_SECONDS` | 120 | 单次 GET/轮询/cancel/token 的预算 |
| `A2AT_SAMPLE_EMS_SEND_TIMEOUT_SECONDS` | 300 | 发消息的预算 |
| `A2AT_SAMPLE_EMS_IDLE_TIMEOUT_SECONDS` | 120 | SSE 流多久没数据就放弃 |

> 网管侧 LLM 推理慢时（见过单次 70–260 秒），`SEND_TIMEOUT` 和 `REQUEST_TIMEOUT` 要相应放大。

## 3. 网管接口清单（放通白名单）

sample 对网管只调这些接口，客户可以用它做**白名单/放通配置**：

| 方法 | 路径（相对 `A2AT_SAMPLE_EMS_A2A_BASE`） | 用途 |
|---|---|---|
| PUT | `<A2AT_SAMPLE_EMS_TOKEN_URL>`（独立 URL） | 换 token |
| POST | `/message:send` | 发消息（Create / Modify / 协商应答） |
| GET | `/tasks` | 列出任务（观测窗口内看进度） |
| GET | `/tasks/{taskId}` | 查单个任务状态 |
| POST | `/tasks/{taskId}:cancel` | 取消任务 |

请求头：`Authorization: Bearer <accessSession>`、`Accept: application/json`，
A2A-T 模式下还会带 `A2A-Extensions`。

**出站方向**：本机 → 网管 `A2A_BASE` 端口与 `TOKEN_URL` 端口。
**入站方向**：网管 → 本机 `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`。

两端都要放通，只放通出站是不够的。

## 4. 对接时最容易卡住的坑

以下都是实际对接中踩过的，按出现频率排序。

### 4.1 token 接口通了，但账号被拒

```text
EmsAuthError: EMS token request returned HTTP 400:
{"exceptionId":"user.login.user_or_value_invalid",...}
```

**原因**：账号/密码错、账号被锁、或密码在对接期间被改。
**处理**：找客户确认凭据。**sample 侧无法绕过**——不要花时间检查代码。
sample 会提前 60 秒刷新 token，长时间运行不会因为 token 过期中断。

### 4.2 webhook 只在创建 Task 的消息上注册

sample 只在**创建 Task 的那条消息**上注册 `taskPushNotificationConfig`。原因：

- Modify 继续的是已有 Task，注册仍然有效；
- 对同一 Task 二次注册，网管会返回 `"config already exists"` 并拒绝；
- 协商应答不创建 Task，网管会直接拒绝带推送配置的请求。

所以客户网管必须支持**「创建时注册一次，后续沿用」**的语义。如果客户的实现是每条消息都要
注册，需要在 sample 侧改 `EmsClient.send` 的注册条件。

### 4.3 带推送配置的 Create 返回 500 `Agent openTaskStream failed`

```text
HTTP 500 {"error":{"code":500,"status":"INTERNAL","message":"Agent openTaskStream failed"}}
```

这是**网管侧任务流异常**，不是请求体问题。验证方法：发一条**不带** `configuration` 的裸
Create，如果返回 200，说明请求格式没问题，是网管的 stream 处于异常态。

网管侧常见诱因：残留的非终态任务占满配额、SSE 锁未释放、服务重启中。
**处理**：让客户清理其侧的非终态任务或重启网管 agent 服务。

### 4.4 `TASK_STREAM_CONFLICT`（409）

网管认为上一条流还开着。sample 对这类错误**退避重试两次**（2s、4s），重试用同一个
`messageId`，所以网管若按 messageId 去重不会重复执行。

但 sample **不会**重试另一种 `Agent SSE lock already held`（HTTP 500）——那种情况下重试
可能导致答案被应用两次，宁可报错让人工确认。

### 4.5 任务一直不结束

三个常见原因，按可能性排序：

1. **`WEBHOOK_PUBLIC_URL` 客户网络到不了** → 推送全丢。检查 `runs/<runId>/wire.jsonl`
   的出站记录有没有对应入站。
2. **网管没推送最终状态**，只推了 `INPUT_REQUIRED` 之类的中间态 → 检查 `/tasks/{id}`
   的 `status.timestamp` 是不是很久没动。
3. **网管在重放旧状态** → 对比响应里的 `status.timestamp` 和本次请求时间，差十几分钟就是重放，
   不是本次任务的结果。

### 4.6 幂等：重试会不会把答案应用两次

- sample 重试时复用同一个 `messageId`；
- 客户网管**应当按 messageId 去重**，否则网络抖动下的重试可能重复执行。

对接时要向客户确认这一点。

## 5. 排查手段

### 5.1 打开原始报文日志

```dotenv
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

每个 run 目录下会有 `runs/<runId>/wire.jsonl`，一行一个请求/响应，包含方法、URL、
（脱敏后的）请求头和完整 body。对接问题**先看这个**。

### 5.2 任务池快照

```text
GET <A2AT_SAMPLE_EMS_A2A_BASE>/tasks
```

网管通常只保留最近 50 条。看两件事：

- **非终态任务数量**：`TASK_STATE_WORKING` / `SUBMITTED` / `INPUT_REQUIRED` 堆多了会占配额；
- **`status.timestamp`**：判断是不是重放了旧状态。

### 5.3 分层定位

对接不通时按这个顺序切，能最快定位到哪一层：

```text
1. token 接口通不通       → 4.1
2. A2A /tasks 通不通      → 1.2 的 curl
3. message:send 通不通    → wire.jsonl 的 out/in 配对
4. webhook 收不收得到     → 网管侧回调日志 + 本地 wire.jsonl
5. 任务状态推不推进       → /tasks/{id} 的 timestamp
```

### 5.4 症状速查

| 症状 | 排查 |
|---|---|
| 收不到网管推送 | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`、防火墙/NAT、接收端口 |
| run 在网管 Task 之前结束 | 长任务跟踪与轮询配额 |
| Task-T 抽取被拦截 | 运维原文、`slot.*` 错误码、模型端点 |
| Task 停在 `SUBMITTED` | 厂商状态推送/订阅；wire 日志确认是否收到推送 |

### 5.5 需要收集的证据

- `RUN_DIR/.env`、`RUN_DIR/pids.json` 与各进程日志；
- `runs/<runId>/wire.jsonl`（逐帧原始 A2A 报文）；
- 使用本地参考服务端时的 `runs/<runId>/server-trace.jsonl`；
- run id、实例/端口/模型、运维原文与观察到的 Task-T。

## 6. Run 与 Task 状态

```mermaid
stateDiagram-v2
    [*] --> Intake
    Intake --> Blocked: slot.* 失败
    Intake --> TaskTReady: Task-T 生成
    TaskTReady --> Dispatched
    Dispatched --> Waiting: SUBMITTED
    Waiting --> Working: WORKING
    Working --> Negotiating: INPUT_REQUIRED / Negotiation-T propose
    Negotiating --> Negotiating: 下一轮
    Negotiating --> Working: accept
    Negotiating --> Terminal: reject / abort / 轮次预算耗尽
    Waiting --> Terminal: FAILED / CANCELED
    Working --> Terminal: COMPLETED / FAILED / CANCELED
    Terminal --> Report
    Report --> [*]
    Blocked --> [*]
```

run 生命周期不等于 HTTP/SSE 观察窗口。长任务跟踪让 `Waiting`/`Working` 在同步窗口结束后继续
存活；只有下游终态、显式取消或运维停止才结束 run。

## 7. 一页速查

```dotenv
# 连接
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions
A2AT_SAMPLE_EMS_TOKEN_USER=<user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>
A2AT_SAMPLE_EMS_VERIFY_TLS=false
A2AT_SAMPLE_EMS_REGION=<region>
A2AT_SAMPLE_EMS_WIRE_LOG=1

# 回调（客户网络必须能访问到）
A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>

# 传输
A2AT_SAMPLE_TRANSPORT=webhook
A2AT_SAMPLE_LONG_TASK_TRACKING=1
```

启动后确认日志里的地址与服务端一致：

```text
agent discovered: url=https://<ems-host>:31127/a2a/json discovery=ems
EMS webhook mode: push_url=https://<your-host>:9000/webhook run=<runId>
EMS session token acquired (ttl=...)
```

- `push_url` 必须是你填的 `WEBHOOK_PUBLIC_URL`，不是 `127.0.0.1`；
- `agent discovered` 的 `url` 必须是客户的 A2A 接口，不是本地参考服务端。

任何一项缺失或地址不对，先修配置，不要往下调。

## 8. 规则

- 运维原文是 Task-T 的唯一输入，客户端不得“修正”它。
- approval 1 之外的审批属于厂商网管。
- trace/Langfuse/metrics 失败是 best effort，不改变协议结果。
