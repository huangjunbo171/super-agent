"""Run a frozen Qoder/GAIA2 matrix, keeping private traces outside Git."""

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from prepare_qoder_gaia2 import ROOT
from rsi import archive, plan
from rsi.audit_results import require, response, stats

MODEL = "DeepSeek-Flash"
JUDGE = "Meta-Llama-3-70B-Instruct"


def cell_result(job, cell, steps, edits):
    result = dict(cell, score=None, reply=None, credits=None, are_tool_calls=None, status="incomplete")
    native = job / "native"
    manifest_path = native / "run_manifest.json"
    if not manifest_path.exists():
        return result
    manifest = archive.read(manifest_path)
    calls = manifest.get("runtime_verification", {}).get("response_metadata", [])
    actor = [call for call in calls if call["role"] == "agent"]
    judge = [call for call in calls if call["role"] == "judge"]
    result.update(
        credits=round(sum(call["credits"] for call in actor), 9) if actor else None,
        are_tool_calls=sum(call["are_tool_calls"] for call in actor),
        actor_turns=len(actor),
        judge_calls=len(judge),
        returned_models=sorted({call["returned_model"] for call in actor}),
        errors={k: v for k, v in manifest.get("request_counts", {}).items() if "_error_" in k},
    )
    output = native / "output.jsonl"
    if manifest["status"] != "completed" or not output.is_file():
        result["status"] = manifest["status"]
        return result
    (row,) = list(archive.lines(output))
    if (
        row["task_id"] != cell["scenario"]
        or row["metadata"].get("has_exception")
        or row["score"] not in (0, 1)
    ):
        return result
    (trace,) = (native / "hf").glob("*.json")
    events = archive.read(trace)["completed_events"]
    actions = [
        e for e in events if e["event_type"] == "AGENT" and not (e.get("metadata") or {}).get("exception")
    ]
    if not any((e.get("action") or {}).get("function") == "send_message_to_user" for e in actions):
        raise ValueError("Missing final answer event")
    markers = [edit["body_marker"] for edit in edits if edit.get("body_marker")]
    returns = [str((e.get("metadata") or {}).get("return_value", "")) for e in actions]
    result.update(
        score=int(row["score"]),
        reply=response(events, steps, edits),
        status="success" if row["score"] else "failed",
        body_seen=any(marker in observation for marker in markers for observation in returns)
        if markers
        else None,
        completed_actions=dict(
            Counter(f"{e['action']['app']}.{e['action']['function']}" for e in actions if e.get("action"))
        ),
    )
    if row["score"] == 0:
        reason = row["metadata"].get("rationale") or ""
        result["unmatched_tools"] = re.findall(r"tool name:\s*([A-Za-z0-9_]+)", reason)
    return result


def run_cell(root, cell, judge_endpoint, steps, edits):
    folder = root / "private"
    cell_id = cell["cell_id"]
    job = folder / "runs" / cell_id
    dataset = folder / "datasets" / cell_id
    scenario = dataset / cell["capability"] / (cell["scenario"] + ".json")
    if archive.h256(scenario.read_bytes()) != cell["scene_sha256"]:
        raise ValueError("Scenario differs from frozen matrix")
    job.mkdir(parents=True, exist_ok=True)
    result_path = job / "result.json"
    with archive.locked(job / "execution.lock"):
        if result_path.exists():
            return archive.read(result_path)
        # Adopt a complete pilot run produced by the same bridge entry point.
        if not (job / "native").exists() and not (job / "launched").exists():
            (job / "launched").touch(exist_ok=False)
            command = [
                sys.executable,
                str(ROOT / "qoder_are_bridge.py"),
                "--execute",
                "--dataset",
                str(dataset),
                "--output-dir",
                str(job / "native"),
                "--capability",
                cell["capability"],
                "--limit",
                "1",
                "--repeats",
                "1",
                "--concurrency",
                "1",
                "--model",
                MODEL,
                "--endpoint",
                "http://127.0.0.1:9/v1",
                "--judge-provider",
                "openai",
                "--judge-model",
                JUDGE,
                "--judge-endpoint",
                judge_endpoint,
                "--request-timeout",
                "300",
                "--judge-request-timeout",
                "300",
                "--scenario-timeout",
                "1800",
            ]
            env = dict(
                os.environ,
                DEMO_FS_PATH=str(folder / "demo_filesystem"),
                FS_PATH=str(job / "fs"),
                HF_HUB_OFFLINE="1",
                HF_DATASETS_OFFLINE="1",
                LITELLM_LOCAL_MODEL_COST_MAP="True",
                OPENAI_API_KEY="unused",
                JUDGE_API_KEY="local-only",
            )
            with (job / "job.log").open("w") as log:
                completed = subprocess.run(
                    command, cwd=job, env=env, stdout=log, stderr=subprocess.STDOUT, check=False
                )
            archive.save(job / "exit.json", completed.returncode)
        result = cell_result(job, cell, steps, edits)
        archive.save(result_path, result)
        return result


