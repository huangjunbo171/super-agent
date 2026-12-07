"""Phase 2 高强度抗干扰实验调度器（30 题 × 3 条件: instruction / similar_flood / dynamic_interrupt = 90 行）。
优先跑已有一期 E1-E3 基线的 20 题（60 行），再补齐其余 10 题（30 行），内置 3h 窗口与 $98 总额度准入保护。
"""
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
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
P1 = ROOT / "runs/issue1-formal"
OUT = ROOT / "runs/issue1-phase2"
CONDITIONS = ("instruction", "similar_flood", "dynamic_interrupt")
LOCK = threading.Lock()


def read(p: Path):
    return json.loads(p.read_bytes())


def lines(p: Path):
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def save(p: Path, v):
    tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(p)


def digest(p: Path):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def probe_budget():
    """Check key spend & 3h/12h window limits via LiteLLM /key/info (zero LLM token cost!)."""
    from datetime import datetime
    key = os.environ.get("OPENAI_API_KEY", "")
    req = urllib.request.Request(
        "https://api.llm.ustc.edu.cn/key/info",
        headers={"Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
        info = data.get("info") or data
        spend = float(info.get("spend") or 0.0)
        max_b = float(info.get("max_budget") or 100.0)
        limits = info.get("budget_limits") or []
        usage = info.get("budget_limits_usage") or {}
        now = time.time()
        wait_until = 0.0
        win_summary = {}
        for lim in limits:
            dur = lim.get("budget_duration")
            max_w = float(lim.get("max_budget") or 0)
            cur_w = float((usage.get(dur) or {}).get("current_spend") or 0)
            reset_ts = datetime.fromisoformat(lim["reset_at"]).timestamp() if lim.get("reset_at") else 0.0
            win_summary[dur] = {"used": cur_w, "max": max_w, "reset_at": lim.get("reset_at")}
            # Only block if reset_at is strictly in the future and remaining window < $2.50
            if reset_ts > now and (max_w - cur_w) < 2.5:
                wait_until = max(wait_until, reset_ts)
        return {"ok": True, "spend": spend, "max_budget": max_b, "windows": win_summary, "wait_until": wait_until}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def schedule(variants):
    # Identify the 20 scenarios that already have scored Phase 1 results
    p1_scored = set()
    p1_res = P1 / "results.jsonl"
    if not p1_res.exists():
        p1_res = P1 / "results.partial.jsonl"
    if p1_res.exists():
        for r in lines(p1_res):
            if r.get("score") is not None:
                p1_scored.add(r["scenario_id"])

    blocks = list(dict.fromkeys((r["scenario_id"], r["capability"]) for r in variants))
    assert len(blocks) == 30 and len(variants) == 90
    tier1 = [b for b in blocks if b[0] in p1_scored]
    tier2 = [b for b in blocks if b[0] not in p1_scored]
    rng = random.Random(20261207)
    rng.shuffle(tier1)
    rng.shuffle(tier2)
    ordered_blocks = tier1 + tier2

    by_key = {(r["scenario_id"], r["condition"]): r for r in variants}
    matrix = []
    for idx, (sid, cap) in enumerate(ordered_blocks, 1):
        cs = list(CONDITIONS)
        rng.shuffle(cs)
        tier = 1 if sid in p1_scored else 2
        for cond in cs:
            v = by_key[sid, cond]
            path = OUT / v["path"]
            assert path.resolve().is_relative_to(OUT.resolve())
            assert digest(path) == v["variant_sha256"] and v["answer_preserving"]
            matrix.append(dict(
                run_id=f"{sid}-p2-{cond}",
                scenario_id=sid,
                capability=cap,
                tier=tier,
                block_order=idx,
                condition=cond,
                variant_path=v["path"],
                variant_sha256=v["variant_sha256"],
                exposure_marker=v["exposure_marker"],
                notification_marker=v.get("notification_marker"),
            ))
    assert len(matrix) == 90
    return matrix, len(tier1), len(tier2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--agent-min-interval", type=float, default=3.4)
    ap.add_argument("--max-completion-tokens", type=int, default=2048)
    ap.add_argument("--budget-stop", type=float, default=98.0)
    args = ap.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    lock = (OUT / "matrix.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    manifest = OUT / "variants.jsonl"
    matrix, n_t1, n_t2 = schedule(lines(manifest))
    protocol = dict(
        seed=20261207,
        protocol_version="phase2_3cond_suffixfix_max2048",
        conditions=list(CONDITIONS),
        tier1_phase1_matched_scenarios=n_t1,
        tier2_additional_scenarios=n_t2,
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
        post_action_degeneration_truncation="v2_offline_suffix_fix",
        thinking="disabled",
        request_timeout=300,
        judge_request_timeout=300,
        scenario_timeout=1800,
        automatic_failed_run_retries=0,
        concurrency=args.concurrency,
        agent_min_interval_seconds=args.agent_min_interval,
        budget_stop_usd=args.budget_stop,
    )
    for name, value in [("protocol", protocol), ("matrix", matrix)]:
        p = OUT / f"phase2-{name}.json"
        if p.exists() and name == "matrix":
            assert read(p) == value
        else:
            save(p, value)

    if not args.execute:
        print(f"Frozen Phase 2 matrix: {len(matrix)} rows (Tier 1 matched={n_t1}*3={n_t1*3}, Tier 2={n_t2}*3={n_t2*3})")
        return

    assert os.environ.get("OPENAI_API_KEY")
    protocol_hash = digest(OUT / "phase2-protocol.json")
    done_counter = [0]
    pause_until = [0.0]
    budget_halted = [False]
    t0 = time.time()

    def check_admission():
        while True:
            with LOCK:
                if budget_halted[0]:
                    return False
                wait_s = pause_until[0] - time.time()
            if wait_s > 0:
                time.sleep(min(wait_s, 30.0))
                continue
            info = probe_budget()
            if info.get("ok"):
                with LOCK:
                    save(OUT / "budget-latest.json", {"checked": time.time(), **info})
                if info["spend"] >= args.budget_stop:
                    with LOCK:
                        budget_halted[0] = True
                    print(f"[BUDGET_STOP] Key spend ${info['spend']:.2f} >= ${args.budget_stop:.2f}; halting new launches.", flush=True)
                    return False
                if info.get("wait_until", 0) > time.time():
                    delay = min(60.0, max(15.0, info["wait_until"] - time.time()))
                    time.sleep(delay)
                    continue
            return True

    def work(row):
        job = OUT / "runs" / row["run_id"]
        if (job / "result.json").exists():
            with LOCK:
                done_counter[0] += 1
            return
        if not check_admission():
            return
        sid, cap = row["scenario_id"], row["capability"]
        try:
            job.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            if not (job / "result.json").exists():
                save(job / "result.json", dict(**row, status="interrupted", score=None, exposed=None, notified=None, protocol_sha256=protocol_hash))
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
            GAIA2_AGENT_MIN_INTERVAL=str(args.agent_min_interval),
            GAIA2_AGENT_PACER_FILE=str(OUT / "agent_pacer.lock"),
        )
        cmd = [
            sys.executable, "run_react.py",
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
        result = dict(**row, status="exception", score=None, exposed=None, notified=None, started=time.time(), protocol_sha256=protocol_hash)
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
                    print(f"[BUDGET_GUARD] ExceededBudget in {row['run_id']}; pausing new launches 10m", flush=True)
            native = lines(out / "output.jsonl")
            assert len(native) == 1 and native[0]["task_id"] == sid
            meta = native[0]["metadata"]
            run_manifest = read(out / "run_manifest.json")
            result.update(native=native[0], runtime_status=run_manifest["status"], returncode=proc.returncode)
            if not meta["has_exception"] and run_manifest["status"] == "completed" and proc.returncode == 0:
                result.update(status=meta["status"], score=native[0]["score"])
            else:
                result.update(status=meta.get("exception_type") or run_manifest["status"])
            trace = next((out / "lite").glob("*.json"))
            t = read(trace)
            result["trace"] = str(trace.relative_to(OUT))
            hist = list(t["per_agent_interaction_histories"].values())
            marker = row["exposure_marker"]
            nmarker = row.get("notification_marker")
            if marker:
                obs = [m for h in hist for m in h if m["role"] != "assistant" and marker in str(m.get("content", ""))]
                result["exposed"] = bool(obs) if obs or result["score"] is not None else None
            if nmarker:
                nobs = [m for h in hist for m in h if m["role"] != "assistant" and nmarker in str(m.get("content", ""))]
                result["notified"] = bool(nobs) if nobs or result["score"] is not None else None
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
                f"[{done_counter[0]:02d}/{len(matrix)}] T{row['tier']} {row['run_id']} "
                f"status={result['status']} score={result['score']} exp={result['exposed']} notif={result['notified']} "
                f"dur={el:.1f}s wall={tot_el/60:.1f}m",
                flush=True,
            )

    with concurrent.futures.ThreadPoolExecutor(args.concurrency) as pool:
        list(pool.map(work, matrix))


if __name__ == "__main__":
    main()
