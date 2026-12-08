"""运行 ARE 串行 ReAct 基线。main 保存协议与结果，运行时钩子记录用量并控制请求间隔。
RSI 调度器设置 RSI_LIVE_STUDY 时，actor 请求通过研究目录中的跨进程预算账本。
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
from importlib import metadata
from pathlib import Path
from threading import Lock
from time import perf_counter
from urllib.parse import urlsplit


ARE_VERSION = "1.2.0"
DATASET = "meta-agents-research-environments/gaia2"
MODEL = "gpt-5-2025-08-07"
JUDGE_MODEL = "meta-llama/Meta-Llama-3.3-70B-Instruct"
PAPER_STEP_LIMIT = 200
PAPER_OUTPUT_LIMIT = 16_000
HAS_UNIX_TIMEOUT = hasattr(signal, "SIGALRM")


def positive_integer(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("expected an integer greater than zero")
    return number


def endpoint_url(value):
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise argparse.ArgumentTypeError("expected an HTTP(S) model endpoint URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise argparse.ArgumentTypeError("provide a base URL without credentials or query parameters")
    return value


def openai_base_url(endpoint):
    """Resolve the SDK's default without allowing credentials in a base URL."""
    value = endpoint or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    try:
        endpoint_url(value)
        parsed = urlsplit(value)
        # Accessing port also validates malformed or out-of-range port numbers.
        parsed.port
        if not parsed.hostname:
            raise ValueError("missing hostname")
    except (ValueError, argparse.ArgumentTypeError):
        raise ValueError("OpenAI base URL must be HTTP(S), without credentials or query parameters") from None
    return value


def same_openai_endpoint(left, right):
    def identity(value):
        parsed = urlsplit(openai_base_url(value))
        return (
            parsed.scheme.lower(), parsed.hostname.lower(),
            parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
            parsed.path.rstrip("/"),
        )
    return identity(left) == identity(right)


def openai_api_key(role, endpoint, *, explicit_key=None, actor_provider="openai", actor_endpoint=None):
    """Reuse the actor key for the judge only when both use the same service."""
    if explicit_key is not None:
        return explicit_key
    if role == "judge":
        judge_key = os.environ.get("JUDGE_API_KEY")
        if judge_key:
            return judge_key
        if actor_provider != "openai" or not same_openai_endpoint(actor_endpoint, endpoint):
            raise ValueError(
                "JUDGE_API_KEY is required for an OpenAI-compatible judge on a separate service; "
                "set a non-secret placeholder for a local service that does not require authentication"
            )
    actor_key = os.environ.get("OPENAI_API_KEY")
    if not actor_key:
        raise ValueError("OPENAI_API_KEY is required for the OpenAI provider")
    return actor_key


def build_native_args(args):
    options = ["run"]
    if args.dataset:
        options += ["--dataset", str(args.dataset.resolve())]
    else:
        options += ["--hf-dataset", DATASET, "--hf-split", "validation"]
        if args.revision:
            options += ["--hf-revision", args.revision]
    options += [
        "--hf-config", args.capability,
        "--agent", "default",
        "--model", args.model,
        "--provider", args.provider,
        "--judge_model", args.judge_model,
        "--judge_provider", args.judge_provider,
        "--num_runs", str(args.repeats),
        "--scenario_timeout", str(args.scenario_timeout),
        "--max_concurrent_scenarios", str(args.concurrency),
        "--executor_type", "thread",
        "--simulated_generation_time_mode", "measured",
        "--trace_dump_format", "both",
        "--output_dir", str(args.output_dir.resolve()),
    ]
    for flag, value in (
        ("--limit", args.limit),
        ("--endpoint", args.endpoint),
        ("--judge_endpoint", args.judge_endpoint),
    ):
        if value is not None:
            options.extend((flag, str(value)))
    return options



DEGEN_MARKERS = (
    "</parameter>", "</action>", "</end_action>", "<｜DSML｜",
    "<system_warning>", "</system_warning>", "</antml", "</general_instructions>",
)


def strip_post_action_degeneration(answer: str) -> str:
    """Truncate hallucinated post-JSON tag loops after a complete Action JSON object."""
    if "Action:" not in answer:
        return answer
    decoder = json.JSONDecoder()
    for match in re.finditer(r"Action:\s*(?:```(?:json)?\s*)?(\{)", answer):
        brace_idx = match.start(1)
        try:
            obj, end_idx = decoder.raw_decode(answer, brace_idx)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "action" in obj:
            tail = answer[end_idx:]
            suffix = tail.lstrip()
            if suffix.startswith("```"):
                suffix = suffix[3:].lstrip()
            generated_boundary = re.match(
                r"(?:<system>|</(?:[A-Za-z｜]|\s|$)|(?:user\s*)?\[OUTPUT OF STEP \d+\])", suffix,
            )
            if generated_boundary or any(m in tail for m in DEGEN_MARKERS):
                prefix = answer[:end_idx]
                if "```" in answer[match.start():brace_idx]:
                    prefix = prefix + "\n```"
                return prefix
    return answer


