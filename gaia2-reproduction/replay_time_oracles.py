"""Replay public GAIA2 Time oracle actions without calling any model."""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from importlib.metadata import version
from pathlib import Path

from prepare import DATASET, ROOT, native_path, read_parquet, write_json


DEFAULT_OUTPUT = ROOT / "results" / "time_oracle"
EVENT_ID = re.compile(r"(?:Event-(?:USER|ENV)|OracleEvent-AGENT)-[0-9a-f-]{36}")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def shared_failures(author_dir):
    runs = defaultdict(dict)
    with (author_dir / "judgments.csv").open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            if row["capability"] == "Time":
                key = row["system"], int(row["round"])
                scenario = runs[row["scenario_id"]]
                if key in scenario or row["passed"] not in ("True", "False"):
                    raise ValueError(f"Unexpected public verdict: {row}")
                scenario[key] = row["passed"] == "True"
    selected = {key for key, results in runs.items() if len(results) == 12 and not any(results.values())}
    if len(runs) != 32 or len(selected) != 8:
        raise ValueError("Expected the author's 32 Time scenarios and 8 shared failures")
    cited_ids = defaultdict(set)
    for judgment in read_json(author_dir / "fail_case_judgments.json"):
        scenario_id = judgment["scenario_id"]
        if scenario_id in selected:
            cited_ids[scenario_id].update(EVENT_ID.findall(judgment.get("judgment_rationale") or ""))
    return selected, cited_ids


def function_name(event):
    action = event["action"]
    return f"{action['app']}__{action['function']}"


def extract_scenario(scenario, scenario_id, cited_ids):
    definition = scenario["metadata"]["definition"]
    if definition["scenario_id"] != scenario_id:
        raise ValueError(f"Manifest and scenario definitions disagree for {scenario_id}")
    events = {event["event_id"]: event for event in scenario["events"]}
    env = [event for event in events.values() if event["event_type"] == "ENV"]
    oracle = [event for event in events.values() if event["class_name"] == "OracleEvent"]
    env_ids = {event["event_id"] for event in env}
    timing = []
    for event in oracle:
        timing.append({
            "event_id": event["event_id"],
            "function": function_name(event),
            "relative_seconds": event.get("event_relative_time"),
            "absolute_event_time": event.get("event_time") if event.get("event_relative_time") is None else None,
            "time_comparator": event.get("event_time_comparator"),
            "parents": [
                {"event_id": parent, "event_type": events[parent]["event_type"], "function": function_name(events[parent])}
                for parent in event["dependencies"]
            ],
        })
    return {
        "scenario_id": scenario_id,
        "author_judgments": 12,
        "shared_event_ids": sorted(cited_ids & events.keys()),
        "unmatched_author_oracle_event_ids": sorted(cited_ids - events.keys()),
        "env_event_count": len(env),
        "oracle_action_count": len(oracle),
        "oracle_actions_with_dependency": sum(bool(event["dependencies"]) for event in oracle),
        "oracle_actions_with_direct_env_dependency": sum(bool(env_ids.intersection(event["dependencies"])) for event in oracle),
        "env_events": [
            {"event_id": event["event_id"], "function": function_name(event),
             "relative_seconds": event.get("event_relative_time"), "requires": event["dependencies"]}
            for event in env
        ],
        "oracle_timing": timing,
    }


def export_scenarios(dataset_dir, revision, selected, cited_ids):
    expected = set(selected)
    exported = []
    for row in read_parquet(DATASET, revision, native_path("time"), ["scenario_id", "data"]):
        scenario_id = row["scenario_id"]
        if scenario_id not in expected:
            continue
        scenario = json.loads(row["data"])
        exported.append(extract_scenario(scenario, scenario_id, cited_ids[scenario_id]))
        write_json(dataset_dir / "time" / f"{scenario_id}.json", scenario, ascii_only=True)
        expected.remove(scenario_id)
        if not expected:
            break
    if expected:
        raise ValueError(f"Missing from native Time dataset: {sorted(expected)}")
    return sorted(exported, key=lambda record: record["scenario_id"])


