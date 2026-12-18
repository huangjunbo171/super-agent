# GAIA2 简单复现实现

本目录提供数据准备、原生 ReAct 运行、ERL 协议重实现、干扰变体生成和失败案例检查工具。[Issue #1](https://github.com/huangjunbo171/super-agent/issues/1) 记录前两期实验。RSI 实验见[第 1–12 轮复核](results/rsi-20261208/AUDIT_20261212.md)、[第 13–16 轮报告](results/rsi-20261212/REPORT.md)和[离线复算说明](results/rsi-20261212/README.md)。

Qoder CN 使用 DeepSeek-Flash 复跑了第 16 轮的 16 道题。报告记录原题与三种干扰条件的逐题结果、用量和复算方法。[Qoder CN × GAIA2 配对报告](results/rsi-qoder-cn/REPORT.md)

## 环境与离线检查

Python 3.10 或以上。以下 PowerShell 命令在本目录执行；Linux/macOS 使用 `.venv/bin/python`。

```powershell
python -m venv .venv
$py = '.\.venv\Scripts\python.exe'
& $py -m pip install -r requirements.txt
& $py -m unittest test_run_react -v
```

测试使用模拟响应，不调用模型服务。ARE 固定为 1.2.0；依赖中的工具和评分器不复制到本仓库。

## 数据准备

仓库附带的 `data/manifest.json` 包含官方固定版本的 480 个任务 ID 及 ERL 划分，不含完整场景。要重新生成清单或导出原生场景：

```powershell
& $py prepare.py manifest --revision 78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99
& $py prepare.py export --partition table6 --capability execution --limit 2
```

`export` 打印导出目录，后续传给 `run_react.py --dataset`。`--dataset` 与 `--revision` 不能同时使用。`prepare.py manifest` 和 `cases` 不传 revision 时会读取公开 HEAD；可复现实验应明确传入固定提交。

准备实验计划预先选择的 Execution、Search 各 2 题：

```powershell
& $py prepare_local_smoke.py
```

该命令下载并核对源场景，将结果写入 `data/local_smoke_20261202`。它读取 `data/interference_plan_20261202.json` 中每类前两道候选题，辅助文件系统默认固定为 `132e26376f5e963bb59f64bcccdd02188cb08dee`。源文件的规范化哈希和实际选题保存在生成的 `source_manifest.json`。完整文件系统内容按 ARE 的访问行为加载。

## 原生 ReAct 与凭据

先用不带 `--execute` 的命令检查计划：

```powershell
& $py run_react.py --capability execution --limit 1 --repeats 1 --output-dir runs/react-preview
```

OpenAI 兼容 Agent 使用进程环境变量 `OPENAI_API_KEY`，服务地址由 `--endpoint` 指定；裁判服务单独使用 `JUDGE_API_KEY` 与 `--judge-endpoint`。不要将密钥放入命令参数、配置文件或日志。同一服务可复用 Agent 凭据，不同服务必须配置独立裁判凭据。模型参数通过 `--model`、`--judge-model`、`--provider`、`--judge-provider` 指定。

`run_react.py --help` 列出完整选项。Windows 无 SIGALRM 时使用至少两个场景线程。输出目录必须不存在；运行清单保存模型标识、实际两层 Agent 的步数、错误计数、原生参数和返回模型信息。原生结果在 `output.jsonl`、`benchmark_stats.json`，轨迹在 `hf/` 和 `lite/`。

实际运行 4 题小样本时，分别执行两个 capability；下列命令仍然只预演：

```powershell
& $py launch_local_smoke.py --capability execution --filesystem-revision 132e26376f5e963bb59f64bcccdd02188cb08dee --output-dir runs/smoke-execution
& $py launch_local_smoke.py --capability search --filesystem-revision 132e26376f5e963bb59f64bcccdd02188cb08dee --output-dir runs/smoke-search
```

配置可用的 `OPENAI_API_KEY`（兼容 `USTC_API_KEY`）、`OPENAI_BASE_URL`、`GAIA2_MODEL`，或通过 `--endpoint`、`--model` 指定地址与模型，再加 `--execute` 才会产生请求。这个有时限的启动器使用同一 DeepSeek 服务担任 Agent 和临时裁判，明确标记为调试结果，不用于正式评分器一致性验收。

小样本默认 200 步、Agent temperature 0.5、输出上限 16000 tokens、关闭 DeepSeek 思考、裁判 temperature 0、请求超时 90 秒、场景超时 300 秒。场景超时包含执行和评分；超时线程可能稍后导出 Valid，但该次原生汇总仍是失败。正式实验需要重新测量并冻结合理的超时配置，不能用迟到的轨迹改写汇总结果。

## ERL 公开协议重实现

`erl_memory.py` 从训练题首次运行轨迹提取经验，再为测试任务检索经验，输出场景到提示的映射。训练／测试 ID 和数据 revision 通过 manifest 核对。它尚未验证达到论文成绩。

```powershell
& $py prepare.py export --partition erl-train --capability execution --capability search
& $py prepare.py export --partition erl-test --capability execution --capability search
# 先用 run_react.py 对训练场景生成真实轨迹，再运行：
& $py erl_memory.py build --traces runs/erl-train --output runs/erl-memory.json
& $py erl_memory.py select --memory runs/erl-memory.json --scenarios data/scenarios/78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99/erl-test --output runs/erl-prompts.json
```

`build` 与 `select` 默认只检查输入并显示计划；实际生成需要 `--execute`。它们需要可访问默认模型快照的 OpenAI 兼容配置，不会自动使用 DeepSeek 小样本服务。将生成的映射通过 `run_react.py --system-prompt-map runs/erl-prompts.json` 传给测试运行。

## 公开案例与参考动作回放

```powershell
& $py prepare.py cases --revision 240ac47bfc62b24c934f95d014ffa5a3cab8b04c
& $py audit_cases.py
& $py porchestra.py
& $py replay_time_oracles.py
```

第一条下载 GAIA2-CLI 的公开案例供结构分析，不将其混作正式原生 GAIA2 数据。`audit_cases.py` 检查参考动作数量、依赖和参数。`porchestra.py` 从固定作者提交下载公开轨迹并复算统计；`replay_time_oracles.py` 使用该统计结果、manifest 及原生数据回放 8 道 Time 题。它们不调用真实模型，网络数据下载仍然必需。生成内容位于 `data/`、`results/`，不提交完整轨迹。

## 兼容范围

`run_react.py` 对 ARE 推理传输增加了计时、参数、200 步上限及错误记录。当前裁判请求明确使用 temperature 0，并会规范化 `[[true]]`／`[[false]]` 标记大小写；这些兼容处理仍须在正式原始组验收中与官方路径逐项对齐。本仓库没有宣称与原论文设置完全一致。

原 Llama 服务的准备步骤见 [deployment/llama_judge/README.md](deployment/llama_judge/README.md)。论文、数据与依赖来源：[GAIA2](https://arxiv.org/html/2602.11964v1)、[ARE](https://github.com/facebookresearch/meta-agents-research-environments)、[ERL](https://arxiv.org/html/2603.24639v2#A2)。

## JJ 上的 RSI 超时恢复

第 15 轮起，JJ 的 `run_series.py` 通过 [rsi_recovery.py](rsi_recovery.py) 调度冻结的 `execute.live`。每个计划单元对应一道题、一个条件和一次重复。DeepSeek 请求超时、连接中断或限流时，调度器将缺分尝试移到本轮的 `attempts/<run_id>/<序号>/`，保留原始轨迹、费用与重试原因。已启动的其他单元可以收尾。恢复时用同一份场景从头运行挂起单元，已写入 `episodes.jsonl` 的单元保持原结果。

恢复前查询 USTC 的 `/key/info`。首次退避 30 秒，连续等待时最长每 5 分钟查一次。日额度、3 小时额度、12 小时额度和本地各项剩余预算都能覆盖一次请求的最高预留时恢复，按可用额度开启并发。供应商重置日额度后，实验仍沿用原有累计支出。超时请求的潜在费用按单次最高预留单独记录，遇到账单异常或遗留的在途预留时暂停核对。

跨轮调用时，父进程持有 `campaign.lock`，传入预检和全部已结束轮次的目录。试运行传入首个配对块，随后传入全矩阵。控制器从已完成的单元中去重。

```python
import rsi_recovery
from rsi import plan

rsi_recovery.run(
    study,
    cells=plan.matrix(study),
    previous=previous_studies,
    workers=3,
    ceiling={"study": 24, "3h": 30, "12h": 70, "lifetime": 100},
)
```

`waiting.json` 保存等待原因和下次查询时刻。`retry.json` 保存每次暂停的时间、保守预留与最早恢复时刻。运行 `python -m unittest test_rsi_recovery` 可离线验证余额重置、并发收尾、按单元恢复和跨轮预算。
