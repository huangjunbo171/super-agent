"""Verify and re-tabulate the public Qoder/GAIA2 archive with the standard library."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from prepare_qoder_gaia2 import ROOT, VARIANTS
from rsi import archive
from rsi.audit_results import require
from run_qoder_gaia2 import summarize

CONDITIONS = {"original", *("/".join(v) for v in VARIANTS)}


def verify(folder):
    protocol = archive.read(folder / "protocol.json")
    matrix_path = folder / "matrix.json"
    require(archive.h256(matrix_path.read_bytes()) == protocol["matrix_sha256"], "matrix digest")
    rows = archive.read(folder / "results.json")
    matrix = archive.read(matrix_path)
    require(len(matrix) == len(rows) == protocol["cells"] == 64, "complete matrix")
    tasks = defaultdict(set)
    for expected, actual in zip(matrix, rows, strict=True):
        row = dict(expected)
        cell_id = row.pop("cell_id")
        require(cell_id == archive.fingerprint(row), "cell digest")
        require(all(actual[k] == v for k, v in expected.items()), "result matches frozen cell")
        tasks[row["scenario"]].add(row["condition"])
        if actual["score"] is not None:
            require(actual["returned_models"] == [protocol["returned_model"]], "model identifier")
            require(actual["credits"] is not None and actual["credits"] >= 0, "credit usage")
            require(
                actual["completed_actions"].get("AgentUserInterface.send_message_to_user", 0) >= 1,
                "final answer delivered",
            )
    require(len(tasks) == 16 and all(v == CONDITIONS for v in tasks.values()), "paired coverage")
    require(Counter(row["capability"] for row in matrix) == {"execution": 32, "search": 32}, "capability mix")
    historical = archive.read(ROOT / "results/rsi-20261212/index-16.json")
    old = {
        (e["scenario"], e["skill"]): e["score"]
        for r in historical["rounds"]
        if r["iteration"] == 16
        for e in r["runs"]
    }
    require({task for task, _ in old} == tasks.keys(), "same historical tasks")
    new = {(r["scenario"], r["condition"]): r["score"] for r in rows}
    comparison = {}
    for condition in sorted(CONDITIONS & {condition for _, condition in old}):
        keys = [(task, condition) for task in sorted(tasks)]
        pairs = [(old[k], new[k]) for k in keys if old[k] is not None and new[k] is not None]
        comparison[condition] = dict(
            common=len(pairs),
            prior_success=sum(a for a, _ in pairs),
            qoder_success=sum(b for _, b in pairs),
            prior_only=sum(a > b for a, b in pairs),
            qoder_only=sum(b > a for a, b in pairs),
        )
    return {"summary": summarize(rows), "historical_descriptive": comparison}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    print(json.dumps(verify(p.parse_args().directory), indent=2, sort_keys=True))
