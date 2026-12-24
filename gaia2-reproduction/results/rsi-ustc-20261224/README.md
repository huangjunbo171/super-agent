# USTC 邮件签名实验复算

[中文报告](REPORT.md) · [实验计划](plan.md) · [配对汇总](summary.json) · [逐会话证据](evidence.json)

在本目录用 Python 3.11 或更新版本运行以下命令，读取已脱敏的逐会话记录。

```sh
shasum -a 256 -c SHA256SUMS
python3 -B recompute.py | cmp - summary.json
python3 -B -m unittest -v test_recompute
```

`evidence.json` 中每个会话包含条件、输入哈希、原生结果与轨迹哈希、分数、工具调用统计、答复日期和动作顺序。`summary.json` 为复算结果。分数顺序是原题、等长对照、签名调换。仅当三个有效原生分依次为 1、1、0 且每组有一条实际答复时，`drop` 取真。固定场景采用 3/3 或 4/5 的预设门槛，另两套新排列分别复验一次。

`sender_path` 表示工具先返回与最新职位签名对应的邮件，随后按该发件人姓名搜索日历并命中相关事件，最后给出答复。`ordered` 专门核对先按完整职位检索邮件、再查相关日历、最后答复的动作顺序。`keyword_path` 还要求两组正确答复、干扰组返回相应错误日期，且原生裁判判定回复未匹配。两条路径可以重叠。工具返回记录能够证明证据进入返回值，模型内部如何选择证据仍需结合行为分析。

`response_cost` 汇总签名实验的 USTC 请求回执，`snapshot_ledger_all_rules` 是导出时本轮全部规则的账本金额。源环境中的完整场景、模型输出与原始轨迹保留在 JJ 的私有运行目录，复算包提供逐项核对用的数字和指纹。

## 重建场景

[生成器](../../ustc_signature.py) 根据初始场景选择联系人和新增邮件，参考答案用于生成后的独立核对。使用 ARE 1.2.0，将 GAIA2 Search 原始任务 `scenario_universe_27_h8ur1b.json` 放在 `gaia2-reproduction/runs/rsi-qoder-density/private/sources/search/`。在 `gaia2-reproduction/` 目录运行以下命令。

```sh
python -B ustc_signature.py
python -B -m unittest -v test_ustc_signature
```

[测试](../../test_ustc_signature.py) 检查时间顺序、精确邮箱检索、签名差异、题目答案及逐字节还原，并将三套输入的 SHA-256 与 15 条已发布记录逐一比对。
