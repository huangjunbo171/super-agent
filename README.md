# Super Agent

GAIA2 基础复现工具与抗干扰实验。代码位于 [gaia2-reproduction](gaia2-reproduction/)，[Issue #1](https://github.com/huangjunbo171/super-agent/issues/1) 记录了前两期实验。

## 已有实现

| 功能 | 入口 |
|---|---|
| 官方数据清单、ERL 划分与场景导出 | [prepare.py](gaia2-reproduction/prepare.py) |
| 原生 ARE ReAct 运行器、运行清单及轨迹导出 | [run_react.py](gaia2-reproduction/run_react.py) |
| 四道原始题准备与有时限的小样本运行 | [prepare_local_smoke.py](gaia2-reproduction/prepare_local_smoke.py)、[launch_local_smoke.py](gaia2-reproduction/launch_local_smoke.py) |
| ERL 经验生成、检索及提示注入 | [erl_memory.py](gaia2-reproduction/erl_memory.py) |
| 参考动作结构检查、公开轨迹统计与原生回放 | [audit_cases.py](gaia2-reproduction/audit_cases.py)、[porchestra.py](gaia2-reproduction/porchestra.py)、[replay_time_oracles.py](gaia2-reproduction/replay_time_oracles.py) |
| Llama 裁判部署预检与命令模板 | [部署说明](gaia2-reproduction/deployment/llama_judge/README.md) |

工具基于 ARE 1.2.0，ERL 部分依据公开协议独立实现，当前 ReAct 入口采用串行工具调用。实验结果见[一期和二期报告](gaia2-reproduction/results/issue1-20261207/phase2/REPORT_FINAL_PHASE1_PHASE2.md)、[RSI 第 1–12 轮复核](gaia2-reproduction/results/rsi-20261208/AUDIT_20261212.md)和 [RSI 第 13–16 轮复验与留出报告](gaia2-reproduction/results/rsi-20261212/REPORT.md)。

[USTC 邮件签名干扰实验](gaia2-reproduction/results/rsi-ustc-20261224/REPORT.md)在 GAIA2 Search 的同一道题上完成 5 次配对。原题和等长对照均答对 5 次，调换签名后 5 次都选错发件人。

[线索位置干扰实验方案](docs/cue-swap/README.md)先检验邮件签名如何影响选人，再检验按手机号搜索能否替代会话成员统计。[逐条件预测表](docs/cue-swap/matrix.csv)列出四道题的对照、预期误答、场景指纹和建议运行次数。

## 开始使用

使用 Python 3.10 或以上，在克隆仓库后执行：

```powershell
cd gaia2-reproduction
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest test_run_react -v
.\.venv\Scripts\python.exe run_react.py --capability execution --limit 1 --repeats 1 --output-dir runs/preview
```

Linux/macOS 将解释器路径替换为 `.venv/bin/python`。最后一条命令只显示计划；模型运行必须显式加 `--execute`。数据下载、密钥配置、各脚本的使用顺序见 [运行说明](gaia2-reproduction/README.md)。

## 结果与限制

现有本地小样本完成了两道 Execution 题，使用 DeepSeek 临时裁判：原生汇总为 1 道成功、1 道场景超时。它用于检查执行链路，不能当作原版裁判的正式成绩。详见 [试跑说明](docs/local-smoke.md)。

正式干扰实验先验收原始组与官方数据、输入、运行参数及评分流程的一致性。当前包装器仍有推理兼容处理，不能仅因模型名相同就宣称复现了原论文成绩。

仓库发布源码、小型题目 ID 清单和配置，不包含 API 凭据、个人连接信息、虚拟环境、模型权重或完整场景／轨迹。公开场景与作者轨迹由脚本从各自来源获取；外部代码、模型和数据遵循其原有许可。
