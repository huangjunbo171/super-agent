# Llama 裁判部署准备

本目录只提供硬件预检和启动命令模板，没有安装环境、下载权重或启动服务。实际部署前应先确认目标机器可连接并有足够资源。

`inspect_lab.ps1` 在目标 Windows 机器上只读查询 GPU、内存、磁盘与 WSL 状态。可传 `-OutputPath` 保存新报告；不会覆盖已有报告。不要把硬件报告或连接凭据提交到公开仓库。

```powershell
.\inspect_lab.ps1 -OutputPath .\lab-preflight.json
python prepare_server.py --tensor-parallel-size 2 --max-model-len 32768
```

第二条只打印 Linux／WSL 下的 vLLM 命令，不检查硬件可行性。并行卡数和上下文长度只是模板参数，必须按实际机器、裁判输入和可用显存调整。

权重来自 `meta-llama/Llama-3.3-70B-Instruct`，固定 revision `6f6073b423013f6a7d4d9f39144961bfbfbc386b`；服务名称使用 ARE 的 `meta-llama/Meta-Llama-3.3-70B-Instruct` 别名。BF16 权重约 141 GB，还需要 KV cache 与运行时空间。是否可运行不能仅凭电脑被称为“工作站”判断。

连接后依次核查硬件与已有缓存、模型访问权限、Linux／WSL CUDA 环境，然后锁定 vLLM／PyTorch／CUDA 版本。模板使用模型仓库的 generation config；必须记录其有效默认值，并与裁判请求参数、chat template、上下文上限一起完成一致性验收。不要静默截断输入；量化版本需要单独标记，不能直接视为原精度裁判。

本地服务绑定 `127.0.0.1`，供 OpenAI 兼容接口访问。运行器选择 `--judge-provider openai` 和对应的 `--judge-endpoint`，独立设置 `JUDGE_API_KEY`；无认证的回环服务也应使用单独的占位凭据，避免复用其他服务的密钥。

验收先使用原生 `build_llm_checkers` 的提示词和解析，对正确、错误的合成输入检查判定，再对保存的真实轨迹复评分。两个合成例通过只证明基本接口兼容，不代表正式原始组已通过。

来源：[官方模型](https://huggingface.co/meta-llama/Llama-3.3-70B-Instruct)、[vLLM GPU 安装说明](https://docs.vllm.ai/en/stable/getting_started/installation/gpu/)、[OpenAI 兼容服务](https://docs.vllm.ai/en/stable/serving/online_serving/openai_compatible_server/)。
