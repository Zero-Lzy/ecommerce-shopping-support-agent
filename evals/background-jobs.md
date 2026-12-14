# 电商后台任务与 SSE 实测

## 运行和恢复怎么衔接

提交接口持久化请求，返回任务 ID。worker 按提交顺序挑选当前额度允许的最早任务。总 worker、每店铺并发、慢报告并发和等待队列容量分别控制。队满返回 `429` 和 `Retry-After`，客户端沿用原请求键退避重投。排队时间从接单算到 worker 开工，执行时间从开工算到终态，端到端时间包括两者。 [Python · 队列](https://docs.python.org/3/library/asyncio-queue.html) · [Azure · 队列削峰](https://learn.microsoft.com/en-us/azure/architecture/patterns/queue-based-load-leveling)

排队任务可以直接取消。运行中的只读任务在等待或分段查询的边界响应取消，执行超时也在这些边界生效。同步查询已开始时，worker 保留额度直到该调用返回。下单和退款进入提交阶段后，取消返回 `TOO_LATE`，终态根据实际回执决定。worker 在订单提交后退出，重启会重投原请求键和原参数，由现有订单执行器验证意图并返回已提交回执。已提交的账务只形成一条流水。 [Python · 取消与超时](https://docs.python.org/3/library/asyncio-task.html#task-cancellation)

任务状态和递增事件序号一起写入独立的 SQLite 队列库。SSE 收到 `Last-Event-ID: 2` 时补发 `seq > 2` 的事件，再推送后续进度。客户端可按任务 ID 和序号去重。关闭连接不会取消后台任务。进程重启时，未完成任务会重新排队，并留下 `RECOVERED` 事件。只读任务从保存的输入重新执行，订单提交靠请求键恢复原回执。 [WHATWG · Last-Event-ID](https://html.spec.whatwg.org/multipage/server-sent-events.html#the-last-event-id-header)

## 本机混跑结果

本次在 macOS ARM64、Python 3.9.6 上测试，共 3 个 worker、每店铺 1 个槽位、慢报告最多 1 个、最多 10 条等待。内容包括选购、条款查询、批量条款报告和已批准的模拟下单。条款路径沿用直接答复。为了稳定复现竞争，慢报告和超时用例有固定模拟等待。10 条任务均达到预期终态，其中成功 7 条、取消 2 条、超时 1 条。

| 时间口径 | 有效样本 | P50 | P95 |
|---|---:|---:|---:|
| 排队 | 9 | 1.01 ms | 534.85 ms |
| 执行 | 9 | 2.69 ms | 511.84 ms |
| 端到端 | 10 | 36.89 ms | 735.29 ms |

排队取消的任务从未开工，因此只计端到端时间。P95 使用最近秩法，在本次小样本中等于最大值。同店下单等了 511.88 ms。另一店铺的说明书查询在 1.89 ms 内完成，先于占用慢任务额度的报告。本次测量用于验证调度和边界行为，线上容量还需在实际负载下测量。

| 验收项目 | 实测证据 |
|---|---|
| 排队和运行中取消 | 排队下单从未开工，无该订单和请求回执。另一项运行中的只读任务收到取消信号并结束 |
| 超时 | 60 ms 额度的任务在等待检查点终止，事件为 `QUEUED → STARTED → TIMED_OUT` |
| SSE 断线续读 | 收到 1、2 后主动断开。任务仍运行时带 `Last-Event-ID: 2` 重连，只收到 3、4、5，与完整流拼接一致 |
| 重投与账务 | 同请求键返回同任务 ID。成功下单对应一条流水。额外回归模拟提交后进程退出，重启取回原回执，仍只有一条流水 |
| 背压 | 单 worker、单等待槽位的独立用例返回 `429`，客户端等待 `Retry-After: 1` 后用原请求键重新提交，返回 `202` |

## 复现

```sh
python3 job_benchmark.py --json > mixed-load-report.json
python3 -m unittest test_background_jobs -v
```

混跑脚本启动临时 loopback HTTP 服务，报告含每条任务的起止时间、状态、原始 SSE、恢复游标和校验结果。游戏视频仍等待自录素材，本次慢任务使用电商报告。

也可单独启动本地服务，在两个终端演示请求与事件流。服务使用 macOS/Linux 的文件锁，每个 SQLite 队列文件由一个服务进程调度。身份请求头用于本地模拟。

```sh
job_dir=$(mktemp -d)
python3 app.py orders --db "$job_dir/orders.sqlite3" seed
python3 job_api.py --orders-db "$job_dir/orders.sqlite3" --queue-db "$job_dir/jobs.sqlite3" --port 8765
```

```sh
curl -sS http://127.0.0.1:8765/jobs -H 'Content-Type: application/json' \
  -d '{"kind":"shopping","case":"SHOP-01","request_key":"demo-shopping","delay_ms":3000}'
```

从接单响应取任务 `id`，填入下面的 `JOB_ID`。SSE 连接断开后可以用第一个命令读完整流，或带最后收到的序号续读。状态查询使用 `GET /jobs/JOB_ID`，取消使用 `POST /jobs/JOB_ID/cancel`。

```sh
curl -NsS http://127.0.0.1:8765/jobs/JOB_ID/events
curl -NsS -H 'Last-Event-ID: 2' http://127.0.0.1:8765/jobs/JOB_ID/events
```
