"""Recover the evaluation splits from the official native ARE dataset."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

import fsspec
import pyarrow.parquet as parquet
import requests


ROOT = Path(__file__).resolve().parent
DATASET = "meta-agents-research-environments/gaia2"
CLI_DATASET = "meta-agents-research-environments/gaia2-cli"
CAPABILITIES = ("execution", "search", "time")
ERL_TEST_UNIVERSES = {22, 25}
CASES = {
    "adaptability": ("fqdxfe", "52zclh", "2rzj8j"),
    "ambiguity": ("4bytkx",),
    "time": ("tnxtee",),
}


def read_parquet(dataset, revision, relative_path, columns):
    url = f"https://huggingface.co/datasets/{dataset}/resolve/{revision}/{relative_path}"
    with fsspec.open(url, "rb", block_size=1024**2, cache_type="none", timeout=90,
                     client_kwargs={"trust_env": True}) as stream:
        reader = parquet.ParquetFile(stream)
        for batch in reader.iter_batches(batch_size=4, columns=columns, use_threads=False):
            yield from batch.to_pylist()


def native_path(capability):
    return f"{capability}/validation-00000-of-00001.parquet"


def universe(scenario_id):
    match = re.search(r"(?:universe_?|^U)(\d+)_", scenario_id)
    if not match:
        raise ValueError(f"Unexpected Gaia2 scenario ID: {scenario_id}")
    return int(match.group(1))


def write_json(path, value, *, ascii_only=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=ascii_only) + "\n", encoding="utf-8")


def prepare_manifest(revision):
    manifest = {"dataset": DATASET, "revision": revision, "split": "validation", "scenarios": []}
    for capability in CAPABILITIES:
        rows = read_parquet(DATASET, revision, native_path(capability), ["scenario_id"])
        ids = [row["scenario_id"] for row in rows]
        if len(ids) != 160 or len(set(ids)) != 160:
            raise ValueError(f"Expected 160 unique {capability} scenarios, got {len(set(ids))}")
        for scenario_id in ids:
            record = {"id": scenario_id, "capability": capability, "universe": universe(scenario_id)}
            if capability in ("execution", "search"):
                record["erl_partition"] = "test" if record["universe"] in ERL_TEST_UNIVERSES else "train"
            manifest["scenarios"].append(record)
        print(f"{capability}: {len(ids)} scenarios", flush=True)

    er_counts = Counter(
        (row["capability"], row["erl_partition"])
        for row in manifest["scenarios"]
        if "erl_partition" in row
    )
    expected = {("execution", "train"): 112, ("execution", "test"): 48,
                ("search", "train"): 132, ("search", "test"): 28}
    if er_counts != expected:
        raise ValueError(f"Public split does not match ERL Appendix B: {er_counts}")
    print("ERL: 244 train and 76 test scenarios", flush=True)
    write_json(ROOT / "data" / "manifest.json", manifest)


def slim_event(event):
    action = event["action"]
    return {
        "id": event["event_id"],
        "type": event["event_type"],
        "function": f"{action['app']}__{action['function']}",
        "requires": event["dependencies"],
        "delay_seconds": event["event_relative_time"],
        "args": {arg["name"]: arg["value"] for arg in action["args"]},
    }


def prepare_cases(revision):
    data = {"dataset": CLI_DATASET, "revision": revision, "split": "test", "cases": {}}
    for capability, suffixes in CASES.items():
        relative_path = f"data/{capability}-test-00000-of-00001.parquet"
        rows = read_parquet(CLI_DATASET, revision, relative_path, ["scenario_id", "scenario"])
        for index, row in enumerate(rows):
            suffix = row["scenario_id"].rsplit("_", 1)[-1]
            if suffix not in suffixes:
                continue
            scenario = json.loads(row["scenario"])
            data["cases"][suffix] = {
                "id": row["scenario_id"],
                "capability": capability,
                "row": index,
                "events": [slim_event(event) for event in scenario["events"] if event.get("action")],
            }
            print(f"{suffix}: {capability} row {index}", flush=True)
    expected = {suffix for suffixes in CASES.values() for suffix in suffixes}
    missing = expected - data["cases"].keys()
    if missing:
        raise ValueError(f"Cases missing from public data: {sorted(missing)}")
    write_json(ROOT / "data" / "case_events.json", data)


def export_scenarios(manifest, partition, capabilities, limit):
    selected = [row for row in manifest["scenarios"] if row["capability"] in capabilities]
    if partition.startswith("erl-"):
        selected = [row for row in selected if row.get("erl_partition") == partition[4:]]
    if limit is not None:
        selected = selected[:limit]
    if not selected:
        raise ValueError("No scenarios matched the requested partition")
    export_name = partition if limit is None else f"{partition}-{'-'.join(capabilities)}-first{limit}"
    root = ROOT / "data" / "scenarios" / manifest["revision"] / export_name
    for capability in sorted({row["capability"] for row in selected}):
        wanted = {row["id"] for row in selected if row["capability"] == capability}
        if all((root / capability / f"{scenario_id}.json").exists() for scenario_id in wanted):
            continue
        rows = read_parquet(DATASET, manifest["revision"], native_path(capability), ["scenario_id", "data"])
        for row in rows:
            if row["scenario_id"] in wanted:
                # ARE 1.2.0's local loader uses the Windows locale when decoding files.
                write_json(root / capability / f"{row['scenario_id']}.json", json.loads(row["data"]), ascii_only=True)
    exports = [(row, root / row["capability"] / f"{row['id']}.json") for row in selected]
    if missing := [row["id"] for row, path in exports if not path.exists()]:
        raise ValueError(f"Selected scenarios could not be exported: {missing}")
    return root, len(exports)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=("manifest", "cases", "export"))
    parser.add_argument("--revision", help="Hugging Face dataset commit; defaults to public HEAD")
    parser.add_argument("--partition", choices=("erl-train", "erl-test", "table6"))
    parser.add_argument("--capability", action="append", choices=CAPABILITIES)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.target == "export":
        if args.partition is None or not args.capability:
            parser.error("export requires --partition and --capability")
        if args.limit is not None and args.limit < 1:
            parser.error("--limit must be at least 1")
        manifest = json.loads((ROOT / "data" / "manifest.json").read_text(encoding="utf-8"))
        directory, count = export_scenarios(manifest, args.partition, args.capability, args.limit)
        print(f"Exported {count} scenarios to {directory}")
        return

    dataset = DATASET if args.target == "manifest" else CLI_DATASET
    revision = args.revision
    if revision is None:
        response = requests.get(f"https://huggingface.co/api/datasets/{dataset}", timeout=30)
        response.raise_for_status()
        revision = response.json().get("sha")
    if not revision:
        raise RuntimeError("Could not pin the Hugging Face dataset revision")
    print(f"{dataset}@{revision}", flush=True)
    if args.target == "manifest":
        prepare_manifest(revision)
    else:
        prepare_cases(revision)


if __name__ == "__main__":
    main()