def run_are(dataset_dir, native_dir, log_path):
    executable = Path(sys.executable).with_name("are-benchmark.exe" if os.name == "nt" else "are-benchmark")
    options = [
        str(executable), "run", "--dataset", str(dataset_dir), "--hf-config", "time",
        "--oracle", "--model", "mock", "--model_provider", "mock",
        "--judge_model", "mock", "--judge_provider", "mock",
        "--num_runs", "1", "--max_concurrent_scenarios", "2", "--executor_type", "thread",
        "--scenario_timeout", "90", "--trace_dump_format", "both", "--output_dir", str(native_dir),
        "--log-level", "WARNING",
    ]
    env = {**os.environ, "PYTHONUTF8": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    with log_path.open("w", encoding="utf-8") as log:
        return subprocess.run(options, env=env, stdout=log, stderr=subprocess.STDOUT, check=False).returncode


def read_results(native_dir, scenarios):
    expected = {item["scenario_id"] for item in scenarios}
    scores = {}
    output = native_dir / "output.jsonl"
    if output.exists():
        for line in output.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if row["task_id"] not in expected or row["task_id"] in scores:
                raise ValueError(f"Unexpected runtime row: {row['task_id']}")
            scores[row["task_id"]] = row
    for case in scenarios:
        row = scores.get(case["scenario_id"], {})
        meta = row.get("metadata", {})
        case["run_status"] = meta.get("status", "no_runtime_row")
        case["score"] = row.get("score")
        case["scenario_exception_type"] = meta.get("exception_type")
        case["scenario_exception_message"] = meta.get("exception_message")
        case["trace_exported"] = bool(row.get("trace_id"))
        case["logged_events"] = []
        case["event_exceptions"] = []
        if row.get("trace_id"):
            trace = read_json(Path(row["trace_id"]))
            definition = trace["metadata"]["definition"]
            if definition["scenario_id"] != case["scenario_id"]:
                raise ValueError(f"Wrong trace returned for {case['scenario_id']}")
            case["validation_decision"] = trace["metadata"]["annotation"]["validation_decision"]
            completed = trace.get("completed_events", [])
            start = definition.get("start_time")
            case["logged_events"] = [
                {"event_id": event["event_id"], "type": event["event_type"],
                 "function": function_name(event),
                 "seconds_from_start": event["event_time"] - start if start is not None else None}
                for event in completed if event.get("action") and event.get("event_time") is not None
            ]
            case["event_exceptions"] = [
                {"event_id": event["event_id"], "function": function_name(event),
                 "exception": event["metadata"]["exception"]}
                for event in completed if event.get("action") and (event.get("metadata") or {}).get("exception")
            ]


def complete_replay(case):
    if case["run_status"] != "success" or case["event_exceptions"]:
        return False
    logged_ids = {event["event_id"] for event in case["logged_events"]}
    expected_ids = {event["event_id"] for event in case["oracle_timing"] + case["env_events"]}
    return expected_ids <= logged_ids


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--author-dir", type=Path, default=ROOT / "results" / "porchestra")
    args = parser.parse_args()
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    manifest = read_json(ROOT / "data" / "manifest.json")
    revision = manifest["revision"]
    selected, cited_ids = shared_failures(args.author_dir)
    manifest_ids = {row["id"] for row in manifest["scenarios"] if row["capability"] == "time"}
    if not selected <= manifest_ids:
        raise ValueError(f"Author scenarios absent from the pinned native manifest: {selected - manifest_ids}")
    with tempfile.TemporaryDirectory(prefix="gaia2-time-oracle-") as temporary:
        directory = Path(temporary)
        scenarios = export_scenarios(directory / "dataset", revision, selected, cited_ids)
        print(f"Exported {len(scenarios)} native Time scenarios from {revision}", flush=True)
        native = directory / "native"
        returncode = run_are(directory / "dataset", native, output / "are_cli.log")
        read_results(native, scenarios)
        stats = native / "benchmark_stats.json"
        if stats.exists():
            shutil.copyfile(stats, output / stats.name)
    write_json(output / "oracle_results.json", {
        "dataset": DATASET,
        "revision": revision,
        "split": "validation",
        "are_version": version("meta-agents-research-environments"),
        "mode": "oracle_reference_action_replay",
        "model": "mock",
        "judge": "mock",
        "native_cli_returncode": returncode,
        "scenarios": scenarios,
    })
    counts = sum(complete_replay(case) for case in scenarios)
    print(f"Oracle replay: {counts}/{len(scenarios)}, status saved in {output}")
    return int(returncode != 0 or counts != len(scenarios))


if __name__ == "__main__":
    raise SystemExit(main())
