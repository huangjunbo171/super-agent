"""Print a candidate Linux/WSL vLLM command; never install, download or launch."""
import argparse
import json
import shlex

MODEL = "meta-llama/Llama-3.3-70B-Instruct"
REVISION = "6f6073b423013f6a7d4d9f39144961bfbfbc386b"
ARE_NAME = "meta-llama/Meta-Llama-3.3-70B-Instruct"


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tensor-parallel-size", type=positive, required=True)
    parser.add_argument("--max-model-len", type=positive, default=32768)
    parser.add_argument("--port", type=positive, default=8001)
    args = parser.parse_args()
    if args.tensor_parallel_size not in (1, 2, 4, 8):
        parser.error("choose 1, 2, 4 or 8 after inspecting the GPUs")
    if args.max_model_len > 131072:
        parser.error("context exceeds model's published 128K limit")
    if args.port > 65535:
        parser.error("port must be <= 65535")
    command = [
        "vllm", "serve", MODEL,
        "--revision", REVISION, "--tokenizer-revision", REVISION,
        "--served-model-name", ARE_NAME,
        "--dtype", "bfloat16",
        "--tensor-parallel-size", str(args.tensor_parallel_size),
        "--max-model-len", str(args.max_model_len),
        "--max-num-seqs", "1", "--gpu-memory-utilization", "0.9",
        "--host", "127.0.0.1", "--port", str(args.port),
        "--generation-config", "auto",
    ]
    print(json.dumps({
        "status": "prepared_not_executed",
        "model_repository": MODEL,
        "model_revision": REVISION,
        "served_model_name": ARE_NAME,
        "weight_dtype": "bfloat16", "quantized": False,
        "requirements": [
            "Verify live GPU/RAM/disk and Linux/WSL2 CUDA first",
            "Select and record a compatible vLLM/PyTorch/CUDA version before installation",
            "HF account must already have access to this gated model",
            "Record chat template and effective generation defaults before benchmark use",
            "Check actual judge prompt plus response fits the context; never silently truncate",
        ],
        "command": command,
        "linux_shell_command": shlex.join(command),
        "note": "Printing this command performs no network request. Running it later may download ~140GB of weights; GPU feasibility is not established by this template.",
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
