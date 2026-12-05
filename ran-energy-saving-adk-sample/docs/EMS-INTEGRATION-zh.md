# 对接真实网管环境指南

本指南面向拿到样例源码、需要对接客户真机网管的工程师：需要向客户索取什么、如何填写 `.env`、
客户端会调用哪些接口，以及对接中最常见的阻塞点。示例值用 `<...>` 占位，禁止把真实凭据写进
文档或提交。

## 1. 开始前向客户索取的信息

| # | 信息 | 用途 | 配置键 |
|---|---|---|---|
| 1 | 网管北向地址与**完整 A2A 地址**（例如 `/a2a/json`） | 所有调用的目标 | `A2AT_SAMPLE_EMS_A2A_BASE` |
| 2 | **完整会话 token 地址** | 获取 bearer token | `A2AT_SAMPLE_EMS_TOKEN_URL` |
| 3 | 北向用户名与密码 | 换取 token | `A2AT_SAMPLE_EMS_TOKEN_USER` / `_VALUE` |
| 4 | **客户网络可达的回调地址** | 网管异步推送 Task 状态 | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL` |
| 5 | 服务区域名 | 区域画像与 Modify 基线 | `A2AT_SAMPLE_EMS_REGION` |
| 6 | 证书是否自签 | 决定是否关闭 TLS 校验 | `A2AT_SAMPLE_EMS_VERIFY_TLS` |
| 7 | 支持的协议：A2A-T 或标准 A2A | 决定 `--protocol` | CLI 参数 |
| 8 | 网管是否按 `messageId` 去重 | 冲突后重试是否安全 | 对接确认项 |

> 第 1、2 项是最常见的错误来源。很多部署把 A2A 与会话接口放在**不同端口**（现场例子：
> `31127` 用于 A2A，`27417` 用于会话）。请客户给完整 URL，不要自行拼接。

### 1.1 先验证 token

```bash
curl -sk -X PUT '<A2AT_SAMPLE_EMS_TOKEN_URL>' \
  -H 'Content-Type: application/json' \
  -d '{"grantType":"password","userName":"<user>","value":"<password>"}'
```

- 成功：HTTP 200，返回 `accessSession` 与 `expires`（秒，常见 1800）。
- 失败：`{"exceptionId":"user.login.user_or_value_invalid",...}` 表示用户名/密码错误或账号
  被锁。这是凭据问题，不是代码问题。

### 1.2 再验证 A2A 接口

```bash
curl -sk '<A2AT_SAMPLE_EMS_A2A_BASE>/tasks' \
  -H "Authorization: Bearer <accessSession>" -H 'Accept: application/json'