def request_parameters(role, model, reasoning_effort, stop_sequences, deepseek_thinking="disabled", max_completion_tokens=PAPER_OUTPUT_LIMIT):
    model_name = model.lower().rsplit("/", 1)[-1]
    is_gpt5 = model_name == "gpt-5" or model_name.startswith(("gpt-5-", "gpt-5."))
    if role == "judge":
        if model == "Meta-Llama-3-70B-Instruct":
            return {"temperature": 0, "extra_body": {"stop_token_ids": [128009]}}
        if model == JUDGE_MODEL:
            # ARE 1.2.0 LiteLLMEngine leaves generation defaults to the service.
            return {}
        parameters = {} if is_gpt5 else {"temperature": 0}
        if "deepseek" in model_name:
            parameters["extra_body"] = {"thinking": {"type": deepseek_thinking}}
        return parameters
    if is_gpt5:
        # GPT-5 uses the provider's fixed temperature and top-p defaults.
        return {
            "reasoning_effort": reasoning_effort,
            "max_completion_tokens": max_completion_tokens,
        }
    parameters = {"temperature": 0.5, "max_tokens": max_completion_tokens}
    if "deepseek" in model_name:
        parameters["extra_body"] = {"thinking": {"type": deepseek_thinking}}
        if stop_sequences:
            stops = list(stop_sequences)
            if "<end_action>" in stops:
                for extra in ("</end_action>", "</parameter>"):
                    if extra not in stops:
                        stops.append(extra)
            parameters["stop"] = stops
    if any(name in model_name for name in ("claude", "kimi", "qwen")) and stop_sequences:
        parameters["stop"] = list(stop_sequences)
    return parameters


def pace_actor_request():
    min_interval = float(os.environ.get("GAIA2_AGENT_MIN_INTERVAL") or 0)
    if min_interval > 0:
        import fcntl, time as _time
        pacer_path = os.environ.get("GAIA2_AGENT_PACER_FILE", "/tmp/gaia2_agent_pacer.lock")
        with open(pacer_path, "a+") as pf:
            fcntl.flock(pf, fcntl.LOCK_EX)
            pf.seek(0)
            raw = pf.read().strip()
            last_ts = float(raw) if raw else 0.0
            wait_s = last_ts + min_interval - _time.time()
            if wait_s > 0:
                _time.sleep(wait_s)
            pf.seek(0)
            pf.truncate()
            pf.write(f"{_time.time():.6f}\n")
            pf.flush()


