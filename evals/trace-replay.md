# 电商 Trace 回放与排障

## 本地演示

从电商项目根目录运行。命令会用临时的业务库和队列库启动本机 HTTP 服务，走完咨询、确认、下单和购买条款查询。打开生成的 `trace-viewer.html` 可选择任务并点开任一 Span。报告按任务记录脱敏输入、首错、事件顺序、父子节点和时延。

```sh
python3 trace_demo.py run --output-dir /tmp/retail-trace-demo
python3 trace_demo.py replay /tmp/retail-trace-demo/trace-report.json --html /tmp/retail-trace-replay.html
python3 -m unittest test_retail_trace test_background_jobs -v
```

`GET /jobs/{id}/trace` 从队列库读取已存在的记录。`POST /jobs/{id}/rerun` 从服务端保存的原始输入新建只读任务，返回新的任务 ID 和 Trace ID。新记录保存 `source_trace_id`。原有下单、退款任务调用重跑会返回 409，提交恢复沿用原请求键。离线 `replay` 命令只读取现有 JSON、重建查看页，可以在服务关闭后执行。

## 用 Trace 排障

| 场景 | 先看哪里 | 如何核验 |
|---|---|---|
| 旧版本确认导致下单失败 | `order.approval_guard` | 批准版本为 2，提交版本为 1，返回 `APPROVAL_MISMATCH`。时间线尚未进入 `sqlite.write_order_ledger`，检查时流水为零。用正确版本确认后，成功下单且只有一条流水 |
| 检索有结果，最终引用为空 | `context.assemble` | `tool.retrieve_evidence` 已召回正确条款，预算 0 使注入条数为 0。首个偏差是 `EVIDENCE_BUDGET_EXHAUSTED`。新 Trace 重跑同一输入仍出现这个偏差 |
| 订单提交成功后进程退出 | `worker.attempt` 与 `sqlite.request_lookup` | 进程退出前订单已提交，首个 worker Span 没有结束时间。重启后同一 Trace 下出现第二次 attempt，`idempotency_hit=true`，取回原回执且流水仍只有一条 |

前两条来自 HTTP 实跑，第三条是实际结束子进程的 SQLite 恢复回归。正常主链的订单提交和售后条款使用同一个脱敏订单引用。回放前后业务库的行数一致，单元测试也确认回读没有修改队列表。

## 记录口径

接单、排队、worker、工具、订单事务通过任务 ID 和父子 Span 关联。Span 进入时先持久化，完成时更新耗时和状态，进程异常结束后能识别未闭合节点。页面按本地实测显示排队、工具、上下文组装和 SQLite 订单事务耗时。工具和上下文耗时包含各自子节点，汇总时不能再把嵌套节点重复相加。本项目保持 Python 离线规则，模型调用为 0。 [OpenTelemetry · Trace](https://opentelemetry.io/docs/concepts/signals/traces/) · [上下文传播](https://opentelemetry.io/docs/concepts/context-propagation/)

Trace 只记录有明确用途的字段。报价原文、金额、问题原文、请求键、批准 ID 和用户标识不进入导出。订单与证据用 SQLite 队列库内的密钥生成稳定引用，导出中只有引用值。该服务保留本地模拟身份，业务库仍保有执行所需的原始资料。 [OpenTelemetry · 敏感数据处理](https://opentelemetry.io/docs/security/handling-sensitive-data/)
