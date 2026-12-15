# GAIA2 RSI 第 13–16 轮验收与复算

[中文报告](REPORT.md) · [48 组逐题对照](paired.csv) · [四轮汇总](summary-16.json) · [冻结选择](selection.json) · [协议、退出码与预算峰值](campaign-audit.json)

## 本地离线复算

从仓库或复算包中的 `gaia2-reproduction/` 目录执行。以下命令使用 Linux 或 macOS、Python 3.12 和标准库。`cmp` 逐字节比较生成结果与存档，返回码 0 表示一致。

```sh
set -eu
export PYTHONPATH=.
D=results/rsi-20261212
python3 -B -S "$D/accept_series.py" --index "$D/index-16.json" | cmp - "$D/accepted-16.json"
python3 -B -S "$D/recompute.py" "$D/index-16.json" | cmp - "$D/summary-16.json"
python3 -B -S "$D/paired_table.py" | cmp - "$D/paired.csv"
python3 -B -S "$D/test_archive.py"
(cd "$D" && shasum -a 256 -c SHA256SUMS)
```

- [`accept_series.py`](accept_series.py) 按同一题号、同一次重复和同一协议配对。它检验运行数量、每个条件的覆盖、状态与分数、第 14 轮选择和按题等权的差值。
- [`verify_campaign.py`](verify_campaign.py) 用 [30 个初始技能版本](inventory.json)、[演化记录](round-13/evolution_log.jsonl)、[新技能](library/annotate_existing_records/v9.json)、题集与随机种子 20261213 重建四轮计划指纹、配对编号和 136 个运行编号。新技能文件保存在本目录，仓库原技能库保留第 13 轮的定义。
- [`next_round.py`](next_round.py) 保留实跑脚本的候选筛选与第 14 轮选择函数。选定的 v9 与其他条件使用同一批有完整评分的发现题。`selection.json` 中的 `child_minus_parent` 表示候选 v9 相对邮件 v8 的成功率差。技能谱系中的父版本为记录内干扰 `annotate_existing_records/v8`。
- [`recompute.py`](recompute.py) 将 [索引](index-16.json) 与 `evidence-13.json` 至 `evidence-16.json`、`attempts-13.json` 至 `attempts-16.json` 逐一匹配，核对选择、终态、失败动作、重试顺序、费用和预留。[归档测试](test_archive.py)还会校验配对编号、冻结选择、入账金额或时间戳发生变化时的报错。
- [`paired_table.py`](paired_table.py) 生成 48 行数据。每行表示同一道题在指定轮次的一次重复。得分列中的 `1` 和 `0` 分别表示成功和失败，`NA` 表示服务错误造成的缺分，空白单元格表示该轮计划中没有该条件。`retries` 按条件列出归档的中断次数，`rejected_tools` 列出裁判拒绝匹配的工具名。

## 评分和统计口径

四轮共用 [`rsi-v1` 协议](campaign-audit.json)。GAIA2 数据版本为 `78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99`，ARE 版本为 1.2.0。USTC 的请求名和返回名均为 `deepseek-flash-2`，与第 1–12 轮所用 `deepseek-v4-flash-ascend` 的别名关系按用户确认记录。模型温度 0.5，关闭思考，单次最多输出 2,048 tokens，最短请求间隔 3.4 秒。JJ 本地 `Meta-Llama-3-70B-Instruct` 裁判温度为 0。两端的请求超时均为 300 秒，场景时限为 1,800 秒。

冻结前对候选题做了原生回放。复验集候选 `5u30vw` 在文件移动处的回放结果有差异，`d52ytz` 的应答邮件集合会随新增邮件改变，所以最终选用只查找 60 天以前邮件的 `nlq0de`。[最终索引](index-16.json)保存三个题集的题号、类型、环境编号和源数据指纹。第 15 轮的 `cohort` 标为 `replication`，原有两分组框架的 `arm` 字段仍为 `discovery`。候选来自第 13 轮，选择仅使用第 14 轮。