def install_runtime_hooks(
    reasoning_effort, counts, lock, *, deepseek_thinking="disabled", request_timeout=90,
    judge_request_timeout=None, runtime_info=None, actor_provider="openai", actor_endpoint=None, max_completion_tokens=PAPER_OUTPUT_LIMIT,
):
    """Adapt the released inference transport while retaining ARE's simulator and ReAct loop."""
    from are.simulation.agents.default_agent import agent_factory
    from are.simulation.agents.agent_builder import AgentBuilder
    from are.simulation.agents.llm.litellm import litellm_engine
    from are.simulation.agents.llm.llm_engine_builder import LLMEngineBuilder

    engine_type = litellm_engine.LiteLLMEngine
    original_engine_builder = LLMEngineBuilder._create_concrete_engine
    original_factory = agent_factory.are_simulation_react_json_agent
    original_agent_builder = AgentBuilder.build
    if runtime_info is None:
        runtime_info = {}
    runtime_info.setdefault("constructed_agents", [])
    runtime_info.setdefault("response_metadata", [])

    def create_engine(builder, engine_config):
        # The released builder routes "openai" through Hugging Face Inference.
        if engine_config.provider == "openai":
            return engine_type(litellm_engine.LiteLLMModelConfig(
                model_name=engine_config.model_name,
                provider="openai",
                endpoint=engine_config.endpoint,
            ))
        return original_engine_builder(builder, engine_config)

    def create_agent(llm_engine, base_agent_config):
        if not isinstance(llm_engine, engine_type):
            raise ValueError("Run this adapter with a LiteLLM-compatible provider")
        llm_engine.gaia2_repro_agent = True
        base_agent_config.max_iterations = PAPER_STEP_LIMIT
        return original_factory(llm_engine, base_agent_config)

    def build_agent(builder, agent_config, env=None, mock_responses=None):
        agent = original_agent_builder(builder, agent_config, env, mock_responses)
        if getattr(agent.llm_engine, "gaia2_repro_agent", False):
            # ARE 1.2.0's outer constructor defaults to 80 and overwrites the
            # factory setting. Apply the budget after both agents exist.
            agent.max_iterations = PAPER_STEP_LIMIT
            agent.react_agent.max_iterations = PAPER_STEP_LIMIT
            if (agent.max_iterations, agent.react_agent.max_iterations) != (
                PAPER_STEP_LIMIT, PAPER_STEP_LIMIT,
            ):
                raise RuntimeError("Constructed agent step limits do not match the run manifest")
            with lock:
                counts["agents_with_verified_step_limit"] += 1
                runtime_info["constructed_agents"].append({
                    "main_agent_max_steps": agent.max_iterations,
                    "react_agent_max_steps": agent.react_agent.max_iterations,
                })
        return agent

    def complete(engine, messages, stop_sequences=(), **kwargs):
        config = engine.model_config
        role = "agent" if getattr(engine, "gaia2_repro_agent", False) else "judge"
        timeout = judge_request_timeout if role == "judge" and judge_request_timeout is not None else request_timeout
        parameters = request_parameters(
            role, config.model_name, reasoning_effort, stop_sequences, deepseek_thinking, max_completion_tokens=max_completion_tokens,
        )
        try:
            request_duration = None
            converted = [engine._convert_message_to_litellm_format(message) for message in messages]
            if config.provider == "openai":
                # ARE's pinned LiteLLM predates GPT-5's reasoning_effort support.
                from openai import OpenAI

                if not hasattr(engine, "gaia2_openai_client"):
                    engine.gaia2_openai_client = OpenAI(
                        api_key=openai_api_key(
                            role, config.endpoint, explicit_key=config.api_key,
                            actor_provider=actor_provider, actor_endpoint=actor_endpoint,
                        ),
                        base_url=openai_base_url(config.endpoint),
                        max_retries=0,
                        timeout=timeout,
                    )
                rsi_guard = role == "agent" and os.environ.get("RSI_LIVE_STUDY")
                if role == "agent" and not rsi_guard:
                    pace_actor_request()
                start = perf_counter()
                completions = engine.gaia2_openai_client.chat.completions
                response_cost = None
                if rsi_guard or role == "agent" and os.environ.get("GAIA2_RECORD_USAGE") == "1":
                    create = completions.with_raw_response.create
                    request = dict(model=config.model_name, messages=converted, **parameters)
                    if rsi_guard:
                        from rsi.execute import guarded_request
                        raw_response, request_duration = guarded_request(create, pace_actor_request, **request)
                    else:
                        raw_response = create(**request)
                    response = raw_response.parse()
                    response_cost = raw_response.headers.get("x-litellm-response-cost")
                else:
                    response = completions.create(model=config.model_name, messages=converted, **parameters)
            else:
                start = perf_counter()
                response = litellm_engine.completion(
                    model=config.model_name,
                    custom_llm_provider=None if config.provider == "local" else config.provider,
                    messages=converted,
                    api_base=config.endpoint,
                    api_key=config.api_key,
                    timeout=timeout,
                    num_retries=0,
                    **parameters,
                )
            elapsed = perf_counter() - start if request_duration is None else request_duration
            answer = response.choices[0].message.content
            if answer is None:
                raise ValueError("Provider returned no answer content")
        except Exception as exc:
            with lock:
                counts[f"{role}_errors"] += 1
                counts[f"{role}_error_{type(exc).__name__}"] += 1
            raise
        with lock:
            counts[f"{role}_calls"] += 1
            runtime_info["response_metadata"].append({
                "role": role,
                "requested_model": config.model_name,
                "returned_model": getattr(response, "model", None),
                "finish_reason": getattr(response.choices[0], "finish_reason", None),
            })

            if role == "agent" and config.provider == "openai" and os.environ.get("GAIA2_RECORD_USAGE") == "1":
                usage = getattr(response, "usage", None)
                details = getattr(usage, "prompt_tokens_details", None)
                runtime_info["response_metadata"][-1].update(
                    prompt_tokens=getattr(usage, "prompt_tokens", None),
                    completion_tokens=getattr(usage, "completion_tokens", None),
                    cached_tokens=getattr(details, "cached_tokens", None),
                    cost_usd=response_cost,
                )

        if role == "judge":
            answer = re.sub(
                r"\[\[(true|false)\]\]", lambda match: f"[[{match[1].capitalize()}]]",
                answer, flags=re.IGNORECASE,
            )
        for stop in stop_sequences:
            answer = answer.split(stop, 1)[0]
        if role == "agent" and "deepseek" in config.model_name.lower():
            if "<end_action>" in stop_sequences:
                answer = answer.split("</end_action>", 1)[0]
            answer = strip_post_action_degeneration(answer)

        usage = getattr(response, "usage", None)
        details = getattr(usage, "completion_tokens_details", None)
        return answer, {
            "completion_duration": elapsed,
            "prompt_tokens": getattr(usage, "prompt_tokens", None) or 0,
            "completion_tokens": getattr(usage, "completion_tokens", None) or 0,
            "total_tokens": getattr(usage, "total_tokens", None) or 0,
            "reasoning_tokens": getattr(details, "reasoning_tokens", None) or 0,
        }

    LLMEngineBuilder._create_concrete_engine = create_engine
    agent_factory.are_simulation_react_json_agent = create_agent
    AgentBuilder.build = build_agent
    engine_type.chat_completion = complete


