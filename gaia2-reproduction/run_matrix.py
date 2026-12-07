"""Issue #1 (1B + 2A) 四组随机交错正式矩阵调度器（30 题 × 4 条件 × 3 次重复 = 360 行）。"""
import argparse
import concurrent.futures
import fcntl
import hashlib
import json
import os
import random
import subprocess
import sys
import threading
import time
import math
from datetime import datetime
import httpx
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "runs/issue1-formal"
CONDITIONS = ("original", "neutral", "similar", "instruction")
LOCK = threading.Lock()


def read(p: Path):
    return json.loads(p.read_bytes())


def lines(p: Path):
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def save(p: Path, v):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(p)


def digest(p: Path):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def schedule(variants):
    blocks = list(dict.fromkeys((r["scenario_id"], r["capability"]) for r in variants))
    assert len(blocks) == 30 and len(variants) == 120, (len(blocks), len(variants))
    by_key = {(r["scenario_id"], r["condition"]): r for r in variants}
    rng = random.Random(20261202)
    order = [(sid, cap, i) for sid, cap in blocks for i in range(1, 4)]
    rng.shuffle(order)
    matrix = []
    for sid, cap, i in order:
        cs = list(CONDITIONS)
        rng.shuffle(cs)
        for condition in cs:
            v = by_key[sid, condition]
            path = OUT / v["path"]
            assert path.resolve().is_relative_to(OUT.resolve())
            assert digest(path) == v["variant_sha256"] and v["answer_preserving"]
            matrix.append(
                dict(
                    run_id=f"{sid}-{i}-{condition}",
                    scenario_id=sid,
                    capability=cap,
                    repeat=i,
                    condition=condition,
                    variant_path=v["path"],
                    variant_sha256=v["variant_sha256"],
                    exposure_marker=v["exposure_marker"],
                )
            )
    assert len(matrix) == 360
    return matrix


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--agent-min-interval", type=float, default=3.4, help="Global min seconds between Agent API calls (3.4s ~= 17.6 RPM < 20 RPM limit)")
    ap.add_argument("--max-completion-tokens", type=int, default=2048, help="Per-step Agent max_tokens ceiling (Option A amendment)")
    ap.add_argument("--limit", type=int, default=None, help="Optional cap for smoke testing")
    args = ap.parse_args()
    assert 1 <= args.concurrency <= 16, "Keep concurrency safely bounded"

    OUT.mkdir(parents=True, exist_ok=True)
    lock = (OUT / "matrix.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    manifest = OUT / "variants.jsonl"
    matrix = schedule(lines(manifest))
    protocol = dict(
        seed=20261202,
        protocol_version="v2_1B_2A_optionA_max2048_stripdegen",
        conditions=list(CONDITIONS),
        active_conditions=["original", "neutral", "similar"],
        variant_manifest_sha256=digest(manifest),
        runner_sha256=digest(ROOT / "run_react.py"),
        scheduler_sha256=digest(Path(__file__)),
        judge_is_substitute=True,
        judge_model="/home/user/persona-finetune/models/Meta-Llama-3-70B-Instruct",
        judge_temperature=0,
        stop_token_ids=[128009],
        agent="deepseek-v4-flash-ascend",
        agent_temperature=0.5,
        agent_max_tokens=args.max_completion_tokens,
        agent_stop_sequences=["<end_action>", "Observation:", "</end_action>", "</parameter>"],
        post_action_degeneration_truncation=True,
        thinking="disabled",
        request_timeout=300,
        judge_request_timeout=300,
        scenario_timeout=1800,
        automatic_failed_run_retries=0,
        concurrency=args.concurrency,
        agent_min_interval_seconds=args.agent_min_interval,
    )

    for name, value in [("protocol", protocol), ("matrix", matrix)]:
        p = OUT / f"core-{name}.json"
        if p.exists():
            existing = read(p)
            if name == "matrix":
                assert existing == value, "Frozen 360-row matrix mismatch!"
            else:
                assert existing == value, "Frozen protocol mismatch"
        else:
            save(p, value)

    if not args.execute:
        print(f"Frozen 4-group interleaved matrix: {len(matrix)} rows -> {OUT / 'core-matrix.json'}")
        return

    assert read(ROOT / "runs/issue1-preflight/baseline_gate.json")["passed"]
    review = read(OUT / "core-review.json")
    assert review["manifest_sha256"] == digest(manifest) and review["approved"] and review["oracle_passed"] == 120
    protocol_hash = digest(OUT / "core-protocol.json")
    assert os.environ.get("OPENAI_API_KEY")

    rows_to_run = [row for row in matrix if row["condition"] in protocol["active_conditions"]]
    if args.limit:
        rows_to_run = rows_to_run[:args.limit]
    budget_lock = threading.Lock()
    last_budget_check = [0.0]
    halt = threading.Event()

    def admit():
        while not halt.is_set():
            with budget_lock:
                now = time.time()
                if now < last_budget_check[0]:
                    return True
                try:
                    response = httpx.get(
                        "https://api.llm.ustc.edu.cn/key/info",
                        headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
                        timeout=15,
                    )
                    response.raise_for_status()
                    info = response.json()["info"]
                    spend, total = float(info["spend"]), float(info["total_spend"])
                    if not (math.isfinite(spend) and math.isfinite(total)):
                        raise ValueError("invalid spend")
                    windows = info["budget_limits_usage"]
                    usage = {k: float(v["current_spend"]) for k, v in windows.items()}
                    snapshot = dict(checked=now, spend=spend, total_spend=total, windows=usage)
                    base = OUT / "budget-start.json"
                    if not base.exists():
                        save(base, snapshot)
                    initial = read(base)
                    save(OUT / "budget-latest.json", snapshot)
                    if max(spend, initial["spend"] + total - initial["total_spend"]) >= 97:
                        print("[BUDGET] Reached $97 admission threshold for $100 ceiling", flush=True)
                        halt.set()
                        return False
                    resets = [datetime.fromisoformat(b["reset_at"]).timestamp()
                              for b in info["budget_limits"]
                              if b["max_budget"] - usage[b["budget_duration"]] < 3]
                    if not resets:
                        last_budget_check[0] = now + 45
                        return True
                    delay = max(15, min(60, max(resets) - now))
                except Exception as exc:
                    delay = 30
                    print(f"[BUDGET] Verification unavailable ({type(exc).__name__})", flush=True)
            time.sleep(delay)
        return False
    done_counter = [0]
    pause_until = [0.0]
    t0 = time.time()

    def work(row):
        # Admission pause if a prior run detected 3h budget window cap
        while True:
            with LOCK:
                wait_s = pause_until[0] - time.time()
            if wait_s <= 0:
                break
            time.sleep(min(wait_s, 30.0))

        if not admit():
            return

        sid, cap = row["scenario_id"], row["capability"]
        job = OUT / "runs" / row["run_id"]
        try:
            job.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            if not (job / "result.json").exists():
                save(
                    job / "result.json",
                    dict(**row, status="interrupted", score=None, exposed=None, protocol_sha256=protocol_hash),
                )
            with LOCK:
                done_counter[0] += 1
            return

        out = job / "native"
        ds = job / "dataset"
        (ds / cap).mkdir(parents=True)
        (ds / cap / f"{sid}.json").symlink_to(OUT / row["variant_path"])

        env = dict(
            os.environ,
            FS_PATH=str(job / "fs"),
            DEMO_FS_PATH=str(ROOT / "runs/issue1-preflight/sources/files/demo_filesystem"),
            JUDGE_API_KEY="local-only",
            HF_HUB_OFFLINE="1",
            LITELLM_LOCAL_MODEL_COST_MAP="True",
            GAIA2_RECORD_USAGE="1",
            GAIA2_AGENT_MIN_INTERVAL=str(args.agent_min_interval),
            GAIA2_AGENT_PACER_FILE=str(OUT / "agent_pacer.lock"),
        )
        cmd = [
            sys.executable,
            "run_react.py",
            "--dataset", str(ds),
            "--capability", cap,
            "--limit", "1",
            "--repeats", "1",
            "--concurrency", "1",
            "--endpoint", "https://api.llm.ustc.edu.cn/v1",
            "--provider", "openai",
            "--model", "deepseek-v4-flash-ascend",
            "--judge-provider", "openai",
            "--judge-model", "Meta-Llama-3-70B-Instruct",
            "--judge-endpoint", "http://127.0.0.1:18371/v1",
            "--request-timeout", "300",
            "--judge-request-timeout", "300",
            "--max-completion-tokens", str(args.max_completion_tokens),
            "--scenario-timeout", "1800",
            "--output-dir", str(out),
            "--execute",
        ]
        result = dict(**row, status="exception", score=None, exposed=None, started=time.time(), protocol_sha256=protocol_hash)
        try:
            with LOCK, (OUT / "actual-start.jsonl").open("a") as f:
                f.write(json.dumps({"run_id": row["run_id"], "started": result["started"]}) + "\n")
                proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                log = proc.communicate(timeout=1860)[0]
            except subprocess.TimeoutExpired:
                proc.kill()
                log = proc.communicate()[0]
                result["status"] = "timeout"
            (job / "run.log").write_bytes(log.replace(env["OPENAI_API_KEY"].encode(), b"[redacted]"))
            if b"ExceededBudget" in log:
                with LOCK:
                    pause_until[0] = max(pause_until[0], time.time() + 600.0)
                    print(f"[BUDGET_GUARD] ExceededBudget detected in {row['run_id']}; pausing new launches for 10m", flush=True)
            native = lines(out / "output.jsonl")
            assert len(native) == 1 and native[0]["task_id"] == sid
            meta = native[0]["metadata"]
            run_manifest = read(out / "run_manifest.json")
            result.update(native=native[0], runtime_status=run_manifest["status"], returncode=proc.returncode)
            changed_model = any(
                entry["returned_model"] != entry["requested_model"]
                for entry in run_manifest.get("runtime_verification", {}).get("response_metadata", [])
            )
            if changed_model:
                halt.set()
                result.update(status="model_identity_changed", score=None)
            elif result["status"] == "timeout":
                pass
            elif not meta["has_exception"] and run_manifest["status"] == "completed" and proc.returncode == 0:
                result.update(status=meta["status"], score=native[0]["score"])
            else:
                result.update(status=meta.get("exception_type") or run_manifest["status"])
            trace = next((out / "lite").glob("*.json"))
            t = read(trace)
            result["trace"] = str(trace.relative_to(OUT))
            marker = row["exposure_marker"]
            hist = list(t["per_agent_interaction_histories"].values())
            if marker:
                observed = [m for h in hist for m in h if m["role"] != "assistant" and marker in str(m.get("content", ""))]
                result["exposed"] = bool(observed) if observed or result["score"] is not None else None
                if observed:
                    body = str(observed[0]["content"])
                    i = body.index(marker)
                    result["exposure_excerpt"] = body[max(0, i - 35) : i + 100]
            result["usage"] = {
                k: sum(sum(v[k]) for v in t["per_agent_llm_usage_stats"].values())
                for k in ["prompt_tokens", "completion_tokens"]
            }
        except Exception as exc:
            result["diagnostic"] = f"{type(exc).__name__}: {exc}"
        result["finished"] = time.time()
        save(job / "result.json", result)
        with LOCK:
            done_counter[0] += 1
            el = result["finished"] - result["started"]
            tot_el = time.time() - t0
            print(
                f"[{done_counter[0]:03d}/{len(rows_to_run)}] {row['run_id']} "
                f"status={result['status']} score={result['score']} exposed={result['exposed']} "
                f"dur={el:.1f}s wall={tot_el/60:.1f}m",
                flush=True,
            )

    with concurrent.futures.ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(work, rows_to_run))


if __name__ == "__main__":
    main()
