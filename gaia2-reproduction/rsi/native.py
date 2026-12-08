"""ARE 1.2.0 原生回放适配器。replay 隔离场景目录，核查 oracle 轨迹，再以完整和
缺一项的轨迹调用原生 judge。子进程仅从按协议及完整输入寻址的已验证答案缓存读取语义判定。
"""

import ast
import copy
import os
import re
import subprocess
import sys
import tempfile
from functools import lru_cache
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

from .archive import ROOT, fingerprint, lines, read, save
from .diagnose import args
from .transforms import Unsupported


@lru_cache(maxsize=4096)
def _file_digest(path, size, mtime, ctime):
    with path.open("rb") as stream:
        digest = sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def runtime_identity():
    dist = distribution("meta-agents-research-environments")
    checker = Path(dist.locate_file("are/simulation/validation"))

    def tree(root, pattern):
        entries = {}
        for path in sorted(root.rglob(pattern)):
            if path.is_file():
                stat = path.stat()
                entries[str(path.relative_to(root))] = _file_digest(
                    path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
                )
        if not entries:
            raise Unsupported(f"Empty or missing runtime input: {root}")
        return fingerprint(entries)

    fs = os.environ.get("DEMO_FS_PATH")
    return dict(
        are_version=dist.version,
        checker_sha256=tree(checker, "*.py"),
        filesystem_sha256=tree(Path(fs), "*") if fs else None,
    )


def checker_main():
    from are.simulation.agents.llm.litellm.litellm_engine import LiteLLMEngine
    from are.simulation.benchmark.cli import main

    cache = read(Path(os.environ["RSI_CHECKER_CACHE"]))

    def cached(engine, messages, stop_sequences=(), **kwargs):
        key = fingerprint(
            dict(
                protocol=os.environ["RSI_PROTOCOL"],
                messages=messages,
                stops=list(stop_sequences),
                kwargs=kwargs,
            )
        )
        if key not in cache:
            Path(os.environ["RSI_CACHE_MISS"]).write_text(key)
            raise RuntimeError(f"Missing verified semantic input {key}")
        return cache[key], None

    LiteLLMEngine.chat_completion = cached
    main()


def replay_args(event, past_returns):
    values = args(event)
    for name, value in values.items():
        match = re.fullmatch(r"\{\{([^{}]+)\}\}", value.strip()) if isinstance(value, str) else None
        if match:
            source, *keys = match[1].split(".")
            if source not in past_returns:
                raise ValueError("Unresolved oracle event reference: " + source)
            metadata = past_returns[source]
            value = metadata.get("return_value")
            if value is None or metadata.get("exception"):
                raise ValueError("Missing native result for oracle reference: " + source)
            if metadata.get("return_value_type") != "str" and isinstance(value, str):
                try:
                    value = ast.literal_eval(value)
                except (ValueError, SyntaxError) as exc:
                    raise Unsupported("Unsupported native return type for reference: " + source) from exc
            for key in keys:
                value = value[key]
        values[name] = None if value == "" else value
    return values


