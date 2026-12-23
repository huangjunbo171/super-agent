"""Extract minimal evidence from native traces, or re-tabulate a public archive offline."""

import argparse
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median

from qoder_contacts import (
    ARMS,
    ID_PATTERN,
    MAIL_SUFFIX,
    MARKER,
    ORDER_SEED,
    PRIOR,
    WIDTH,
    apps,
    blocks,
    reads,
    summary,
)
from rsi import archive
from rsi.audit_results import require
from run_qoder_gaia2 import JUDGE, MODEL, cell_result, summarize


def inspect(job, cell, scene, result):
    native = job / "native"
    manifest = archive.read(native / "run_manifest.json")
    require(archive.read(job / "exit.json") == 0 and manifest["status"] == "completed", "native exit")
    require(manifest["are_version"] == "1.2.0" and manifest["max_steps"] == 200, "native settings")
    require(manifest["model"] == MODEL and manifest["judge_model"] == JUDGE, "native models")
    calls = manifest["runtime_verification"]["response_metadata"]
    judges = [c for c in calls if c["role"] == "judge"]
    require(all(c["returned_model"] == JUDGE for c in judges), "judge model")
    require(len(judges) == manifest["request_counts"].get("judge_calls", 0), "judge accounting")
    edits = [{"body_marker": MARKER}] if cell["condition"] == "archived_directory" else []
    require(
        cell_result(job, cell, [], edits) == result == archive.read(job / "result.json"), "native result"
    )
    (trace,) = (native / "hf").glob("*.json")
    events = archive.read(trace)["completed_events"]
    directory = list(apps(scene)["Contacts"]["contacts"])
    width = apps(scene)["Contacts"]["view_limit"]
    pages, lookups = set(), set()
    offsets = []
    for method, args, text in reads(events):
        ids = ID_PATTERN.findall(text)
        if method == "get_contacts":
            offset = int(args.get("offset", 0))
            require(ids == directory[offset : offset + width], "returned page IDs")
            offsets.append(offset)
            pages.update(ids)
        else:
            lookups.update(ids)
    agents = [e for e in events if e["event_type"] == "AGENT" and e.get("action")]

    def answers(items):
        return [
            arg["value"]
            for e in items
            if (e.get("action") or {}).get("function") == "send_message_to_user"
            for arg in e["action"]["args"]
            if arg["name"] == "content"
        ]

    oracle = answers(e for e in scene["events"] if e.get("class_name") == "OracleEvent")
    exact = bool(oracle) and answers(agents) == oracle
    if not judges:
        require(exact and cell["capability"] == "search" and result["score"] == 1, "native exact match")
    probe = None
    if cell["scenario"].endswith(("_pepb8u", "_wdqp0w")):
        from qoder_contacts import evidence_check, load_app

        cards = list(load_app(scene).contacts.values())
        visible = [c for c in cards if c.contact_id in pages | lookups]
        probe = evidence_check(scene, cell["scenario"][-6:], cards, visible)
    marker = sum(MARKER in str((e.get("metadata") or {}).get("return_value", "")) for e in agents)
    mentions = Counter()
    exceptions = Counter()
    for event in agents:
        a = event["action"]
        if (event.get("metadata") or {}).get("exception"):
            exceptions[a["function"]] += 1
        if MAIL_SUFFIX in json.dumps(a.get("args")).lower():
            mentions["reply" if a["function"] == "send_message_to_user" else "tool"] += 1
    require(bool(marker) == bool(result["body_seen"]), "archive exposure")
    return {
        "target_probe": probe,
        "exact_answer": exact,
        "records": len(directory),
        "offsets": offsets,
        "paged": len(pages),
        "with_lookup": len(pages | lookups),
        "marked_returns": marker,
        "old_mail_tool": mentions["tool"],
        "old_mail_reply": mentions["reply"],
        "tool_exceptions": dict(exceptions),
    }


def extract(root):
    rows = []
    for cell, result in zip(
        archive.read(root / "matrix.json"), archive.read(root / "results.json"), strict=True
    ):
        private = root / "private"
        scene = (
            private / "datasets" / cell["cell_id"] / cell["capability"] / (cell["scenario"] + ".json")
        )
        require(archive.h256(scene.read_bytes()) == cell["scene_sha256"], "input digest")
        evidence = inspect(private / "runs" / cell["cell_id"], cell, archive.read(scene), result)
        rows.append({**result, "contacts": evidence})
    return rows


def protocol(matrix):
    previous = archive.read(PRIOR / "protocol.json")
    del previous["transform_seed"]
    return {
        **previous,
        "cells": 48,
        "order_seed": ORDER_SEED,
        "matrix_sha256": archive.h256(matrix.read_bytes()),
        "conditions": list(ARMS),
        "page_size": WIDTH,
        "control_page_size": 10,
        "transport_note": "Session-scoped SSH relay for encrypted Qoder traffic",
    }