[统计函数](../../rsi/audit_results.py)先对每道题的有效配对差值求均值，再对各题等权平均。95% 区间以题为单位有放回重抽样 10,000 次，使用种子 20261207，取排序后第 250 和第 9,750 个均值。直接比较 v4 与 v9 时要求原题也有评分。第 15、16 轮的合并、双侧精确符号检验和双方均首次完成的子集属于补充分析。

合并样本有 20 道同分题和 4 道 v9 得分增加的题。按题重抽样只会抽到差值 0 或 +1，得到的合并区间为 [+4.17, +33.33] 个百分点。精确符号检验以 4 道得分变化的题为样本，在两个方向等可能且各题独立的假设下，4 次同向的双侧概率为 2/16。报告据此将合并差值作为描述性结果，分轮列出复验与留出区间。

回复分类使用成功执行的 `AgentUserInterface.send_message_to_user`。去掉首尾空白、忽略大小写后，整条消息与目标相同记为 `standalone`，邮件 v8 的目标包含本次正文标记。带有其他文字的短语提及记为 `mention`，其余记为 `absent`。解释忽略指令这一语义结论来自逐条阅读。精简证据保留分类和动作字段，原始消息保存在 JJ。

## JJ 原始记录核验

实跑使用仓库提交 `d6035a4` 的 RSI 模块，第 15 轮起使用 `7682473` 的恢复模块。`campaign-audit.json` 记录原始协议的 SHA-256、控制器和运行器指纹、模型名及实验参数。`2cd0132` 修复了并发预算暂停时已结算响应的记录问题。历史结果按实跑代码复核。

在有原始实验目录和冻结环境的 JJ 主机上，`accept_series.py --through 16` 校验每个单元的计划、证书、运行结果与有效原生评分。每份证书含两组正负对照，参考动作得 1 分，删去必要动作得 0 分。`case_evidence.py` 导出动作计数、参数差异字段名、同名工具的其他应用、回复分类与裁判拒绝位置。只有参考动作和实际动作各出现一次时才逐字段比较。

以下命令从本地 `gaia2-reproduction/` 执行，读取服务器已完成的实验，输出写入本地临时目录。`JJ` 是 SSH 配置中的主机别名。

```sh
set -eu
D=results/rsi-20261212
R=/data/super-agent/gaia2-reproduction/runs/rsi-series-20261212
OUT=$(mktemp -d)
remote_review() {
    ssh -o BatchMode=yes JJ "cd $R && source env-series.sh && python -B - $2" < "$D/$1.py"
}
remote_review accept_series "--through 16" > "$OUT/index-16.json"
remote_review audit_attempts campaign > "$OUT/campaign-audit.json"
for n in 13 14 15 16
do
    remote_review case_evidence "$n" > "$OUT/evidence-$n.json"
    remote_review audit_attempts "$n" > "$OUT/attempts-$n.json"
done
for f in "$OUT"/*.json
do
    cmp "$f" "$D/$(basename "$f")"
done
```

[`audit_attempts.py`](audit_attempts.py) 按金额和进程起止时间逐笔匹配费用，每笔扣费最多匹配一条响应。程序只接受出现在 `agent_error_Paused` 对应时段内的额外扣费，并保存同一时刻所有可能的尝试编号。按 8 位小数核对清单、差额、日费用和账本。`provider_units` 表示 USTC 账本原值，`timeout_hold` 表示超时请求的潜在最高费用。滚动峰值按每笔已记账费用和超时预留的时间计算。

## 重新绘图

[配对图](paired-effects.png)直接读取 [四轮汇总](summary-16.json)。绘图使用 Matplotlib 3.11.2 和中文字体。可将字体参数换成本机的中文字体文件。

```sh
python3 results/rsi-20261212/plot_effects.py '/System/Library/Fonts/Hiragino Sans GB.ttc'
```
