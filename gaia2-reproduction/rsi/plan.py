"""冻结技能库、按宇宙分组的划分和配对矩阵。plan 将预算按整块分配给发现及确认样本。
update 在相同协议和参数内按场景聚合，计算 bootstrap 区间，将真实证据写入 QD 索引。
load_skills 核对库路径与定义，expand 校验血缘并展开组合；原语子版本执行自己的参数。
模拟运行使用独立的统计文件，不参与 UCB 或技能晋升。
"""

import math
import random
from collections import Counter, defaultdict
from statistics import mean

from .archive import (
    append,
    current_variants,
    encode_preserve,
    fingerprint,
    freeze,
    locked,
    read,
    rows,
    safe_id,
    save,
)
from .transforms import CHATTER, NOTICE, PRIMITIVES, validate_params, validate_version


def matrix(study):
    plans = rows(study, "plans")
    if not plans:
        raise ValueError("A frozen plan is required")
    return [row for p in plans for row in p["matrix"]]


def validate_split(split, historical):
    ids = set()
    universes = set()
    for arm in ("discovery", "confirmation"):
        part = split[arm]
        if not part:
            raise ValueError("Both split arms are required")
        for s in part:
            sid = safe_id(s["id"])
            if sid in ids or (arm == "confirmation" and (sid in historical or s["universe"] in universes)):
                raise ValueError("Split leakage: " + sid)
            if sid.startswith("scenario_universe_") and sid.split("_")[2] != str(s["universe"]):
                raise ValueError("Universe mismatch")
            ids.add(sid)
            if arm == "discovery":
                universes.add(s["universe"])


def expand(skills, key, stack=()):
    if key in stack:
        raise ValueError("Cyclic composition")
    if key not in skills:
        raise ValueError(f"Missing skill version: {key}")
    s = skills[key]
    validate_version(s["version"])
    if key != (s["id"], s["version"]) or s["id"] != s["transform_id"]:
        raise ValueError("Skill identity mismatch")
    inherited = [
        step
        for parent in s["parent_versions"]
        for step in expand(skills, (parent["id"], parent["version"]), stack + (key,))
    ]
    if s["transform_id"] not in PRIMITIVES:
        if s["mechanism_family"] == "composition" and inherited and not s["params"]:
            return inherited
        raise ValueError("Unreviewed primitive")
    validate_params(s["transform_id"], s["params"])
    return [dict(id=s["id"], version=s["version"], params=s["params"], allowed_writes=s["allowed_writes"])]


def load_skills(skills):
    inventory = {}
    for path in sorted(skills.glob("*/*.json")):
        spec = read(path)
        key = (spec["id"], spec["version"])
        if key != (path.parent.name, path.stem) or key in inventory:
            raise ValueError("Skill path or identity mismatch")
        inventory[key] = spec
    for key in inventory:
        expand(inventory, key)
    return inventory