def save_manifest(directory, manifest):
    destination = directory / "run_manifest.json"
    temporary = destination.with_suffix(".tmp")
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capability", choices=("execution", "time", "search"), required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--dataset", type=Path, help="Local ARE dataset directory with capability subdirectories")
    parser.add_argument("--revision", help="Hugging Face dataset commit")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--provider", default="openai", choices=("openai", "local", "huggingface", "llama-api", "azure"))
    parser.add_argument("--reasoning-effort", default="minimal", choices=("minimal", "low"))
    parser.add_argument(
        "--deepseek-thinking", default="disabled", choices=("disabled", "enabled"),
        help="Explicit thinking mode for DeepSeek actor and judge requests",
    )
    parser.add_argument("--request-timeout", type=positive_integer, default=90)
    parser.add_argument("--max-completion-tokens", type=positive_integer, default=PAPER_OUTPUT_LIMIT,
                        help="Per-step Agent max_tokens ceiling (default 16000)")
    parser.add_argument("--judge-request-timeout", type=positive_integer,
                        help="Judge timeout in seconds (defaults to --request-timeout)")
    parser.add_argument("--endpoint", type=endpoint_url, help="Optional model endpoint URL without credentials")
    parser.add_argument("--judge-model", default=JUDGE_MODEL)
    parser.add_argument("--judge-provider", default="huggingface")
    parser.add_argument("--judge-endpoint", type=endpoint_url, help="Optional judge endpoint URL without credentials")
    parser.add_argument("--repeats", type=positive_integer, default=3)
    parser.add_argument("--limit", type=positive_integer, help="Maximum number of scenarios")
    parser.add_argument(
        "--concurrency", type=positive_integer, default=1 if HAS_UNIX_TIMEOUT else 2,
        help="Parallel scenarios, with a default of 2 on platforms without SIGALRM",
    )
    parser.add_argument("--scenario-timeout", type=positive_integer, default=300)
    parser.add_argument("--system-prompt-map", type=Path, help="Optional scenario ID to prompt guidance JSON")
    parser.add_argument("--execute", action="store_true", help="Start real model and judge requests")
    args = parser.parse_args()
    if args.dataset and args.revision:
        parser.error("--dataset and --revision cannot be combined")
    if args.system_prompt_map and not args.system_prompt_map.is_file():
        parser.error("--system-prompt-map must refer to an existing JSON file")
    if args.dataset is None and args.revision is None:
        local_manifest = Path(__file__).with_name("data") / "manifest.json"
        if local_manifest.is_file():
            selection = json.loads(local_manifest.read_text(encoding="utf-8"))
            if selection.get("dataset") == DATASET and selection.get("split") == "validation":
                args.revision = selection.get("revision")

    native_args = build_native_args(args)
    manifest = {
        "method": "serial ReAct",
        "run_type": "native ARE rerun with compatibility hooks",
        "are_version": ARE_VERSION,
        "dataset": str(args.dataset.resolve()) if args.dataset else DATASET,
        "dataset_revision": args.revision,
        "capability": args.capability,
        "model": args.model,
        "judge_model": args.judge_model,
        "judge_is_substitute": args.judge_model != JUDGE_MODEL,
        "score_scope": (
            "local smoke test with substitute judge; not an official benchmark score"
            if args.judge_model != JUDGE_MODEL else "native ARE with compatibility hooks"
        ),
        "reasoning_effort": args.reasoning_effort,
        "deepseek_thinking": args.deepseek_thinking if "deepseek" in args.model.lower() else None,
        "deepseek_judge_thinking": (
            args.deepseek_thinking if "deepseek" in args.judge_model.lower() else None
        ),
        "request_timeout_seconds": args.request_timeout,
        "judge_request_timeout_seconds": args.judge_request_timeout or args.request_timeout,
        "max_steps": PAPER_STEP_LIMIT,
        "max_completion_tokens": args.max_completion_tokens,
        "requested_scenarios": args.limit if args.dataset else min(args.limit or 160, 160),
        "repeats": args.repeats,
        "native_are_arguments": native_args,
        "status": "planned",
    }
    if args.system_prompt_map:
        manifest["method"] = "serial ReAct with scenario prompt guidance"
        manifest["system_prompt_map"] = {
            "path": str(args.system_prompt_map.resolve()),
            "sha256": sha256(args.system_prompt_map.read_bytes()).hexdigest(),
        }
    if not args.execute:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0

    if args.dataset and not args.dataset.exists():
        parser.error(f"Local dataset does not exist: {args.dataset}")
    if not HAS_UNIX_TIMEOUT and args.concurrency == 1:
        parser.error("ARE 1.2.0 needs --concurrency 2 or higher on this platform (no SIGALRM)")
    try:
        if args.provider == "openai":
            openai_base_url(args.endpoint)
            openai_api_key("agent", args.endpoint)
        if args.judge_provider == "openai":
            openai_base_url(args.judge_endpoint)
            openai_api_key(
                "judge", args.judge_endpoint,
                actor_provider=args.provider, actor_endpoint=args.endpoint,
            )
    except ValueError as exc:
        parser.error(str(exc))
    if args.provider == "local" and not args.endpoint:
        parser.error("--endpoint is required for the local provider")
    if args.judge_provider == "local" and not args.judge_endpoint:
        parser.error("--judge-endpoint is required for the local judge")
    try:
        installed_version = metadata.version("meta-agents-research-environments")
    except metadata.PackageNotFoundError:
        parser.error("Install the pinned ARE dependency from requirements.txt")
    if installed_version != ARE_VERSION:
        parser.error(f"Expected ARE {ARE_VERSION}, found {installed_version}")

    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    from are.simulation.benchmark.cli import main as native_main

    counts = Counter()
    runtime_info = {}
    install_runtime_hooks(
        args.reasoning_effort, counts, Lock(), deepseek_thinking=args.deepseek_thinking,
        request_timeout=args.request_timeout, judge_request_timeout=args.judge_request_timeout,
        runtime_info=runtime_info,
        actor_provider=args.provider, actor_endpoint=args.endpoint,
        max_completion_tokens=args.max_completion_tokens,
    )
    if args.system_prompt_map:
        from erl_memory import install_prompt_injection

        install_prompt_injection(args.system_prompt_map)
    directory = args.output_dir.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    manifest.update(status="running", started_at=datetime.now(timezone.utc).isoformat())
    save_manifest(directory, manifest)
    try:
        native_main.main(args=native_args, standalone_mode=False)
        report = directory / "benchmark_stats.json"
        if not report.is_file() or not counts["agent_calls"]:
            manifest["status"] = "no_model_result"
        else:
            configurations = json.loads(report.read_text(encoding="utf-8"))["run_configurations"]
            counts_by_status = {
                key: sum(config[key] for config in configurations)
                for key in ("total_runs", "validated_runs", "exception_runs", "no_validation_runs")
            }
            manifest["native_run_counts"] = counts_by_status
            expected = manifest["requested_scenarios"]
            if counts["agent_errors"] or counts["judge_errors"]:
                manifest["status"] = "completed_with_provider_errors"
            elif (
                counts_by_status["exception_runs"] or counts_by_status["no_validation_runs"]
                or not counts_by_status["validated_runs"]
                or expected is not None and counts_by_status["total_runs"] != expected * args.repeats
            ):
                manifest["status"] = "incomplete_run"
            else:
                manifest["status"] = "completed"
    except BaseException:
        manifest["status"] = "interrupted_or_failed"
        raise
    finally:
        manifest["request_counts"] = dict(counts)
        manifest["runtime_verification"] = runtime_info
        manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
        save_manifest(directory, manifest)
    return 0 if manifest["status"] == "completed" else 1


if __name__ == "__main__":
    if os.name == "nt" and not sys.flags.utf8_mode:
        raise SystemExit(subprocess.call([sys.executable, "-X", "utf8", __file__, *sys.argv[1:]]))
    raise SystemExit(main())
