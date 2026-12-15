"""Read-only check of native run files and portable paired analysis for rounds 13–16."""

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from rsi import archive as a
from rsi import audit_results as review
from rsi import plan
from rsi.audit_results import require

from next_round import ACTOR, BASE, CONTROL, select

PROTOCOL = "532bb6619c7df907386f055c9bc2635c245d8c610c86368c758d13572bdcc681"
JUDGE = "Meta-Llama-3-70B-Instruct"
SIZES = {13: 32, 14: 32, 15: 24, 16: 48}
COHORT = {13: "discovery", 14: "discovery", 15: "replication", 16: "confirmation"}


def collect(root, through):
    review.STUDIES = [f"round-{i}" for i in range(13, through + 1)]
    index = review.extract(root)
    for i, study in enumerate(index, 13):
        folder = root / study["study"]
        final = a.read(folder / "complete.json")
        require((root / f"live{i}.exit").read_text().strip() == "0", study["study"])
        require(len(study["runs"]) == final["live"] == SIZES[i], "matrix size")
        require(not a.read(folder / "budget.json")["reserved"] and not study["reserved"], "reservations")
        require(sum(r["score"] is not None for r in study["runs"]) == final["native_scored"], "scores")
        cells = {"live-" + row["variant_id"]: row for row in plan.matrix(folder)}
        require(len(cells) == SIZES[i] and cells.keys() == {r["run_id"] for r in study["runs"]}, "coverage")
        study["iteration"] = i
        study["calls"] = check_models(folder, study["runs"])
        for r in study["runs"]:
            r["repeat"] = cells[r["run_id"]]["repeat"]
        study["results"] = final["results"]
    preflight = a.read(root / "preflight-cost/budget.json")
    require(not preflight["reserved"] and math.isclose(preflight["spent"], 0.00003), "preflight")
    return dict(
        rounds=index,
        cohorts=a.read(root / "cohorts-v3.json"),
        selection=a.read(root / "selection.json") if through >= 15 else None,
        comparison=a.read(root / "comparison.json") if through >= 14 else None,
        preflight=preflight["spent"],
    )


def check_models(folder, runs):
    counts = Counter()
    for r in runs:
        path = folder / "runs" / r["run_id"] / "native/run_manifest.json"
        if not path.exists() and r["score"] is None:
            counts["missing_manifest"] += 1
            continue
        manifest = a.read(path)
        require((manifest["model"], manifest["judge_model"]) == (ACTOR, JUDGE), r["run_id"])
        for call in manifest["runtime_verification"]["response_metadata"]:
            name = {"agent": ACTOR, "judge": JUDGE}[call["role"]]
            require(call["requested_model"] == call["returned_model"] == name, r["run_id"])
            counts[name] += 1
    return dict(counts)


def contrast(blocks, baseline, variant):
    # Require a scored original on the same task, even for direct treatment comparisons.
    group = []
    for block in blocks.values():
        if all(block[key]["score"] is not None for key in ("original", baseline, variant)):
            group.append((block[baseline], block[variant]))
    if not group:
        return {"pairs": 0}
    stats = review.stats(group)
    stats["baseline_success"] = stats.pop("original")
    stats["variant_success"] = stats.pop("variant")
    return stats


def summarize(data):
    total = data["preflight"]
    result = {}
    cohorts = data["cohorts"]
    require(len({x["id"] for tasks in cohorts.values() for x in tasks}) == 32, "cohort separation")
    require(1 <= len(data["rounds"]) <= 4, "round count")
    for i, study in enumerate(data["rounds"], 13):
        require(study["iteration"] == i and study["study"] == f"round-{i}", "sequence")
        total += study["spent"]
        require(study["reserved"] == 0 and 0 <= study["spent"] <= 24 and total <= 100, "budget")
        runs = study["runs"]
        require(len(runs) == SIZES[i], "run count")
        blocks = defaultdict(dict)
        keys = {"original", BASE}
        if i == 14:
            candidate = data["comparison"]["candidate"]
            keys |= {CONTROL, candidate}
        if i >= 15:
            keys = {"original", CONTROL, data["selection"]["selected"]}
        for r in runs:
            require(r["protocol"] == PROTOCOL, "protocol")
            require(r["score"] == {"success": 1, "failed": 0}.get(r["status"]), "status")
            block = blocks[r["pair_id"]]
            require(r["skill"] not in block, "duplicate treatment")
            block[r["skill"]] = r
        expected = {(x["id"], n) for x in cohorts[COHORT[i]] for n in range(1, 3 if i == 13 else 2)}
        require(len(blocks) == len(expected) and all(b.keys() == keys for b in blocks.values()), "block")
        for k in keys:
            require({(b[k]["scenario"], b[k]["repeat"]) for b in blocks.values()} == expected, k)
        groups = defaultdict(list)
        for c, v in review.pairs(runs):
            require(c["repeat"] == v["repeat"], "mismatched repeat")
            groups[v["skill"]].append(
                dict(control_id=c["run_id"], scenario=c["scenario"], control=c["score"], variant=v["score"])
            )
        if i == 14 and data["selection"] is not None:
            require(select(groups, candidate) == data["selection"], "frozen selection")
        stats = {}
        for k in sorted(keys - {"original"}):
            item = contrast(blocks, "original", k)
            saved = study["results"].get(k, {"pairs": 0})
            require(item["pairs"] == saved["pairs"], "paired count")
            if item["pairs"]:
                require(all(item[f] == saved[f] for f in ("drops", "gains", "tasks")), "pair effects")
                require(math.isclose(item["task_delta"], saved["task_delta"], abs_tol=0.000001), "delta")
            stats[k] = item
        result[i] = dict(status=dict(Counter(r["status"] for r in runs)), vs_original=stats)
        if i >= 15:
            result[i]["vs_v4"] = contrast(blocks, CONTROL, data["selection"]["selected"])
    return dict(spent_usd=round(total, 8), rounds=result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--through", type=int, choices=SIZES)
    mode.add_argument("--index", type=Path)
    args = parser.parse_args()
    data = collect(Path.cwd(), args.through) if args.through else a.read(args.index)
    stats = summarize(data)
    print(json.dumps(data if args.through else stats, indent=2, sort_keys=True))
