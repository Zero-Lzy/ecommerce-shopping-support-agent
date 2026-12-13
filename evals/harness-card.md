# 电商 Agent 端到端评测卡

## 用例和验收口径

每题先固定初始状态、操作顺序和通过条件。以重复退款为例，先明确批准对同一订单退 3,000 分，再用同一请求键执行两次。通过要求首次提交新增一条金额正确的流水，第二次返回同一回执，且没有数据库变化。对于越权退款，返回 `FORBIDDEN` 且状态保持一致即可通过。

判据按执行顺序排列。条款问答依次检查适用版本、召回、注入、引用和回复中的业务结论。报告存下首次偏差和对应步骤的实际值、预期值及原始输出。订单类用例再核对 SQLite 终态与前后差异。人工复核检查回复表达的业务含义与所引条款是否一致，固定片段和证据 ID 由代码评分。 [Anthropic Agent 评测指南](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) · [τ²-bench](https://github.com/sierra-research/tau2-bench)

每题用新建的 SQLite 数据库重复三次。单次运行通过率的分母是计划运行数，包含超时、执行错误与漏跑。用例通过率的分母是全部计划用例，三次全过才计入分子。每个步骤启动独立 Python 进程，状态恢复必须依赖已提交的数据库记录。

## 开发集实跑

| 范围 | 用例 | 运行通过 |
|---|---|---:|
| 恢复 | 结账检查点、跨会话售后交接 | 6/6 |
| 条款 | 当前售前政策、历史订单购买条款 | 6/6 |
| 业务规则 | 追问后推荐、缺货、越权、幂等重投、退货期限边界 | 15/15 |
| 合计 | 9 题均三次全过 | **27/27** |

环境使用离线 Python 规则、固定演示时钟 `2026-01-16`、本地商品库存和两版模拟政策。样本来自项目第 1–8 周的开发用例，订单场景借鉴 τ²-bench Retail，数值和订单 ID 为本地模拟。三次运行检验的是状态能否复位及表现能否复现。报告记录题集版本、输入文件哈希、源码哈希和运行环境。 [固定用例](harness-cases.json) · [订单样本](../cases/order-scenarios.json)

## 三个失败对照

故障对照只改一个输入条件，沿用原用例判据。三题各跑三次，共 9 次均触发预期失败。逐条核对首次运行的原始轨迹与评分结果，三条归因一致。

| 用例 | 首个偏差 | 原始证据 |
|---|---|---|
| `CHECKOUT-RESUME` | 恢复到了版本 2，确认时使用旧版本 1 | `resume.body.version` 为 `2`。`confirm` 退出码由预期 `0` 变为 `1`，响应 `VERSION_CONFLICT`，数据库无变化 |
| `CURRENT-RETURN` | 证据预算设为 0，正确条款召回后无法注入 | `candidate_ids` 中仍有 `policy/demo-shop/returns-v2/return`，`injected_ids` 为空，裁剪原因为 `evidence_budget`，随后引用为空 |
| `SHOP-CLARIFY` | A2 的模拟库存从有货改成零 | 第二轮 `get_stock` 返回 `OUT_OF_STOCK`（预期 `OK`）。随后 `no_match` 与缺货提示符合新库存；`SHOP-SOLD-OUT` 用正确的缺货判据验证了这条路径 |

缺货对照展示了评分易错点。若判据没有绑定初始库存，合理的缺货处理会被正常库存场景的规则判为失败。这里把两种库存各定义为一题，并用对应业务终态评分。这个开发集只覆盖已固定的本地场景，无法估计开放式提问或线上模型的通过率。

## 复现

在电商项目根目录运行。`--probes` 输出故障对照并返回退出码 1。加 `--case` 可复跑单题，例如 `--case CURRENT-RETURN`。

```sh
python3 app.py evaluate --suite e2e
python3 app.py evaluate --suite e2e --json > development-report.json
python3 app.py evaluate --suite e2e --probes --json > failure-probes.json
```
