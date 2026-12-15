"""Read-only trace checks for completed rounds. Export counts and field names only."""

import argparse
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from rsi import archive as a
from rsi.audit_results import require, response


def actions(events, event_type):
    groups = defaultdict(list)
    for e in events:
        if event_type == "oracle":
            if e.get("class_name") != "OracleEvent":
                continue
        elif e["event_type"] != "AGENT" or (e.get("metadata") or {}).get("exception"):
            continue
        action = e.get("action") or {}
        if action.get("function"):
            key = (action["app"], action["function"])
            groups[key].append({x["name"]: x["value"] for x in action["args"]})
    return groups


def differences(oracle, observed):
    out = []
    for (app, tool), expected in sorted(oracle.items()):
        got = observed.get((app, tool), [])
        item = dict(app=app, tool=tool, expected=len(expected), observed=len(got))
        other_apps = {name: len(rows) for (name, fn), rows in observed.items() if fn == tool and name != app}
        if other_apps and len(got) < len(expected):
            item["same_tool_other_apps"] = other_apps
        if len(expected) == len(got) == 1:
            left, right = expected[0], got[0]
            item["different_fields"] = sorted(
                k
                for k in left.keys() | right.keys()
                if k not in left or k not in right or left[k] != right[k]
            )
        out.append(item)
    return out


def inspect_round(folder):
    final = a.read(folder / "complete.json")
    live = [r for r in a.rows(folder, "episodes") if r.get("transport") == "live"]
    require(len(live) == final["planned"] == final["live"], "incomplete")
    out = []
    for r in sorted(live, key=lambda row: row["run_id"]):
        native = folder / "runs" / r["run_id"] / "native"
        item = dict(
            run_id=r["run_id"],
            scenario=r["scenario_id"],
            repeat=r["repeat"],
            skill="/".join(filter(None, (r["skill_id"], r["version"]))),
            score=r["score"],
        )
        if r["score"] is None:
            item["status"] = r["status"]
            if (native / "run_manifest.json").exists():
                counts = a.read(native / "run_manifest.json")["request_counts"]
                item["errors"] = {
                    k: v
                    for k, v in counts.items()
                    if re.fullmatch(r"(agent|judge)_error_\w+", k) and isinstance(v, int)
                }
        else:
            (trace,) = (native / "hf").glob("*.json")
            data = a.read(trace)
            require(data["metadata"]["definition"]["scenario_id"] == r["scenario_id"], r["run_id"])
            completed = data["completed_events"]
            item["reply"] = response(completed, r["steps"], r["edits"])
            item["annotated"] = Counter(x[0] for e in r["edits"] for x in e.get("annotated", []))
            item["actions"] = differences(actions(data["events"], "oracle"), actions(completed, "agent"))
            if r["score"] == 0:
                (output,) = a.rows(native, "output")
                reason = output["metadata"].get("rationale") or ""
                item["unmatched"] = re.findall(r"tool name:\s*([A-Za-z0-9_]+)", reason)
                item["tool_judge_reject"] = "reason: tool judge reject" in reason
        out.append(item)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("number", type=int, choices=range(13, 17))
    args = parser.parse_args()
    print(json.dumps(inspect_round(Path(f"round-{args.number}")), sort_keys=True, indent=2))
