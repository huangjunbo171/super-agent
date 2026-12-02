# 原始组小样本记录

2026 年 12 月 2 日使用 ARE 1.2.0 和 `deepseek-v4-flash-ascend` 完成 2 道 Execution 题。Agent 与临时裁判使用同一服务，结果仅用于链路调试。

| 场景 | 原生汇总 | 补充记录 |
|---|---|---|
| `scenario_universe_26_oqrczt` | score 1，成功 | 删除指定的 5 个日历事件，并完成指定商品购买 |
| `scenario_universe_27_5qtvsl` | score 0，场景超过 300 秒 | 一次模型 API 超时后继续操作；底层线程稍后完成评分并导出 Valid |

最终结果按 `output.jsonl` 与 `benchmark_stats.json` 计为 1/2，不能把稍后导出的两份 Valid 当成 2/2。场景超时涵盖 Agent、评分和导出，已运行线程不一定随结果超时立即结束。

两层 Agent 的 200 步上限均在实际对象上验证。有效响应的模型名与请求一致；共有 27 次成功 Agent 调用、1 次 Agent API 超时、11 次裁判调用。此次运行状态为 `completed_with_provider_errors`。Search 两题仅准备并核对了数据，尚未执行；干扰组尚未启动。

这两题不能代表完整原始组，也不能替代原版 Llama 裁判的验收。完整运行记录保留在实验执行环境；仓库不附带个人路径、凭据或模型调用原始日志。