```

能返回任务列表说明 A2A 地址可用。这样可以在起 run 之前把“地址不对”和“业务错误”分开。

### 1.3 请求文本要与客户现网一致

用例集与演示场景带有示例网元名和占位区域（例如 `BTS59005G101_246_11_8`、
`NRDT_Peru_102_63_21_15`、`LTE_81255_Lampsite`、`LTE_RF_1039`、`A2ATestRegion`）。网管会拒绝
未知站点，只有其服务的站点才会发生协商。请替换：

- `testing/corpus/cases/*.yaml`：`user_input`、期望 intent、`task_t` 与记录的协商轮次；
- `ossagent/business/scenario.py`：演示请求与 Task-T 的 feasibility context；
- 任何断言同样文本的本地测试夹具。

样例没有 EMS 站点清单配置：已退役的 `A2AT_SAMPLE_EMS_SITES` 会被忽略，站点名属于请求内容。
`A2AT_SAMPLE_EMS_REGION` 设置 `--ems` 模式下区域画像与 Modify 基线所用的服务区域，需与用例
文本一起更新。

## 2. `.env` 配置

真机尝试前先干净重启：`python run_demo.py --stop`，再按目标模式启动。不要复用按其他配置启动
过的进程。

### 2.1 网管连接

```dotenv
A2AT_SAMPLE_EMS_A2A_BASE=https://<ems-host>:31127/a2a/json
A2AT_SAMPLE_EMS_TOKEN_URL=https://<ems-host>:27417/rest/plat/smapp/v1/sessions
A2AT_SAMPLE_EMS_TOKEN_USER=<northbound-user>
A2AT_SAMPLE_EMS_TOKEN_VALUE=<password>
A2AT_SAMPLE_EMS_VERIFY_TLS=false
A2AT_SAMPLE_EMS_REGION=<served-region>
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

前四项必填。缺失时，加载配置阶段报 `EMS discovery requires ...`，客户端构建 EMS 设置时
报 `EmsConfigError: EMS configuration is missing ...`。A2A 地址末尾的斜杠会被去掉。

### 2.2 回调接收端

真机网管不会在 HTTP 响应里返回最终结果，而是向 webhook 推送状态。

```dotenv
A2AT_SAMPLE_WEBHOOK_HOST=127.0.0.1
A2AT_SAMPLE_WEBHOOK_PORT=9000
A2AT_SAMPLE_WEBHOOK_PUBLIC_URL=https://<your-host>:9000/webhook
A2AT_SAMPLE_WEBHOOK_TOKEN=<callback-token>
A2AT_SAMPLE_WEBHOOK_IDLE_TIMEOUT=120
```

`PUBLIC_URL` 为空时使用绑定地址。客户网络到不了该地址时，所有推送都会丢失，表现为任务一直
不结束。若本机没有公网地址，请客户提供反向代理、端口映射或由客户侧转发回调。

`WEBHOOK_HOST`、`WEBHOOK_PORT`、`PUBLIC_URL`、`WEBHOOK_TOKEN` 归 Web UI 进程所有。它们会写入
每 run `.env`，但 shell export 会覆盖该文件；不要在共享 shell 中 export 这些键。

### 2.3 传输与长任务

```dotenv
# sse 只用于本地运行；真实网管必须 webhook。
A2AT_SAMPLE_TRANSPORT=webhook

A2AT_SAMPLE_LONG_TASK_TRACKING=1
A2AT_SAMPLE_TASK_POLL_INTERVAL_SECONDS=120
A2AT_SAMPLE_EMS_POLL_AFTER_SECONDS=120
A2AT_SAMPLE_EMS_STATE_POLL_SECONDS=15
```

长任务跟踪在代码中默认关闭，交付模板设为 `1`。未开启时，观察窗口结束后 run 在流程边界以
`incomplete` 结束。

### 2.4 超时

| 键 | 默认 | 含义 |
|---|---:|---|
| `A2AT_SAMPLE_EMS_REQUEST_TIMEOUT_SECONDS` | 120 | 单次 GET / 轮询 / 取消 / token 调用 |
| `A2AT_SAMPLE_EMS_SEND_TIMEOUT_SECONDS` | 300 | 单次消息发送 |
| `A2AT_SAMPLE_EMS_IDLE_TIMEOUT_SECONDS` | 120 | SSE 流允许的静默时长 |

网管侧模型较慢时（现场观察到单次 70–260 s），相应调大发送与请求预算。

## 3. 接口白名单

| 方法 | 路径 | 用途 |
|---|---|---|
| PUT | `<A2AT_SAMPLE_EMS_TOKEN_URL>` | 获取会话 token |
| POST | `<A2A_BASE>/message:send` | 非流式消息发送 |
| POST | `<A2A_BASE>/message:stream` | 流式发送（SSE） |
| GET | `<A2A_BASE>/tasks` | 任务列表 |
| GET | `<A2A_BASE>/tasks/{taskId}` | 读取单个任务 |
| POST | `<A2A_BASE>/tasks/{taskId}:cancel` | 取消任务 |

请求头：`Authorization: Bearer <accessSession>`、`X-Auth-Token`、`A2A-Version: 1.0`、
`Accept: application/json` 或 `text/event-stream`；A2A-T 另带 `A2A-Extensions` 与
`X-A2A-Extensions`；有 trace 时带 `traceparent`。

**出站**：本机 → 网管 A2A 与 token 端口。
**入站**：网管 → `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`。
两个方向都必须放通。

## 4. 最常见的阻塞点

### 4.1 凭据被拒

```text
EmsAuthError: EMS token request returned HTTP 400:
{"exceptionId":"user.login.user_or_value_invalid",...}
```

用户名/密码错误、账号被锁，或对接期间改过密码。请客户确认凭据，客户端无法绕过。token 在过期
前 60 s 刷新，长 run 不会因过期中断。

### 4.2 webhook 只在创建 Task 的消息上注册

客户端只在创建 Task 的消息上注册 `taskPushNotificationConfig`：

- Modify 续用同一个 Task，注册仍然有效；
- 对同一 Task 再次注册，部分网管会返回 "config already exists"；
- 协商答复不会创建 Task，在它上面注册推送配置会被拒绝。

客户网管需支持“创建时注册一次，之后复用”。若其实现要求每条消息都注册，请修改
`ossagent/runtime/transport/webhook.py` 中的注册条件。

### 4.3 带推送配置的 Create 返回 500

```text
HTTP 500 {"error":{"code":500,"status":"INTERNAL","message":"Agent openTaskStream failed"}}
```

这是网管侧任务流故障，不是请求体问题。用一条不带 `configuration` 的裸 Create 验证；返回 200
说明请求形状没问题，网管流处于异常状态。常见原因：陈旧的非终态任务耗尽配额、未释放的 SSE 锁、
服务正在重启。请客户清理任务或重启网管 agent 服务。

### 4.4 `TASK_STREAM_CONFLICT`（409）

网管认为上一条流仍未关闭。客户端重试两次（2 s、4 s），复用同一 `messageId`，因此按
`messageId` 去重的网管不会把答复执行两次。

`Agent SSE lock already held`（HTTP 500）不重试：重试可能把同一答复执行两次。错误会报告给
人工处理。

### 4.5 任务一直不结束

按可能性从高到低检查：

1. **客户网络到不了 `WEBHOOK_PUBLIC_URL`** → 推送全部丢失。查看 `wire.jsonl` 中是否存在只有
   出站、没有对应入站的记录。
2. **网管从不推送终态**，只推中间状态 → 对比多次轮询的 `/tasks/{id}` 的 `status.timestamp`。
3. **网管在重放旧状态** → 把 `status.timestamp` 与当前请求时间比较；相差几十分钟说明是重放。

### 4.6 幂等

客户端重试时复用同一 `messageId`。客户网管应按 `messageId` 去重；否则网络抖动后的重试可能把
答复执行两次。对接时请确认。

## 5. 排查手段

### 5.1 原始报文日志

```dotenv
A2AT_SAMPLE_EMS_WIRE_LOG=1
```

每个 run 会有 `runs/<runId>/wire.jsonl`：一行一个请求/响应，含方法、URL、脱敏后的头和完整
body。进入该日志前被拒的帧在 `wire-error.jsonl`。先看这里。

### 5.2 任务快照

```text
GET <A2AT_SAMPLE_EMS_A2A_BASE>/tasks
```

网管通常只保留最近 50 个任务。检查非终态任务数量（占用配额）与 `status.timestamp`（是否重放）。

### 5.3 分层定位

```text
1. token 接口通吗？        -> 4.1
2. /tasks 通吗？           -> 1.2 的 curl
3. message:send 通吗？     -> 在 wire.jsonl 里配对出站/入站记录
4. webhook 到了吗？        -> 网管侧回调日志 + 本地 wire.jsonl
5. 任务状态推进吗？        -> /tasks/{id} 的 status.timestamp
```

### 5.4 症状速查

| 症状 | 检查 |
|---|---|
| 网管推送一直不到 | `WEBHOOK_PUBLIC_URL`、防火墙/NAT、接收端口 |
| run 早于网管 Task 结束 | 长任务开关与轮询预算 |
| Task-T 被 slot 抽取拦截 | 运维原文、`slot.*` 错误码、模型端点 |
| 任务卡在 `SUBMITTED` | 网管推送/订阅；`wire.jsonl` 是否收到推送 |
| 后续消息返回 409 | 网管流仍占用；客户端已重试两次 |

### 5.5 需要收集的证据

- `RUN_DIR/.env`、`RUN_DIR/pids.json` 与进程日志；
- `runs/<runId>/wire.jsonl`（逐帧、原样）与 `wire-error.jsonl`；
- 使用参考服务端时的 `runs/<runId>/server-trace.jsonl`；
- run id、实例/端口/模型、运维原文与实际观察到的 Task-T。

## 6. Run 与 Task 状态

```mermaid
stateDiagram-v2
    [*] --> Intake
    Intake --> Blocked: slot.* 失败
    Intake --> TaskTReady: Task-T 生成
    TaskTReady --> Dispatched
    Dispatched --> Waiting: SUBMITTED
    Waiting --> Working: WORKING
    Working --> Negotiating: INPUT_REQUIRED / propose
    Negotiating --> Negotiating: 下一轮
    Negotiating --> Working: accept
    Negotiating --> Terminal: reject / abort / 预算耗尽
    Waiting --> Terminal: FAILED / CANCELED
    Working --> Terminal: COMPLETED / FAILED / CANCELED
    Terminal --> Report
    Report --> [*]
    Blocked --> [*]
```

run 生命周期与 HTTP/SSE 观察窗口分离。长任务跟踪让 `Waiting`/`Working` 在同步窗口结束后继续
存活；只有下游终态、显式取消或运维停止才结束 run。

## 7. 一页速查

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

启动后确认日志地址：

```text
agent discovered: url=https://<ems-host>:31127/a2a/json discovery=ems
EMS webhook mode: push_url=https://<your-host>:9000/webhook run=<runId>
EMS session token acquired (ttl=...)
```

- `push_url` 必须是配置的公网地址，不是 `127.0.0.1`；
- `agent discovered` 必须是客户地址，不是参考服务端。

地址缺失或错误时，先修配置，再排查其他问题。

## 8. 规则

- 运维原文是 Task-T 的唯一输入；客户端不得“修正”它。
- approval 1 之外的审批属于厂商网管。
- trace、Langfuse、指标失败都是 best effort，不改变协议结果。