def replay(scene, capability, protocol, cache=None):
    try:
        installed = version("meta-agents-research-environments")
    except PackageNotFoundError:
        raise Unsupported("ARE 1.2.0 is required for native replay") from None
    if installed != "1.2.0":
        raise Unsupported("ARE version differs from frozen protocol")
    from replay_time_oracles import complete_replay, extract_scenario, read_results

    if any(
        "filesystem" in str(app.get("class_name", "")).lower() for app in scene["apps"]
    ) and not os.environ.get("DEMO_FS_PATH"):
        raise Unsupported("The filesystem scenario needs its pinned DEMO_FS_PATH export")
    sid = scene["metadata"]["definition"]["scenario_id"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cache_path = root / "cache.json"
        save(cache_path, read(cache) if cache and cache.exists() else {})
        env = dict(
            os.environ,
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            HF_DATASETS_OFFLINE="1",
            LITELLM_LOCAL_MODEL_COST_MAP="True",
            RSI_CHECKER_CACHE=str(cache_path),
            RSI_PROTOCOL=protocol,
            FS_PATH=str(root / "fs"),
            RSI_CACHE_MISS=str(root / "miss"),
        )

        def invoke(name, payload, command):
            ds, out = root / name / "dataset", root / name / "out"
            save(ds / capability / (sid + ".json"), payload)
            cmd = [
                sys.executable,
                "-m",
                "rsi.native",
                command,
                "--dataset",
                str(ds),
                "--hf-config",
                capability,
                "--model",
                "mock",
                "--model_provider",
                "mock",
                "--judge_model",
                "mock",
                "--judge_provider",
                "mock",
                "--max_concurrent_scenarios",
                "1",
                "--executor_type",
                "thread",
                "--scenario_timeout",
                "90",
                "--trace_dump_format",
                "both",
                "--output_dir",
                str(out),
            ]
            if command == "run":
                cmd.extend(["--num_runs", "1", "--oracle"])
            try:
                proc = subprocess.run(cmd, env=env, cwd=ROOT, capture_output=True, timeout=150)
            except subprocess.TimeoutExpired as exc:
                raise Unsupported(f"ARE {name} replay timed out") from exc
            if (root / "miss").exists():
                raise Unsupported(
                    "Exact semantic checker input awaits verified verdict: " + (root / "miss").read_text()
                )
            if proc.returncode or not (out / "output.jsonl").exists():
                log = (proc.stdout + proc.stderr).decode(errors="replace")
                problem = re.search(r"Failed to preprocess scenario [^:]+: ([^\n\x1b]+)", log)
                if problem:
                    raise ValueError(f"ARE {name} rejected {sid}: {problem[1]}")
                raise RuntimeError(f"ARE {name} produced no usable result (exit {proc.returncode})")
            (result,) = lines(out / "output.jsonl")
            if result["task_id"] != sid or result["metadata"].get("has_exception"):
                raise ValueError(f"Invalid native {name} result")
            return out, result

        out, result = invoke("oracle", scene, "run")
        case = extract_scenario(scene, sid, set())
        read_results(out, [case])
        if not complete_replay(case):
            raise ValueError("Incomplete native oracle replay")
        trace = read(Path(result["trace_id"]))
        completed = trace["completed_events"]
        positions = {e["event_id"]: i for i, e in enumerate(completed)}
        offsets = {}
        definitions = {
            e["event_id"]: e for e in scene["events"] if e["event_type"] in ("USER", "ENV", "AGENT")
        }
        past_returns = {}
        for i, observed in enumerate(completed):
            eid = observed["event_id"]
            if eid not in definitions:
                continue
            e = definitions[eid]
            actual = {k: None if v == "" else v for k, v in args(observed).items()}
            if (
                observed["event_type"] != e["event_type"]
                or actual != replay_args(e, past_returns)
                or any(observed["action"][k] != e["action"][k] for k in ("app", "function"))
                or any(positions[p] >= i for p in e["dependencies"])
            ):
                raise ValueError("Native action or dependency mismatch: " + eid)
            past_returns[eid] = observed.get("metadata") or {}
            if e["event_type"] == "ENV" and e["dependencies"] and e.get("event_relative_time") is not None:
                delivery = observed["event_time"] - max(
                    completed[positions[p]]["event_time"] for p in e["dependencies"]
                )
                offsets[e["event_id"]] = delivery
                if abs(delivery - e["event_relative_time"]) > 1e-5:
                    raise ValueError("Native delivery time differs from serialized event graph")
        if definitions.keys() != past_returns.keys():
            raise ValueError("Missing required native actions")
        writes = [e for e in scene["events"] if e.get("class_name") == "OracleEvent"]
        if not writes:
            raise Unsupported("Missing oracle checker control")
        # The judge receives the original oracle definitions and two different completed logs.
        positive = dict(scene, completed_events=completed)
        _, good = invoke("positive", positive, "judge")
        negative = copy.deepcopy(positive)
        required = next((e for e in writes if e["action"]["function"] != "send_message_to_user"), writes[-1])
        del negative["completed_events"][positions[required["event_id"]]]
        _, bad = invoke("negative", negative, "judge")
        if good.get("score") != 1 or bad.get("score") != 0:
            raise ValueError("Native checker controls disagree")
        return dict(
            engine="ARE " + installed,
            runtime_identity=runtime_identity(),
            positive=good["score"],
            negative=bad["score"],
            input_sha256=fingerprint(positive),
            negative_input_sha256=fingerprint(negative),
            delivery_offsets_s=offsets,
            replay_events=case["logged_events"],
        )


if __name__ == "__main__":
    checker_main()