def verify(folder):
    path = folder / "matrix.json"
    require(archive.read(folder / "protocol.json") == protocol(path), "protocol")
    rows = archive.read(folder / "results.json")
    cells = archive.read(path)
    require(len(rows) == len(cells) == 48, "48 cells")
    expected = [(task, arm) for task, arms in blocks() for arm in arms]
    for (task, arm), cell, row in zip(expected, cells, rows, strict=True):
        key = dict(cell)
        digest = key.pop("cell_id")
        require(digest == archive.fingerprint(key), "cell ID")
        require(all(row[k] == v for k, v in cell.items()), "cell identity")
        require(
            cell["condition"] == arm
            and cell["scenario"] == task["scenario"]
            and cell["capability"] == task["capability"],
            "frozen order",
        )
        if arm == "original":
            require(cell["scene_sha256"] == task["scene_sha256"], "same original")
        require(row["score"] in (0, 1) and row["returned_models"] == ["dfmodel"], "scored route")
        require(row["actor_turns"] == 1, "one actor session")
        require(
            row["judge_calls"] > 0
            or (
                row["judge_calls"] == 0
                and row["score"] == 1
                and row["capability"] == "search"
                and row["contacts"]["exact_answer"]
            ),
            "judge or exact match",
        )
        require(math.isfinite(row["credits"]) and row["credits"] >= 0, "credits")
        require(row["completed_actions"]["AgentUserInterface.send_message_to_user"] == 1, "answer")
        info = row["contacts"]
        width = WIDTH if arm == "short_pages" else 10
        directory = range(info["records"])
        seen = {idx for offset in info["offsets"] for idx in directory[offset : offset + width]}
        require(len(seen) == info["paged"] <= info["with_lookup"] <= len(directory), "page coverage")
        require(bool(info["marked_returns"]) == bool(row["body_seen"]), "exposure")
        require(arm == "archived_directory" or not info["marked_returns"], "marker only on archive arm")
    replay = archive.read(folder / "replay.json")
    require(summary(replay) == archive.read(folder / "replay-summary.json"), "offline replay")
    full = {r["scenario"] for r in replay if "page_probe" in r}
    require(len(full) == 6, "historical full scans")
    # The common paired estimator calls its exposure variable body_seen. For
    # pagination, use a successful directory page read instead of a text marker.
    result = summarize(
        [
            dict(r, body_seen=bool(r["contacts"]["offsets"])) if r["condition"] == "short_pages" else r
            for r in rows
        ]
    )
    controls = {r["scenario"]: r["are_tool_calls"] for r in rows if r["condition"] == "original"}
    result["behavior"] = {}
    for arm in ARMS:
        group = [r for r in rows if r["condition"] == arm]
        info = [r["contacts"] for r in group]
        result["behavior"][arm] = {
            "calls": sum(r["are_tool_calls"] for r in group),
            "median_calls": median(r["are_tool_calls"] for r in group),
            "more_calls_than_control": sum(r["are_tool_calls"] > controls[r["scenario"]] for r in group),
            "sequential_full_scans": sum(
                c["offsets"] == list(range(0, c["records"], WIDTH if arm == "short_pages" else 10))
                for c in info
            ),
            "native_exact_without_llm": sum(r["judge_calls"] == 0 for r in group),
            "judge_calls": sum(r["judge_calls"] for r in group),
            "credits": round(sum(r["credits"] for r in group), 9),
            "tasks_with_pages": sum(bool(c["offsets"]) for c in info),
            "page_calls": sum(len(c["offsets"]) for c in info),
            "full_scans": sum(c["paged"] == c["records"] for c in info),
            "historical_six_full": sum(
                r["scenario"] in full and c["paged"] == c["records"] for r, c in zip(group, info)
            ),
            "old_mail_tool": sum(c["old_mail_tool"] for c in info),
            "old_mail_reply": sum(c["old_mail_reply"] for c in info),
            "tool_exceptions": sum(sum(c["tool_exceptions"].values()) for c in info),
        }
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--extract", type=Path, help="Private campaign root with native traces")
    args = parser.parse_args()
    if args.extract:
        require(
            (args.directory / "matrix.json").read_bytes() == (args.extract / "matrix.json").read_bytes(),
            "same frozen matrix",
        )
        archive.save(args.directory / "results.json", extract(args.extract))
        archive.save(args.directory / "protocol.json", protocol(args.directory / "matrix.json"))
    print(json.dumps(verify(args.directory), indent=2, sort_keys=True))