def summarize(rows):
    grouped = {}
    identifiers = {row["cell_id"] for row in rows}
    require(len(identifiers) == len(rows), "one row per cell")
    conditions = {}
    for row in rows:
        group = grouped.setdefault(row["scenario"], {})
        condition = row["condition"]
        require(condition not in group, "one score per condition and task")
        require(row["score"] == {"success": 1, "failed": 0}.get(row["status"]), "score and status")
        group[condition] = row
        conditions.setdefault(condition, Counter())[row["status"]] += 1
    comparisons = {}
    for name in sorted({row["condition"] for row in rows} - {"original"}):
        paired = []
        for block in grouped.values():
            original, other = block.get("original"), block.get(name)
            if original and other and original["score"] is not None and other["score"] is not None:
                paired.append(
                    (dict(original, run_id=original["cell_id"]), dict(other, run_id=other["cell_id"]))
                )
        if paired:
            comparisons[name] = stats(paired)
    return {
        "status": dict(Counter(row["status"] for row in rows)),
        "terminal": len(rows),
        "reported_credits": round(sum(row["credits"] or 0 for row in rows), 9),
        "cells_with_reported_credits": sum(row["credits"] is not None for row in rows),
        "comparisons": comparisons,
        "by_condition": {condition: dict(counts) for condition, counts in conditions.items()},
    }


if __name__ == "__main__":
    from prepare_qoder_gaia2 import PREVIOUS, TRANSFORM_SEED, VARIANTS
    from rsi.transforms import build

    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--contacts", action="store_true", help="Use the frozen contact-directory experiment")
    parser.add_argument("--judge-endpoint", default="http://127.0.0.1:18372/v1")
    parser.add_argument("--limit", type=int, help="Limit the campaign to its first N frozen cells")
    parser.add_argument("--workers", type=int, choices=(1, 2, 3), default=1)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.contacts:
        from qoder_contacts import MARKER, matrix

        # Regenerate and compare all frozen inputs before any session is opened.
        matrix(root)
    else:
        inventory = plan.load_skills(ROOT / "rsi/skills")
        key = VARIANTS[-1]
        inventory[key] = archive.read(PREVIOUS / "library" / key[0] / (key[1] + ".json"))

    def run(cell):
        condition = cell["condition"]
        if args.contacts:
            edits = [{"body_marker": MARKER}] if condition == "archived_directory" else []
            return run_cell(root, cell, args.judge_endpoint, [], edits)
        steps = plan.expand(inventory, tuple(condition.split("/"))) if condition != "original" else []
        base = archive.read(root / "private/sources" / cell["capability"] / (cell["scenario"] + ".json"))
        _, edits = build(base, steps, TRANSFORM_SEED)
        return run_cell(root, cell, args.judge_endpoint, steps, edits)

    rows = []
    cells = archive.read(root / "matrix.json")[: args.limit]
    require(
        all((cell.get("study") == "qoder-contacts-v1") == args.contacts for cell in cells),
        "select --contacts for the contact-directory matrix",
    )
    with archive.locked(root / "campaign.lock"), ThreadPoolExecutor(args.workers) as pool:
        for start in range(0, len(cells), args.workers):
            wave = list(pool.map(run, cells[start : start + args.workers]))
            rows.extend(wave)
            archive.save(root / "results.json", rows)
            archive.save(root / "summary.json", summarize(rows))
            for row in wave:
                print(row["cell_id"][:12], row["status"], row["credits"], flush=True)
            if any(row["score"] is None and not row.get("actor_turns") for row in wave):
                raise SystemExit("Qoder bridge or provider failed before producing a final answer")
