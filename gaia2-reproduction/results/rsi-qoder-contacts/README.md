# Qoder CN 的 GAIA2 通讯录实验

[实跑结果与验收方法](REPORT.md) · [离线筛选与回放](OFFLINE.md) · [逐次结果](results.json) · [复算统计](verified.json)

[场景构建](../../qoder_contacts.py)使用上一轮 16 道原题，分别生成原题、旧资料备注和缩短分页三个条件。[批量运行器](../../run_qoder_gaia2.py)通过 [Qoder–ARE 桥接](../../qoder_are_bridge.py)执行每个单元。私有运行目录保存原题、模拟文件系统和完整事件。公开归档保存题号、指纹、分数、工具与用量统计。

如需重新执行，按[上一轮运行说明](../rsi-qoder-cn/README.md)准备运行目录、Qoder CN 和裁判连接，先运行离线筛选命令核对矩阵。以下命令会发起模型请求并消耗 Credits。

```sh
D=runs/rsi-qoder-contacts
cmp "$D/matrix.json" results/rsi-qoder-contacts/matrix.json
.venv/bin/python -B run_qoder_gaia2.py "$D" --contacts --workers 3 --judge-endpoint http://127.0.0.1:18372/v1
```