def plan(study, split, skills, seed, design="paired", max_pairs=48):
    definition = read(split)
    inventory = load_skills(skills)
    if design != "paired" or not inventory or max_pairs < 1:
        raise ValueError("Expected a positive paired design and skill definitions")
    historical = {r["scenario_id"] for r in rows(study, "episodes") if r.get("phase")}
    validate_split(definition, historical)
    freeze(study / "split.json", encode_preserve(definition))
    for (sid, v), s in inventory.items():
        freeze(study / "skills" / safe_id(sid) / (safe_id(v) + ".json"), encode_preserve(s))
    protocol = read(study / "study.json")["protocol_sha256"]
    revision = read(study / "protocols" / (protocol + ".json"))["dataset_revision"]
    config = dict(
        split=fingerprint(definition),
        library=fingerprint(list(inventory.values())),
        seed=seed,
        max_pairs=max_pairs,
        protocol=protocol,
    )
    plan_id = fingerprint(config)
    with locked(study / "plan.lock"):
        prior = rows(study, "plans")
        existing = next((p for p in prior if p["plan_id"] == plan_id), None)
        if existing:
            return dict(plan_id=plan_id, cells=len(existing["matrix"]))
        result = []
        stats = {r["group_id"]: r for r in rows(study, "skill_stats") if r["arm"] == "discovery"}
        voted = defaultdict(set)
        rewarded = defaultdict(set)
        for s in stats.values():
            k = s["skill_id"], s["version"]
            voted[k].update(s["scenario_ids"])
            rewarded[k].update(sid for hits in s["recurrences"].values() for sid, _ in hits)
        uses = Counter({k: len(v) for k, v in voted.items()})
        rewards = Counter({k: len(v) for k, v in rewarded.items()})
        # A parent selected alone can block every child that shares its control block.
        # Give each new discovery version one opportunity before repeating old blocks.
        scheduled = {
            (row["skill_id"], row["version"])
            for frozen in prior for row in frozen["matrix"] if row["arm"] == "discovery"
        }
        hold = max(1, max_pairs // 4) if max_pairs >= 4 else 0
        for arm, limit in [("discovery", max_pairs - hold), ("confirmation", hold)]:
            pool = [
                (s, k)
                for s in definition[arm]
                for k, skill in inventory.items()
                if s["family"] in skill["requires"]
                or (s["family"] in ("search", "execution", "general")
                    and all(step["id"] in (CHATTER, NOTICE) for step in expand(inventory, k)))
            ]
            rng = random.Random(f"{seed}-{arm}")
            rng.shuffle(pool)
            coverage = Counter()
            picked = set()
            while pool and limit:

                def rank(item, arm=arm, coverage=coverage):
                    s, k = item
                    niche = (inventory[k]["mechanism_family"], s["capability"], inventory[k]["surface"])
                    count = uses[k] + 1
                    ucb = (
                        rewards[k] / count + math.sqrt(2 * math.log(2 + sum(uses.values())) / count)
                        if arm == "discovery"
                        else 0
                    )
                    new_version = bool(prior) and arm == "discovery" and k not in scheduled
                    return (new_version, -coverage[s["family"]], -coverage[niche], ucb)

                s, k = max(pool, key=rank)
                pool.remove((s, k))
                skill = inventory[k]
                steps = expand(inventory, k)
                components = [
                    (inventory[(p["id"], p["version"])], expand(inventory, (p["id"], p["version"])))
                    for p in skill["parent_versions"]
                ]
                cells = [(None, [])] + components + [(skill, steps)]
                cost = math.ceil(len(cells) / 2)
                votes = {(s["id"], c["id"], c["version"]) for c, _ in cells if c}
                if cost > limit or picked & votes:
                    continue
                picked.update(votes)
                if arm == "discovery":
                    scheduled.update((sid, version) for _, sid, version in votes)
                limit -= cost
                coverage[s["family"]] += 1
                coverage[skill["mechanism_family"], s["capability"], skill["surface"]] += 1
                pair = fingerprint([plan_id, arm, s["id"], k])
                rng.shuffle(cells)
                for treatment, ordered in cells:
                    row = dict(
                        scenario_id=s["id"],
                        family=s["family"],
                        universe=s["universe"],
                        capability=s["capability"],
                        base_sha256=s.get("base_sha256"),
                        source_revision=s.get("source_revision", revision),
                        arm=arm,
                        seed=seed,
                        plan_id=plan_id,
                        pair_id=pair,
                        protocol_sha256=protocol,
                        steps=ordered,
                        skill_id=treatment["id"] if treatment else "original",
                        version=treatment["version"] if treatment else None,
                        repeat=1,
                        mechanism_family=treatment["mechanism_family"] if treatment else None,
                        surface=treatment["surface"] if treatment else None,
                    )
                    row["variant_id"] = fingerprint(row)
                    result.append(row)
        append(study, "plans", [dict(plan_id=plan_id, config=config, matrix=result)], ("plan_id",))
    return dict(plan_id=plan_id, cells=len(result))


def interval(clusters):
    if not clusters:
        return [None, None]
    rng = random.Random(20261207)
    values = list(clusters.values())
    samples = sorted(mean(rng.choices(values, k=len(values))) for _ in range(2000))
    return [samples[49], samples[1949]]


def summarize(study, transport, discovery_only):
    cells = matrix(study)
    variants = current_variants(study)
    archive = rows(study, "episodes" if transport == "live" else "replay_episodes")
    episodes = {r["variant_id"]: r for r in archive if r.get("transport") == transport}
    diag = {(r["run_id"], r["protocol_sha256"]): r for r in rows(study, "diagnoses")}
    baseline = {r["pair_id"]: episodes.get(r["variant_id"]) for r in cells if not r["steps"]}
    groups = defaultdict(list)
    for row in cells:
        if not row["steps"] or (discovery_only and row["arm"] != "discovery"):
            continue
        key = (
            row["skill_id"],
            row["version"],
            fingerprint(row["steps"]),
            row["family"],
            row["protocol_sha256"],
            row["arm"],
        )
        groups[key].append(row)
    stats = []
    for key, planned in groups.items():
        first = planned[0]
        result = {
            k: first[k]
            for k in (
                "skill_id",
                "version",
                "family",
                "protocol_sha256",
                "arm",
                "mechanism_family",
                "capability",
                "surface",
            )
        }
        paired, labels, recurrences, exposure, ids = defaultdict(list), Counter(), defaultdict(set), [], set()
        attempted = scored = pairs = 0
        validity = Counter()
        for row in planned:
            v = variants.get(row["variant_id"], {})
            validity[v.get("validity", "pending")] += 1
            control = baseline[row["pair_id"]]
            run = episodes.get(row["variant_id"])
            if not run:
                continue
            if run["protocol_sha256"] != row["protocol_sha256"] or (
                control and control["protocol_sha256"] != row["protocol_sha256"]
            ):
                raise ValueError("Episode protocol differs from paired design")
            attempted += 1
            ids.add(run["run_id"])
            if run.get("score") is None:
                continue
            scored += 1
            if (
                not control
                or control.get("score") is None
                or (transport == "live" and v.get("validity") != "passed")
            ):
                continue
            pairs += 1
            ids.add(control["run_id"])
            paired[row["scenario_id"]].append(run["score"] - control["score"])

            def evidence(r):
                return diag.get((r["run_id"], r["protocol_sha256"]), r)

            observed = evidence(run)
            if observed.get("body_seen") is not None:
                exposure.append(observed["body_seen"])

            def failures(d):
                return {f["label"] for f in d.get("findings", []) if f["evidence_level"] == "native_trace"}

            labels.update(f["label"] for f in observed.get("findings", []))
            control_evidence = evidence(control)
            if run["score"] == 0 and (
                control["score"] == 1 or control_evidence.get("evidence_level") == "native_trace"
            ):
                for label in failures(observed) - failures(control_evidence):
                    recurrences[label].add((row["scenario_id"], row["universe"]))
        clusters = {k: mean(v) for k, v in paired.items()}
        result.update(
            group_id=fingerprint(key),
            steps=first["steps"],
            parameter_sha256=key[2],
            attempted=attempted,
            scored=scored,
            paired=pairs,
            scenario_ids=sorted(clusters),
            delta=mean(clusters.values()) if clusters else None,
            ci95=interval(clusters),
            failures=dict(labels),
            validity=dict(validity),
            episode_ids=sorted(ids),
            exposure=[sum(exposure), len(exposure)],
            recurrences={k: sorted(map(list, v)) for k, v in recurrences.items()},
        )
        stats.append(result)
    return stats


def update(study, discovery_only=False):
    with locked(study / "update.lock"):
        stats = summarize(study, "live", discovery_only)
        simulated = summarize(study, "replay", discovery_only)
        save(study / "replay_stats.json", simulated)
        decisions = []
        qd = read(study / "qd_archive.json")
        for s in stats:
            s["stats_sha256"] = fingerprint(s)
            if s["validity"].get("failed"):
                status = "invalid_transform"
            elif s["exposure"][1] and s["exposure"][0] == 0:
                status = "low_exposure"
            elif s["ci95"][0] is not None and s["ci95"][0] > 0:
                status = "facilitation_candidate"
            elif len(s["scenario_ids"]) >= 2 and s["ci95"] == [0, 0]:
                status = "no_detected_effect"
            else:
                status = "inconclusive"
            discovery_hits = defaultdict(set)
            for other in stats:
                if other["arm"] != "discovery" or any(
                    other[k] != s[k] for k in ("skill_id", "version", "parameter_sha256", "protocol_sha256")
                ):
                    continue
                for label, hits in other["recurrences"].items():
                    discovery_hits[label].update(tuple(hit) for hit in hits)
            support = {}
            for label, hits in s["recurrences"].items():
                evidence = discovery_hits[label]
                if len({sid for sid, _ in evidence}) < 2 or status == "invalid_transform":
                    continue
                if s["arm"] == "discovery":
                    status = "provisional"
                elif any(universe not in {u for _, u in evidence} for _, universe in hits):
                    status = "replicated"
                support[label] = sorted(map(list, evidence))
            d = dict(
                group_id=s["group_id"],
                skill_id=s["skill_id"],
                version=s["version"],
                status=status,
                discovery_support=support,
                stats_sha256=s["stats_sha256"],
                episode_ids=s["episode_ids"],
            )
            d["decision_sha256"] = fingerprint(d)
            decisions.append(d)
            niche = "/".join(s[k] for k in ("mechanism_family", "capability", "surface"))
            cell = qd.setdefault(niche, {"members": {}})
            cell["members"][s["group_id"]] = d
            priority = [
                "replicated",
                "provisional",
                "facilitation_candidate",
                "no_detected_effect",
                "low_exposure",
                "inconclusive",
                "invalid_transform",
            ]
            cell["elite"] = min(
                cell["members"], key=lambda k: (priority.index(cell["members"][k]["status"]), k)
            )
        append(study, "skill_stats", stats, ("stats_sha256",))
        append(study, "decisions", decisions, ("decision_sha256",))
        save(study / "qd_archive.json", qd)
    return dict(
        live_groups=len(stats),
        replay_groups=sum(bool(s["paired"]) for s in simulated),
        decisions=Counter(d["status"] for d in decisions),
    )
