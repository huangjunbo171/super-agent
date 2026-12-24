"""Recompute native paired outcomes from the redacted ARE evidence (Python 3.10+)."""

import json
import sys
from collections import defaultdict
from decimal import Decimal
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def summarize(data, prefix="H"):
    grouped = defaultdict(dict)
    traces = set()
    total = Decimal(0)
    for row in data["rows"]:
        label = row["label"]
        arm = row["condition"]
        require(
            arm in ("original", "wide", "close") and arm not in grouped[label],
            "duplicate or unknown arm",
        )
        require(row["trace_sha256"] not in traces, "duplicate trace")
        traces.add(row["trace_sha256"])
        require(
            row["score"] in (0, 1) and row["calls"] > 0,
            "missing native score or agent response",
        )
        total += Decimal(str(row["cost"]))
        grouped[label][arm] = row
    summarised = []
    known = {}
    for label, arms in sorted(grouped.items()):
        require(len(arms) == 3, "incomplete triple")
        triple = [arms[k] for k in ("original", "wide", "close")]
        for key in ("phase", "seed", "scenario", "runner"):
            require(len({r[key] for r in triple}) == 1, "mixed inputs")
        hashes = tuple(r["scene_sha256"] for r in triple)
        require(len(set(hashes)) == 3, "identical arms")
        scores = [r["score"] for r in triple]
        drop = scores == [1, 1, 0] and all(r["replies"] == 1 for r in triple)
        rec = {
            "label": label,
            "seed": triple[0]["seed"],
            "scores": scores,
            "drop": drop,
        }
        if label.startswith(prefix):
            a, b, c = triple
            require(a["scenario"] == "scenario_universe_27_h8ur1b", "wrong task")
            require([r["truth"] for r in triple] == ["2024/08/06"] * 3, "ground truth")
            require(
                a["keyword_date"]
                == b["keyword_date"]
                == a["truth"]
                != c["keyword_date"],
                "keyword contrast",
            )
            rec["keyword_path"] = (
                drop
                and a["correct_in_reply"]
                and b["correct_in_reply"]
                and c["ordered"]
                and c["title_search"]
                and c["first_hit_visible"]
                and c["keyword_event_visible"]
                and c["keyword_in_reply"]
                and not c["correct_in_reply"]
                and "AgentUserInterface__send_message_to_user" in c["unmatched"]
            )
            known[label] = (rec, hashes)
        summarised.append(rec)
    fixed = sorted(k for k in known if k[len(prefix) :].isdigit())
    fresh = sorted(k for k in known if k.startswith(prefix + "X"))
    require(len(known) == len(fixed) + len(fresh), "invalid replicate")
    require(
        fixed == [f"{prefix}{i + 1:02d}" for i in range(len(fixed))], "skipped repeat"
    )
    require(len({known[k][1] for k in fixed}) <= 1, "fixed inputs changed")
    if fresh:
        require(bool(fixed), "no fixed trials")
        selection = [fixed[0], *fresh]
        require(
            len({known[k][0]["seed"] for k in selection}) == len(selection),
            "repeated seed",
        )
        for i in [1, 2]:
            require(
                len({known[k][1][i] for k in selection}) == len(selection),
                "reused variant",
            )
        require(len({known[k][1][0] for k in selection}) == 1, "original changed")
    hits = sum(known[k][0]["drop"] for k in fixed)
    passes = (len(fixed) == 3 and hits == 3) or (len(fixed) == 5 and hits >= 4)
    extra = sum(known[k][0]["drop"] for k in fresh)
    return {
        "pairs": summarised,
        "response_cost": round(float(total), 9),
        "snapshot_ledger_all_rules": data["spent"],
        "fixed": [hits, len(fixed)],
        "fresh": [extra, len(fresh)],
        "passed": passes and extra == len(fresh) == 2,
        "path_count": sum(r["keyword_path"] for r, h in known.values()),
    }


if __name__ == "__main__":
    path = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else Path(__file__).with_name("evidence.json")
    )
    print(json.dumps(summarize(json.loads(path.read_text()), *sys.argv[2:]), indent=2))
