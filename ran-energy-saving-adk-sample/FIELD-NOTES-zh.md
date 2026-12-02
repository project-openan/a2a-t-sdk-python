# 现场笔记 —— 真机网管集成

交付 live 剖面的现场操作说明。此前关于 offline/scripted、OSS 代理、MIE 审批和观测控制台的
演示期笔记不再适用。

## 第一次运行前

1. 复制 `env.example` 为 `.env`：填写模型端点、`A2AT_SAMPLE_NMS_*` 与回调公网 URL。
2. 保持 `A2AT_SAMPLE_LONG_TASK_TRACKING=1`；真机 Task 经常超过同步观察窗口。
3. 干净重启：先 `python run_demo.py --stop`，再按目标模式启动。不要复用另一套配置启动的进程。

## 需要收集的证据

- `RUN_DIR/.env`、`RUN_DIR/pids.json` 与各进程日志；
- `runs/<runId>/wire.jsonl`（逐帧原始 A2A 报文）；
- 使用本地参考服务端时的 `runs/<runId>/server-trace.jsonl`；
- run id、实例/端口/模型、运维原文与观察到的 Task-T。

## 常见症状

| 症状 | 排查 |
|---|---|
| 收不到网管推送 | `A2AT_SAMPLE_WEBHOOK_PUBLIC_URL`、防火墙/NAT、接收端口 |
| run 在网管 Task 之前结束 | 长任务跟踪与轮询配额 |
| Task-T 抽取被拦截 | 运维原文、`slot.*` 错误码、模型端点 |
| Task 停在 `SUBMITTED` | 厂商状态推送/订阅；wire 日志确认是否收到推送 |

## Run 与 Task 状态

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

## 规则

- 运维原文是 Task-T 的唯一输入，客户端不得“修正”它。
- approval 1 之外的审批属于厂商网管。
- trace/Langfuse/metrics 失败是 best effort，不改变协议结果。
