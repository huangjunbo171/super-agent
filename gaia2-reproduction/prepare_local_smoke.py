"""Export four prespecified, unmodified native GAIA2 scenarios for a local smoke run."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import fsspec
import pyarrow.parquet as pq


ROOT = Path(__file__).resolve().parent
DESTINATION = ROOT / "data" / "local_smoke_20261202"
REVISION = "78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99"
DATASET = "meta-agents-research-environments/gaia2"
FS_DATASET = "meta-agents-research-environments/gaia2_filesystem"
FS_REVISION = "132e26376f5e963bb59f64bcccdd02188cb08dee"


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def paths(value):
    found = []
    if isinstance(value, dict):
        if value.get("real_path"):
            found.append(value["real_path"])
        for child in value.values():
            found.extend(paths(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(paths(child))
    return found


def details(scenario):
    tasks = []
    event_tools = []
    for event in scenario.get("events", []):
        action = event.get("action") or {}
        function = action.get("function", "")
        if function:
            event_tools.append(f"{action.get('app')}__{function}")
        if function == "send_message_to_agent":
            tasks.extend(arg.get("value") for arg in action.get("args", []) if arg.get("name") == "content")
    return {
        "tasks": tasks,
        "event_count": len(scenario.get("events", [])),
        "event_types": dict(Counter(str(e.get("event_type")) for e in scenario.get("events", []))),
        "annotated_tools": sorted(set(event_tools)),
        "filesystem_real_paths": sorted(set(paths(scenario))),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--filesystem-revision", default=FS_REVISION,
                        help="Pinned auxiliary dataset commit; does not follow HEAD")
    parser.add_argument("--parquet-dir", type=Path, help="Verified offline execution.parquet and search.parquet")
    parser.add_argument("--all-candidates", action="store_true", help="Export the entire candidate list")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.filesystem_revision):
        parser.error("Expected a pinned filesystem commit SHA")
    plan_path = ROOT / "data" / "interference_plan_20261202.json"
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["reference"]["revision"] == REVISION
    destination_root = args.output_dir or (ROOT / "runs/issue1-preflight/candidates" if args.all_candidates else DESTINATION)
    selected = {
        capability: [x["id"] for x in plan["sampling"]["candidate_scenarios"] if x["capability"] == capability]
        for capability in ("execution", "search")
    }
    if not args.all_candidates:
        selected = {cap: ids[:2] for cap, ids in selected.items()}
    report = {
        "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
        "dataset": DATASET, "revision": REVISION, "split": "validation",
        "selection_source": str(plan_path), "selection_source_sha256": digest(plan_path.read_bytes()),
        "selection_rule": ("all prespecified candidates" if args.all_candidates else "first two prespecified candidates per capability"),
        "perturbations": False, "model_api_calls": 0, "scenarios": [], "parquet_metadata": {},
    }
    destination_root.mkdir(parents=True, exist_ok=True)
    for capability, wanted_list in selected.items():
        wanted = set(wanted_list)
        url = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/{capability}/validation-00000-of-00001.parquet"
        if args.parquet_dir:
            local = args.parquet_dir / f"{capability}.parquet"
            expected = {
                "execution": "d6ded47be84b740866ca7617e45d4409f7ecf36f9b94b7beb3f1af6da99d0198",
                "search": "a8f2d1a0085a29b1e5de446d42187b0293d309c5e2b6722510c7ce005e625a14",
            }
            with local.open("rb") as check:
                hasher = hashlib.sha256()
                for chunk in iter(lambda: check.read(1024 * 1024), b""):
                    hasher.update(chunk)
            if hasher.hexdigest() != expected[capability]:
                raise ValueError(f"Source digest mismatch: {local}")
            source = local.open("rb")
        else:
            source = fsspec.open(url, "rb", block_size=1024**2, cache_type="readahead", timeout=60,
                                 client_kwargs={"trust_env": True})
        with source as stream:
            reader = pq.ParquetFile(stream)
            report["parquet_metadata"][capability] = {"rows": reader.metadata.num_rows, "row_groups": reader.num_row_groups}
            print(json.dumps({"capability": capability, **report["parquet_metadata"][capability]}), flush=True)
            for group in range(reader.num_row_groups):
                ids = reader.read_row_group(group, columns=["scenario_id"]).column("scenario_id").to_pylist()
                if not wanted.intersection(ids):
                    continue
                for batch in reader.iter_batches(batch_size=4, row_groups=[group], columns=["scenario_id", "data"], use_threads=False):
                    for row in batch.to_pylist():
                        if row["scenario_id"] not in wanted:
                            continue
                        raw = row["data"]
                        scenario = json.loads(raw)
                        destination = destination_root / capability / f"{row['scenario_id']}.json"
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        serialized = json.dumps(scenario, ensure_ascii=True, indent=2) + "\n"
                        if destination.exists():
                            assert json.loads(destination.read_text(encoding="utf-8")) == scenario, "Existing export differs from official source"
                        else:
                            destination.write_text(serialized, encoding="utf-8")
                        reloaded = json.loads(destination.read_text(encoding="utf-8"))
                        assert reloaded == scenario
                        item = {
                            "id": row["scenario_id"], "capability": capability,
                            "path": str(destination.relative_to(destination_root)), "source_url": url,
                            "source_payload_sha256": digest(raw.encode()),
                            "canonical_source_sha256": digest(canonical(scenario)),
                            "canonical_export_sha256": digest(canonical(reloaded)),
                            "export_file_sha256": digest(destination.read_bytes()),
                            "semantic_identity_verified": True,
                            **details(scenario),
                        }
                        report["scenarios"].append(item)
                        wanted.remove(row["scenario_id"])
                        print(json.dumps({"exported": row["scenario_id"], "events": item["event_count"]}), flush=True)
                    if not wanted:
                        break
                if not wanted:
                    break
            assert not wanted, f"Missing scenarios: {wanted}"
    fs_revision = args.filesystem_revision
    report["auxiliary_filesystem"] = {
        "dataset": FS_DATASET, "revision": fs_revision,
        "pinned_demo_fs_path": f"hf://datasets/{FS_DATASET}@{fs_revision}/demo_filesystem",
        "content_downloaded": False, "runtime_default_changed": False,
        "note": "Configured snapshot pinned; runtime must use this revision or separately record the materialized snapshot. Content availability is checked when accessed.",
    }
    report["status"] = "official_scenarios_exported_auxiliary_content_not_yet_materialized"
    (destination_root / "source_manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"scenario_count": len(report["scenarios"]), "manifest": str(destination_root / "source_manifest.json"), "filesystem_revision": fs_revision}), flush=True)


if __name__ == "__main__":
    main()
