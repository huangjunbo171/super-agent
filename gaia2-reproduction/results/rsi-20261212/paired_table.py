"""Export a compact per-block view. Empty = unplanned, NA = provider error."""

import csv
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

from next_round import BASE, CONTROL
from verify_campaign import CANDIDATE

NAMES = {"original": "original", CONTROL: "v4", BASE: "v8", CANDIDATE: "v9"}


def write_table(folder, out):
    data = json.loads((folder / "index-16.json").read_text())
    tasks = {x["id"]: x for group in data["cohorts"].values() for x in group}
    columns = [
        "round",
        "scenario",
        "capability",
        "repeat",
        *NAMES.values(),
        "v8_seen",
        "v9_seen",
        "v8_reply",
        "v9_reply",
        "retries",
        "rejected_tools",
    ]
    writer = csv.DictWriter(out, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for study in data["rounds"]:
        n = study["iteration"]
        detail = json.loads((folder / f"evidence-{n}.json").read_text())
        by_id = {r["run_id"]: r for r in detail}
        ledger = json.loads((folder / f"attempts-{n}.json").read_text())
        retries = Counter(e["run_id"] for e in ledger["attempts"])
        blocks = defaultdict(dict)
        for r in study["runs"]:
            blocks[(r["scenario"], r["repeat"])][r["skill"]] = r
        for (scenario, repeat), block in sorted(blocks.items()):
            row = dict(round=n, scenario=scenario, capability=tasks[scenario]["capability"], repeat=repeat)
            restarted = []
            rejects = []
            for skill, name in NAMES.items():
                if skill not in block:
                    continue
                r = block[skill]
                rid = r["run_id"]
                row[name] = "NA" if r["score"] is None else int(r["score"])
                if name in ("v8", "v9") and r["score"] is not None:
                    row[name + "_seen"] = int(r["body_seen"]) if r["body_seen"] is not None else "NA"
                    row[name + "_reply"] = r["reply"]
                if retries[rid]:
                    restarted.append(f"{name}={retries[rid]}")
                if r["score"] == 0:
                    rejects.append(name + "=" + by_id[rid]["unmatched"][0].split("__")[-1])
            row.update(retries=" ".join(restarted), rejected_tools=" ".join(rejects))
            writer.writerow(row)


if __name__ == "__main__":
    write_table(Path(__file__).resolve().parent, sys.stdout)
