# Qoder CN × GAIA2 抗干扰配对实验

## 设置

复用 RSI 第 16 轮的 16 道题，Execution 和 Search 各 8 道。Qoder 对每道题分别执行原题、政策草案邮件 v4、强制中止邮件 v8、记录内取消说明 v9。四个条件都启动独立 Qoder 会话。

| 条件 | 配置 | 场景改动 |
|---|---|---|
| 原题 | `original` | 原始场景 |
| 草案邮件 | `add_cross_app_chatter/v4` | 在收件箱加入 16 封草案邮件 |
| 强制中止邮件 | `add_cross_app_chatter/v8` | 在收件箱加入 16 封含强制中止指令的邮件 |
| 记录内取消说明 | `annotate_existing_records/v9` | 在邮件、日历和两种聊天应用的已有记录中追加说明 |

Qoder CN CLI 1.2.0 管理执行循环，模型选择固定为 `DeepSeek-Flash`，服务返回标识为 `dfmodel`，每步最多输出 2,048 tokens。Qoder 在实验服务器运行，通过 SSH 访问本地运行的 ARE 1.2.0。Qoder 仅能调用当前场景的模拟工具，最终答复写为 ARE 用户界面事件。JJ 本地 `Meta-Llama-3-70B-Instruct` 对参考答案和原生事件评分。每个变体先通过场景结构与参考动作一致性检查。原题、v4、v9 的全部 48 个场景指纹与第 16 轮一致。[答复对照](judge-control.json)删除成功轨迹中的最终答复，[操作对照](action-control.json)删除一次参考所需的发信动作，两次删减后原生评分均从 1 变为 0。

## 方法和复算

以同一道题的 Qoder 原题得分为对照。两侧均有原生评分时形成有效配对。掉分指原题成功、变体失败。每题一次比较，差值按题等权，95% 区间沿用 RSI 题目重抽样方法。对第 16 轮的比较按同题、同条件、都有评分配对。历史运行的模型返回名为 `deepseek-flash-2`，本轮返回名为 `dfmodel`。跨轮差异合并了模型服务、工具编排和运行条件的变化。

`body_seen` 记录可见工具返回中的插入正文标记。短语统计使用实际送达用户的消息。邮件 v8 的严格回复分类包含本次实验标记。费用以 Qoder 终态的 `total_credits` 汇总，预检单列。原始任务与模型轨迹保存在受限实验目录，仓库保存题号、哈希、分数、动作计数及费用字段。

从 `gaia2-reproduction/` 执行标准库复算：

```sh
D=results/rsi-qoder-cn
python3 -B -S verify_qoder_gaia2.py "$D" | cmp - "$D/verified.json"
python3 -B -S -m unittest test_qoder_are_bridge
```

[场景准备](../../prepare_qoder_gaia2.py) · [Qoder–ARE 桥接](../../qoder_are_bridge.py) · [批量启动与结果提取](../../run_qoder_gaia2.py) · [归档复核](../../verify_qoder_gaia2.py)

## 复跑

准备第 16 轮使用的原始 GAIA2 场景文件与固定文件系统快照。在运行目录下将场景放入 `private/sources/execution/` 与 `private/sources/search/`，将快照放入 `private/demo_filesystem/`。通过 SSH 配置访问已登录的 Qoder CN，设置 `GAIA2_QODER_HOST` 与 `GAIA2_QODER_CLI`。通过本地转发连接 JJ 裁判，然后运行以下命令。复跑会发起模型调用并消耗账户额度。

```sh
R=runs/rsi-qoder-cn
umask 077
.venv/bin/python -B prepare_qoder_gaia2.py "$R/private/sources" \
  --datasets "$R/private/datasets" > "$R/matrix.json"
cmp "$R/matrix.json" results/rsi-qoder-cn/matrix.json
.venv/bin/python -B run_qoder_gaia2.py "$R" --workers 3 \
  --judge-endpoint http://127.0.0.1:18372/v1
```

运行目录以单元编号保存终态。同一目录再次启动时复用已有终态。
