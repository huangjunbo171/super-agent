"""Launch a bounded native GAIA2 smoke run using an environment-provided API key.

Set OPENAI_API_KEY (or USTC_API_KEY for the existing gateway). OPENAI_BASE_URL
and GAIA2_MODEL optionally configure the service; CLI options take precedence.
The actor and temporary judge use the same service and credential in this helper.
"""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from hashlib import sha256
from threading import Timer
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
ENDPOINT = "https://api.llm.ustc.edu.cn/v1"
MODEL = "deepseek-v4-flash-ascend"


def endpoint_url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise argparse.ArgumentTypeError("Expected an HTTP(S) model endpoint")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise argparse.ArgumentTypeError("Provide an endpoint without credentials or query parameters")
    return value


def read_api_key():
    for variable in ("OPENAI_API_KEY", "USTC_API_KEY"):
        value = os.environ.get(variable, "").strip()
        if value:
            return value
    raise ValueError("Set OPENAI_API_KEY or USTC_API_KEY before using --execute")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capability", choices=("execution", "search"), required=True)
    parser.add_argument("--filesystem-revision", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--endpoint", type=endpoint_url, default=os.environ.get("OPENAI_BASE_URL") or ENDPOINT)
    parser.add_argument("--model", default=os.environ.get("GAIA2_MODEL") or MODEL)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.filesystem_revision):
        parser.error("Expected a pinned filesystem commit SHA")
    dataset = ROOT / "data" / "local_smoke_20261202"
    cases = sorted((dataset / args.capability).glob("*.json"))
    if len(cases) != 2:
        parser.error("Expected exactly two prepared native scenarios")
    destination = args.output_dir.resolve()
    if not destination.is_relative_to(ROOT / "runs"):
        parser.error("Smoke run output must be under this project's runs directory")
    if destination.exists():
        parser.error("Output already exists; use a fresh directory")
    command = [
        sys.executable, "-X", "utf8", "-u", str(ROOT / "run_react.py"),
        "--capability", args.capability, "--dataset", str(dataset),
        "--model", args.model, "--provider", "openai", "--endpoint", args.endpoint,
        "--judge-model", args.model, "--judge-provider", "openai", "--judge-endpoint", args.endpoint,
        "--deepseek-thinking", "disabled", "--request-timeout", "90",
        "--limit", "2", "--repeats", "1", "--concurrency", "2",
        "--scenario-timeout", "300", "--output-dir", str(destination),
    ]
    record = {
        "execution_host": "local", "type": "original_group_smoke_only",
        "temporary_deepseek_judge_authorized": True, "official_score": False,
        "main_dataset_revision": "78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99",
        "filesystem_revision": args.filesystem_revision,
        "runner_sha256": sha256((ROOT / "run_react.py").read_bytes()).hexdigest(),
        "scenario_file_sha256": {p.name: sha256(p.read_bytes()).hexdigest() for p in cases},
        "command_without_credentials": command,
        "wall_clock_limit_seconds": 900,
        "status": "planned",
    }
    if not args.execute:
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    try:
        key = read_api_key()
    except ValueError as exc:
        parser.error(str(exc))
    child_env = os.environ.copy()
    child_env["OPENAI_API_KEY"] = key
    child_env["PYTHONUTF8"] = "1"
    child_env["DEMO_FS_PATH"] = (
        "hf://datasets/meta-agents-research-environments/gaia2_filesystem@"
        + args.filesystem_revision + "/demo_filesystem"
    )
    child_env["FS_PATH"] = str(ROOT / "data" / "local_smoke_fs_cache")
    destination.parent.mkdir(parents=True, exist_ok=True)
    record_path = destination.with_suffix(".launch.json")
    log_path = destination.with_suffix(".console.log")
    if record_path.exists() or log_path.exists():
        parser.error("Launch records already exist; use a fresh directory")
    command.append("--execute")
    record.update(status="running")
    record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with log_path.open("x", encoding="utf-8") as log:
        process = subprocess.Popen(
            command, cwd=ROOT, env=child_env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        expired = []

        def stop_on_deadline():
            if process.poll() is None:
                expired.append(True)
                process.kill()

        timer = Timer(record["wall_clock_limit_seconds"], stop_on_deadline)
        timer.daemon = True
        timer.start()
        try:
            for line in process.stdout:
                safe = re.sub(r"sk-[A-Za-z0-9_-]{8,}", "[REDACTED]", line.replace(key, "[REDACTED]"))
                log.write(safe)
                log.flush()
                print(safe, end="", flush=True)
            code = process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()
                process.wait()
    record.update(
        status="deadline_exceeded" if expired else ("completed" if code == 0 else "failed"),
        returncode=code,
    )
    record_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return code or (1 if expired else 0)


if __name__ == "__main__":
    raise SystemExit(main())
