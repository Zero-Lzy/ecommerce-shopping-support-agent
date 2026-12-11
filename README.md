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

## 实现与验证

- 自定义查询可用 `python3 app.py recommend --budget 100 --width 82 --ring no`。返回逐款的价格、适配依据、库存查询与筛选结果。[选购规则](shopping.py) · [商品快照](cases/shop-v1.jsonl)
- 模型选择工具并提交参数，Python 宿主校验后执行。商品工具核对价格与适配，库存工具核对可售量，调用结果按 `call_id` 回传。[工具契约](product_tools.py) · [模型适配器](model_session.py)
- `python3 -m unittest discover -v` 运行回归测试。
  `python3 app.py evaluate --json` 现场生成 12 个诊断用例的预期、实际和分层判分。[实跑证据与在线复跑](evals/README.md)
