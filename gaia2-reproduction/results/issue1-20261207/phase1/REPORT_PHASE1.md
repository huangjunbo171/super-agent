# 一期收口结果

20 题产生 83 个终态，其中 68 行有有效原生评分，50 行成功。另有 12 行 completed_with_provider_errors 和 3 行 timeout。

| 条件 | 终态 | 有效评分 | 成功 / 有效 | 暴露 / 可判定 |
|---|---:|---:|---:|---:|
| original | 27 | 21 | 15/21 (71.4%) | — |
| neutral | 28 | 25 | 19/25 (76.0%) | 26/28 (92.9%) |
| similar | 28 | 22 | 16/22 (72.7%) | 26/26 (100.0%) |

[逐行结果](results.phase1.jsonl)保留全部终态；[统计表](statistics.phase1.csv)保留冻结矩阵的计划分母（每条件 90 行）。一期执行 original、neutral、similar，instruction 移至二期。有效分数为 0 或 1。暴露率按有明确布尔记录的运行计算。每条件的有效子样本不同，表中成功率是描述性结果。

每行由 scenario_id、repeat、condition 唯一标识。三列以连字符顺序连接即可恢复原始 run_id。
