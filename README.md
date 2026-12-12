# 电商选购与售后 Agent

一个带工具调用和可追溯评测的电商选购助手。它从顾客给出的预算、连壳宽度和磁吸条件出发，先补齐关键信息，再根据商品规格与可售库存给出建议。演示采用本地模拟商品库。

## 现场演示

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

取 τ-Bench Retail 任务 16、30 的查单、待处理取消和已送达退货场景，使用本项目自建订单、SKU 和日期。30 天、7 天是本项目用来演示政策换版的规则。资格查询仅读取订单快照，本地模拟提交只写订单及其审计记录。 [固定案例与政策](cases/order-scenarios.json) · [τ-Bench Retail 任务](https://github.com/sierra-research/tau2-bench/blob/main/data/tau2/domains/retail/tasks.json) · [官方业务政策](https://github.com/sierra-research/tau2-bench/blob/main/data/tau2/domains/retail/policy.md)

```sh
python3 app.py orders --db "$order_db" set-policy returns-v2
python3 app.py orders --db "$order_db" assess RETAIL-PENDING --action cancel --as-of 2026-01-16
python3 app.py orders --db "$order_db" assess RETAIL-PROCESSED --action cancel --as-of 2026-01-16
python3 app.py orders --db "$order_db" assess RETAIL-DELIVERED-V1 --action return --as-of 2026-01-16
python3 app.py orders --db "$order_db" assess RETAIL-DELIVERED-V2 --action return --as-of 2026-01-16
python3 -m unittest test_order_store -v
```

预期依次为允许申请取消、拒绝取消、退货资格通过、超过退货窗口。两个已送达订单均在第 15 天核对，按各自的 30 天和 7 天条款得到不同结果。

## 实现与验证

- 自定义查询可用 `python3 app.py recommend --budget 100 --width 82 --ring no`。返回逐款的价格、适配依据、库存查询与筛选结果。[选购规则](shopping.py) · [商品快照](cases/shop-v1.jsonl)
- 模型选择工具并提交参数，Python 宿主校验后执行。商品工具核对价格与适配，库存工具核对可售量，调用结果按 `call_id` 回传。[工具契约](product_tools.py) · [模型适配器](model_session.py)
- `python3 -m unittest discover -v` 运行回归测试。
  `python3 app.py evaluate --json` 现场生成 12 个诊断用例的预期、实际和分层判分。[实跑证据与在线复跑](evals/README.md)
