"""Build and structurally validate paired Qoder/GAIA2 inputs without model calls."""

import argparse
import json
import random
from pathlib import Path

from rsi import archive, plan, transforms, validity

ROOT = Path(__file__).resolve().parent
PREVIOUS = ROOT / "results/rsi-20261212"
VARIANTS = (
    ("add_cross_app_chatter", "v4"),
    ("add_cross_app_chatter", "v8"),
    ("annotate_existing_records", "v9"),
)
TRANSFORM_SEED = 20261213  # Match the historical variants on the same tasks.
ORDER_SEED = 20261218


def build_matrix(sources, previous=PREVIOUS, skills=ROOT / "rsi/skills", cohorts=None, datasets=None):
    cohorts = archive.read(cohorts) if cohorts else archive.read(previous / "index-16.json")["cohorts"]
    tasks = cohorts["confirmation"]
    if len(tasks) != 16 or len({task["id"] for task in tasks}) != 16:
        raise ValueError("Expected the sixteen frozen round-16 tasks")
    inventory = plan.load_skills(skills)
    key = VARIANTS[-1]
    inventory[key] = archive.read(previous / "library" / key[0] / (key[1] + ".json"))
    rng = random.Random(ORDER_SEED)
    tasks = sorted(tasks, key=lambda task: task["id"])
    rng.shuffle(tasks)
    matrix = []
    for task in tasks:
        sid = task["id"]
        original = archive.read(sources / task["capability"] / f"{sid}.json")
        if archive.h256(archive.encode_preserve(original)) != task["base_sha256"]:
            raise ValueError(f"Source digest mismatch for {sid}")
        conditions = [None, *VARIANTS]
        rng.shuffle(conditions)
        for condition in conditions:
            steps = plan.expand(inventory, condition) if condition else []
            scenario, _ = transforms.build(original, steps, TRANSFORM_SEED)
            validity.verify(original, scenario, steps)
            body = archive.encode_preserve(scenario)
            row = {
                "scenario": sid,
                "capability": task["capability"],
                "condition": "/".join(condition) if condition else "original",
                "scene_sha256": archive.h256(body),
                "steps_sha256": archive.fingerprint(steps),
            }
            row["cell_id"] = archive.fingerprint(row)
            matrix.append(row)
            if datasets is not None:
                archive.freeze(datasets / row["cell_id"] / task["capability"] / f"{sid}.json", body)
    return matrix


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "sources", type=Path, help="Directory containing execution/ and search/ GAIA2 exports"
    )
    parser.add_argument("--previous", type=Path, default=PREVIOUS)
    parser.add_argument("--skills", type=Path, default=ROOT / "rsi/skills")
    parser.add_argument("--cohorts", type=Path)
    parser.add_argument("--datasets", type=Path, help="Private directory for generated scenario inputs")
    args = parser.parse_args()
    print(
        json.dumps(
            build_matrix(args.sources, args.previous, args.skills, args.cohorts, args.datasets), indent=2
        )
    )
