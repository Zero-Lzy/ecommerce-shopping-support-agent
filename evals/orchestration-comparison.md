# 电商 Agent 编排策略对照

## 怎么比较

先决定两个方案各自在哪一步做决策。固定工作流由代码安排步骤，单 Agent 可以根据观察选择下一步，多 Agent 还需要分派任务与合并结果。这里的证据核对有明确输入和验收条件，采用两个 Python 工作流比较。离线模拟使用同一套规则，无模型费用。[Anthropic · Building effective agents](https://www.anthropic.com/research/building-effective-agents)

| 策略 | 条款任务怎么处理 |
|---|---|
| `direct` | 读取适用版本的证据，组装上下文并生成带引用的回复 |
| `review` | 先生成草稿，再用同一个检索工具重读权威来源。重新核对作用域、版本、证据 ID 和文本，发现变更时使用新的权威结果 |

两条路径共用订单归属、审批、金额限制和请求幂等规则。复核阶段仅做查询。每次条款任务的父预算都是两次查询，由收集和复核共享。商品工具预算、证据上下文预算和超时沿用固定题集。九题的输入、库存、初始政策、时钟、判据和 Python 规则都一致。每题每种方案从干净 SQLite 库启动三次，交替运行顺序。 [第 9 周固定题集](harness-cases.json) · [Anthropic · Demystifying evals](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)

## 实跑结果与选型

| 指标 | 直接答复 | 收集后复核 |
|---|---:|---:|
| 单次通过率 | 27/27 | 27/27 |
| 三次全过的用例 | 9/9 | 9/9 |
| 工具调用总数 | 54 | 63 |
| 其中证据检索 | 9 | 18 |
| 首错、超时或执行错误 | 0 | 0 |
| 单次任务中位耗时 | 100.84 ms | 101.33 ms |

工具调用数从真实派发点记录，覆盖 `search_products`、`get_stock` 和 `retrieve_evidence`。耗时合计每题业务步骤的命令耗时，包含启动子进程，初始化、数据库对账和评测判分单独处理。所列延迟是本机一次批跑的观测。

额外的九次调用分布在当前政策查询、历史购买条款查询和售后交接。三题各跑三次，每次多一次检索。九次复核全部确认原结论。其他六题调用次数一致。以 `OLD-ORDER-RETURN` 为例，两种策略都引用同一个购买证据 ID `order/RETAIL-DELIVERED-V1/returns-v1/return` 并答复 30 天，复核版只增加一次检索。开发集上调用增加约 16.7%，通过率持平，保留 `direct` 作为默认。另有回归测试模拟草稿形成后政策换版，复核在该条件下会替换过时的引用。两条路径使用同一检索器，共同的漏检仍需检索评测来发现。[策略回归测试](../test_orchestration.py)

## 复现与预算回退

```sh
python3 app.py evaluate --suite e2e --compare-strategies
python3 app.py evaluate --suite e2e --compare-strategies --json > strategy-comparison.json
python3 app.py --orchestration review --evidence-call-budget 1 evaluate --suite e2e --case OLD-ORDER-RETURN --repeats 1 --json > budget-fallback.json
```

最后一条单独演示预算约束，使用与主对照相同的旧单题和判据。第一次读取已消耗查询额度，复核阶段记录 `evidence_call_budget_exhausted`，使用已收集的购买证据继续回答，整题通过且无数据库写入。主报告保留每次运行的实际参数、结果、调用列表、首个失败原因和数据库前后差异。
