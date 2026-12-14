# 电商选购与售后 Agent

一个带工具调用和可追溯评测的电商选购助手。它从顾客给出的预算、连壳宽度和磁吸条件出发，先补齐关键信息，再根据商品规格与可售库存给出建议。演示采用本地模拟商品库。

## 现场演示

**[打开电商 Agent 实验台](https://retail-agent-lab-zeno.alluringmile64.chatgpt.site)** · [工程评审与优化记录](evals/engineering-review.md)

用相同预算和尺寸对照“推荐现货”“适配但缺货”和“库存回包错配”，展开每次调用查看参数与观察值。六个示例可直接回放，自定义条件由浏览器内的 Python 实时执行。“固定用例验收”提供九道题各三次的实测断言。

在仓库根目录使用 Python 3.9+。以下命令可离线运行。

| 命令 | 观察结果 |
|---|---|
| `python3 app.py compare` | 回看同一模型接入工具前后的两道原题。加 `--full` 可看回复原文 |
| `python3 app.py demo SHOP-01` | 首轮澄清，次轮查到 A2 适配、99 元、库存 3 件 |
| `python3 app.py demo SHOP-01 --sold-out A2` | 尺寸仍适配，库存返回 `OUT_OF_STOCK`，回复告知缺货 |
| `python3 app.py call search_products '{"budget_cny":100,"width_mm":"82"}'` | 字符串宽度返回 `INVALID_ARGUMENT`，业务执行次数为 0 |
| `python3 app.py call get_stock '{"sku":"X9"}'` | 合法参数执行一次，返回 `NOT_FOUND` |

## 选购运行循环

这条离线路径由 Python 决定下一步。每次收到商品或库存工具的结果，选购流程再请求下一项证据，或直接返回结论。宿主按轮限制工具请求次数，结果带有 `state_trace`、`stop_reason` 和调用 ID。实时模型适配器可用于独立复跑历史用例。[循环实现](agent_loop.py) · [选购流程](product_tools.py)

| 固定输入 | 状态与停止原因 | 验收证据 |
|---|---|---|
| SHOP-01 首轮，只给百元预算 | `WAITING_FOR_USER` · `missing_information` | 追问总宽与磁吸条件，可选列表为空 |
| SHOP-01 次轮，补充 82 mm 且无磁吸环 | `RESUMED` → `COMPLETED` · `recommendation_ready` | 保留百元预算，查到 A2 有货 3 件并推荐 |
| SHOP-02，88 mm 且无磁吸环，预算 100 元 | `COMPLETED` · `no_match` | 商品查询返回 `NOT_FOUND`，库存工具执行零次 |

```sh
python3 app.py recommend --budget 100
python3 app.py demo SHOP-01 --json
python3 app.py demo SHOP-02 --json
python3 app.py recommend --budget 100 --width 82 --ring no --max-calls 1
```

最后一条只允许一次查询，用完后以 `call_budget_exhausted` 停止。回归还用伪工具验证连续三次相同请求得到相同结果时拦下第四次，有新观察时同一请求可以继续。[运行循环回归](test_agent_loop.py)

## 工具契约、MCP 与订单预览

注册表为每个工具记录名称、契约版本、读写权限、参数 schema、业务状态和处理函数。选购循环继续使用同一个执行器。`search_products` 在本地筛选规格与价格，`get_stock` 可以由本地执行器调用，也可以由 MCP server 调用。MCP 客户端启动独立子进程，通过 `initialize`、`tools/list` 和 `tools/call` 完成协商、发现和调用。stdio 的标准输出只传 JSON-RPC 消息。[注册表](product_tools.py) · [MCP stdio 服务](mcp_stdio.py) · [MCP 生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)

```sh
python3 app.py tools
python3 app.py call get_stock '{"sku":"A2"}'
python3 app.py call get_stock '{"sku":"A2"}' --via-mcp
python3 app.py demo SHOP-01 --stock-via-mcp
python3 app.py preview-order --sku A2 --quantity 2
python3 -m unittest test_mcp_tools -v
```

| 验收点 | 实测结果 |
|---|---|
| 本地与 MCP 查询对照 | A2 有货 3 件，X9 查无，M2 零库存，缺参和错误类型分别返回非法参数，业务字段一致 |
| MCP 暴露范围 | 只发现并接受 `get_stock`。Agent Loop 保留本地查商品，库存传输切换后正常、缺货和无匹配的结论一致 |
| 下单预览 | A2 两件合计 198 元，状态为 `PREVIEW`。连续两次预览后，预置 SQLite 订单仍为 1 行，文件字节相同，库存仍为 3 件 |

`NOT_FOUND` 和 `OUT_OF_STOCK` 是成功查询后的业务结果。参数错误使用工具错误返回，未注册的 MCP 工具使用协议错误返回。工具契约版本和 MCP 协议版本分别管理。当前 stdio 实现固定协议版本 `2025-11-25`，提供本项目所需的只读工具调用。订单预览是独立的本地入口，仅依赖商品和库存，预览与下面的 SQLite 模拟提交是独立入口。[预览实现](order_preview.py) · [契约与预览测试](test_mcp_tools.py)

## SQLite 检查点与历史政策

**事务保证一次提交的整体性。** 提交本地模拟订单时，订单、最新检查点和审计事件在同一事务里完成。中途退出后只能看到上一份完整状态。SQLite 的应用检查点保存状态和下一步，SQLite 自己的 WAL checkpoint 则负责数据库页的维护。此示例使用 SQLite 默认日志模式。[SQLite 事务](https://www.sqlite.org/lang_transaction.html) · [SQLite WAL](https://www.sqlite.org/wal.html)

**检查点回答“接下来做什么”，购买快照回答“当时确认了什么”。** 查询确认生成 `LOOKUP_RECORDED`，恢复进入 `AWAITING_CONFIRMATION`，明确确认才写入模拟订单并进入 `COMPLETED`。查询证据、商品、报价、展示文案和政策正文随草稿保存，订单会额外保存确认记录。现行政策变化后，待确认草稿需要重新报价，已有订单继续使用自己的购买快照。[LangGraph 持久化阅读](https://docs.langchain.com/oss/python/langgraph/persistence) · [SQLite 实现](order_store.py)

```sh
order_demo_dir=$(mktemp -d)
order_db="$order_demo_dir/orders.sqlite3"
python3 app.py orders --db "$order_db" seed
python3 app.py orders --db "$order_db" start demo-a2 --sku A2 --quantity 2
python3 app.py orders --db "$order_db" status demo-a2
python3 app.py orders --db "$order_db" resume demo-a2
python3 app.py orders --db "$order_db" confirm demo-a2 --expected-version 2 --confirm
python3 app.py orders --db "$order_db" history demo-a2
python3 app.py orders --db "$order_db" show ORDER-demo-a2
```

每条命令都启动新进程。测试额外在两个检查点后强制退出进程，并在写入订单到提交之间再注入一次故障。并发验证让两个进程提交同一个版本，只有一个通过。版本冲突时用 `status` 读取最新检查点。[恢复与事务测试](test_order_store.py)

### 售后案例

取 τ-Bench Retail 任务 16、30 的查单、待处理取消和已送达退货场景，使用本项目自建订单、SKU 和日期。30 天、7 天是本项目用来演示政策换版的规则。资格查询仅读取订单快照，本地模拟交易只写 SQLite 订单、流水及审计记录。[固定案例与政策](cases/order-scenarios.json) · [τ-Bench Retail 任务](https://github.com/sierra-research/tau2-bench/blob/main/data/tau2/domains/retail/tasks.json) · [官方业务政策](https://github.com/sierra-research/tau2-bench/blob/main/data/tau2/domains/retail/policy.md)

```sh
python3 app.py orders --db "$order_db" set-policy returns-v2
python3 app.py orders --db "$order_db" assess RETAIL-PENDING --action cancel --as-of 2026-01-16
python3 app.py orders --db "$order_db" assess RETAIL-PROCESSED --action cancel --as-of 2026-01-16
python3 app.py orders --db "$order_db" assess RETAIL-DELIVERED-V1 --action return --as-of 2026-01-16
python3 app.py orders --db "$order_db" assess RETAIL-DELIVERED-V2 --action return --as-of 2026-01-16
python3 -m unittest test_order_store -v
```

预期依次为允许申请取消、拒绝取消、退货资格通过、超过退货窗口。两个已送达订单均在第 15 天核对，按各自的 30 天和 7 天条款得到不同结果。

## 批准、幂等与模拟流水

批准记录绑定店铺、用户、操作、订单或会话、整数分金额与有效期。下单还绑定检查点版本。首次执行时重新查归属、订单资格和剩余可退金额；重投时按店铺和请求键找到已保存结果，再核对用户与参数指纹。同键改变金额会返回 `IDEMPOTENCY_CONFLICT`。SQLite 在同一事务内提交业务状态、模拟流水和请求结果。[执行器](order_writes.py) · [AWS 幂等重试](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/) · [SQLite 事务](https://www.sqlite.org/lang_transaction.html)

以下使用本地演示身份和固定时钟，退款判定沿用订单的购买政策：

```sh
write_demo_dir=$(mktemp -d)
write_db="$write_demo_dir/orders.sqlite3"
orders_demo() { python3 app.py orders --db "$write_db" --demo-date 2026-01-16 "$@"; }

orders_demo seed
orders_demo start demo-a2 --sku A2 --quantity 2
orders_demo resume demo-a2
checkout_approval=$(orders_demo approve checkout demo-a2 --amount-fen 19800 --expected-version 2 --confirm |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["approval_id"])')
orders_demo execute checkout demo-a2 --amount-fen 19800 --expected-version 2 --approval "$checkout_approval" --key checkout-demo

orders_demo set-policy returns-v2
refund_approval=$(orders_demo approve refund RETAIL-DELIVERED-V1 --amount-fen 3000 --confirm |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["approval_id"])')
orders_demo execute refund RETAIL-DELIVERED-V1 --amount-fen 3000 --approval "$refund_approval" --key refund-demo
orders_demo request refund-demo
orders_demo ledger RETAIL-DELIVERED-V1
python3 -m unittest test_order_writes -v
```

故障测试在首次退款提交后、返回前退出进程，再查请求键并重投 9 次。十次投递对应一条 3,000 分的模拟退款流水，后九次返回原结果。另有并发下单、同键异参、未确认、越权、过期和事务失败测试。命令行身份与时钟用于本地模拟，所有流水只写 SQLite。[故障与对账用例](test_order_writes.py)

## 条款检索与证据引用

先按店铺、SKU、适用政策和文档有效期筛选，再按关键词排序。旧订单使用自己的购买快照。上下文分别记录指令、权威状态、证据和当前提问各自的预算与裁剪原因，使用 UTF-8 字节数作为预算估算。Python 离线回复只引用已注入的条款。商品价格、库存和兼容条件由现有结构化工具核对。[检索与上下文实现](policy_evidence.py) · [商品资料样本](cases/support-documents.json)

```sh
evidence_dir=$(mktemp -d)
evidence_db="$evidence_dir/orders.sqlite3"
evidence_demo() { python3 app.py orders --db "$evidence_db" --demo-date 2026-01-16 "$@"; }

evidence_demo seed
evidence_demo set-policy returns-v2
evidence_demo evidence 'A2 现在的退货期限是几天？' --sku A2
evidence_demo evidence '这笔旧单的退货期限是几天？' --order-id RETAIL-DELIVERED-V1
evidence_demo evidence 'A2 如何安装和固定？' --sku A2 --width 88
evidence_demo evidence '退货期限是多少？' --evidence-budget 0
evidence_demo evidence-eval > "$evidence_dir/report.json"
python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["scores"])' "$evidence_dir/report.json"
```

| 同一组五题 | 召回命中 | 正确条款进入上下文 | 引用正确 |
|---|---:|---:|---:|
| 同店铺候选直接排序 | 5/5 | 3/5 | 3/5 |
| 按适用范围筛选后排序 | 5/5 | 5/5 | 5/5 |

问「A2 现在的退货期限」时，两版都能召回。直接排序时旧版先占用上下文，回复成了 30 天。范围过滤排除旧版本和已过期的活动文案后，当前售前答 7 天，对原订单仍答 30 天。把证据预算调成 0 时，可看到召回仍有结果，注入和引用均为空。[五道固定题](evals/policy-cases.json) · [检索对照与边界测试](test_policy_evidence.py)

## 跨会话售后与购物偏好

售后交接保存任务版本、已完成步骤、待办和购买条款证据 ID。新进程复核时重读订单快照，按复核日期评估退货资格。快照只承诺符合条件的退货，换货转人工复核。预算偏好按店铺和用户单独存储，包含来源、版本和有效期。删除会清空内容并保留版本，迟到的旧更新会收到版本冲突。交接页按需读取当前预算，选购命令优先使用本轮明示预算。[交接与偏好实现](support_memory.py)

```sh
handoff_dir=$(mktemp -d)
handoff_db="$handoff_dir/orders.sqlite3"
handoff_demo() { python3 app.py orders --db "$handoff_db" --demo-date 2026-01-16 "$@"; }

handoff_demo seed
handoff_demo preference set --budget-fen 10000 --expected-version 0
handoff_demo handoff start exchange-a2 RETAIL-DELIVERED-V1

handoff_demo set-policy returns-v2
handoff_demo preference set --budget-fen 8500 --expected-version 1
handoff_demo handoff review exchange-a2 --expected-version 1
handoff_demo preference delete --expected-version 2
handoff_demo handoff status exchange-a2
handoff_demo preference get
python3 app.py orders --db "$handoff_db" --actor bob preference get
handoff_demo ledger RETAIL-DELIVERED-V1
python3 -m unittest test_support_memory -v
```

每条命令都启动新进程。第一次交接是 `AWAITING_REVIEW`，恢复后是 `REVIEWED`。店铺政策换为 7 天后，送达第 15 天的旧单仍按 30 天条款评估并通过退货资格；晚于购买条款所载期限的复核返回 `OUTSIDE_RETURN_WINDOW`。复核读取更新后的 85 元偏好，删除后旧交接也只显示 `DELETED`，其他用户读到 `NOT_SET`。订单快照和退款流水保持原状。[跨进程验收](test_support_memory.py)

## 后台任务与断点续读

本地 HTTP 服务把选购、条款查询、批量报告和已批准的模拟订单操作交给有界 worker。SSE 支持带 `Last-Event-ID` 续读。排队取消会阻止执行。提交中的订单操作沿用原请求键取回实际回执。

```sh
python3 job_benchmark.py --json > mixed-load-report.json
python3 -m unittest test_background_jobs -v
```

十条混合负载验证了等待、取消、超时、断线续读、队满退避和无重复下单。[服务用法与实测报告](evals/background-jobs.md)

## Trace 与故障回放

从一个后台任务打开脱敏 Trace，沿队列、工具和订单事务定位首个偏差。先走一次选购到售后，再对照旧版本确认被拒绝、条款虽召回却未注入两种情况。

```sh
python3 trace_demo.py run --output-dir /tmp/retail-trace-demo
```

打开生成的 `trace-viewer.html` 查看父子 Span、状态事件、首错、时延和证据引用。离线回放只读取原记录，只读任务重跑会创建关联的新 Trace。[排障记录与回放命令](evals/trace-replay.md)

## 实现与验证

- 自定义查询可用 `python3 app.py recommend --budget 100 --width 82 --ring no`。返回逐款的价格、适配依据、库存查询与筛选结果。[选购规则](shopping.py) · [商品快照](cases/shop-v1.jsonl)
- 模型选择工具并提交参数，Python 宿主校验后执行。商品工具核对价格与适配，库存工具核对可售量，调用结果按 `call_id` 回传。[工具契约](product_tools.py) · [模型适配器](model_session.py)
- `python3 -m unittest discover -v` 运行回归测试。
  `python3 app.py evaluate --json` 现场生成 12 个诊断用例的预期、实际和分层判分。[实跑证据与在线复跑](evals/README.md)
- `python3 app.py evaluate --suite e2e` 批跑断点恢复、条款检索和业务规则的九道固定用例。默认每题三次，加 `--json` 获取原始轨迹与数据库差异，加 `--probes` 复现三种失败归因。[端到端评测卡和命令](evals/harness-card.md)
- `python3 app.py evaluate --suite e2e --compare-strategies` 用同一批用例比较直接答复与证据复核。两种策略各通过 27/27 次，工具调用分别为 54 和 63 次。加 `--json` 获取逐题调用、首错和实测时延。[编排对照与预算回退命令](evals/orchestration-comparison.md)
