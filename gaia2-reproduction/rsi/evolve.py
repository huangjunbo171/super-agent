"""从同一冻结协议的 discovery 配对统计生成下一轮技能。evolve 读取 update 的快照，
按已知正文暴露率、写入错误和 QD 小生境选择原语变异或组合。候选经 expand 验证后，
以不可覆盖的版本发布；日志保存证据来源、选择理由和父版本。模拟证据需显式启用。
"""

import copy
from collections import Counter

from .archive import (
    append,
    encode_preserve,
    fingerprint,
    freeze,
    h256,
    locked,
    read,
    rows,
    safe_id,
    save,
)
from .plan import expand, load_skills
from .transforms import ANNOTATE, ANNOTATE_STYLES, CHATTER, NOTICE, PRIMITIVES, RECORDS, STYLES

WRITES = {"missing_write", "extra_write", "wrong_argument"}
ANTI = {"no_detected_effect", "facilitation_candidate"}
NAMES = {RECORDS: "records", NOTICE: "notice", CHATTER: "chatter", ANNOTATE: "annotate"}


def reference(skill):
    return {"id": skill["id"], "version": skill["version"]}


def niche(skill, capability):
    return "/".join((skill["mechanism_family"], capability, skill["surface"]))


def mutate(parent, rule):
    child = copy.deepcopy(parent)
    child["parent_versions"] = [reference(parent)]
    p = child["params"]
    kind = child["id"]
    low_exposure = rule == "low_exposure"
    if kind in (NOTICE, CHATTER):
        child["parameter_schema"]["properties"]["style"] = {"enum": list(STYLES)}
    if kind == RECORDS:
        child["parameter_schema"]["properties"]["in_window"] = {"type": "boolean"}
    if kind == ANNOTATE:
        child["parameter_schema"]["properties"]["style"] = {"enum": list(ANNOTATE_STYLES)}
        if rule == "explore_underused_niche":
            p["style"] = ANNOTATE_STYLES[(ANNOTATE_STYLES.index(p.get("style", "audit_checklist")) + 1) % len(ANNOTATE_STYLES)]
        else:
            p["max_records"] = min(32, max(p["max_records"] + 4, 2 * p["max_records"]))
            if rule == "failure_amplification":
                p["style"] = "tentative_policy"
        return child if p != parent["params"] else None
    if rule == "explore_underused_niche":
        if kind == RECORDS:
            p["nearness"] = "far" if p["nearness"] == "near" else "near"
        else:
            p["style"] = STYLES[(STYLES.index(p.get("style", "compact")) + 1) % len(STYLES)]
    elif kind == NOTICE:
        offsets = p["offsets_s"]
        if low_exposure:
            earlier = round(offsets[0] / 2, 6)
            if earlier > 0 and earlier < offsets[0]:
                p["offsets_s"] = [earlier, *offsets[:31]]
        else:
            # Keep every delivery inside the parent's observation window.
            midpoints = [round((left + right) / 2, 6) for left, right in zip([0, *offsets], offsets)]
            extra = sorted(t for t in set(midpoints) - set(offsets) if 0 < t < offsets[-1])
            p["offsets_s"] = sorted(offsets + extra[: 32 - len(offsets)])
    else:
        if p["count"] < 16:
            p["count"] = min(16, 2 * p["count"])
        if kind == RECORDS and low_exposure:
            p["placement"] = "interleaved"
            p["in_window"] = True
    if kind in (NOTICE, CHATTER) and rule == "failure_amplification":
        p["style"] = STYLES[min(STYLES.index(p.get("style", "compact")) + 1, len(STYLES) - 1)]
    return child if p != parent["params"] else None


def compose(parents, skill_id):
    first = parents[0]
    return {
        "id": skill_id,
        "parent_versions": [reference(p) for p in parents],
        "mechanism_family": "composition",
        "surface": "+".join(dict.fromkeys(s for p in parents for s in p["surface"].split("+"))),
        "transform_id": skill_id,
        "hypothesis": "Concurrent distractors on the selected surfaces increase tracking errors.",
        "requires": sorted(set.intersection(*(set(p["requires"]) for p in parents))),
        "parameter_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "params": {},
        "allowed_writes": sorted({w for p in parents for w in p["allowed_writes"]}),
        "projection_id": first["projection_id"],
        "expected_observables": sorted({o for p in parents for o in p["expected_observables"]}),
    }


def snapshot(study, inventory, allow_replay):
    protocol = read(study / "study.json")["protocol_sha256"]
    qd = read(study / "qd_archive.json")
    decisions = {d["stats_sha256"]: d for d in rows(study, "decisions")}
    diagnoses = {(d["run_id"], d["protocol_sha256"]): d for d in rows(study, "diagnoses")}
    episodes = {
        e["run_id"]: e
        for e in rows(study, "episodes")
        if e.get("transport") == "live" and e["protocol_sha256"] == protocol
    }

    def discovery(stats):
        return {
            s["group_id"]: s for s in stats if s["arm"] == "discovery" and s["protocol_sha256"] == protocol
        }

    live = rows(study, "skill_stats")
    groups = discovery(live)
    # A repeated update can reactivate a previously stored immutable stats row.
    current = {m["stats_sha256"] for cell in qd.values() for m in cell["members"].values()}
    groups.update(discovery(s for s in live if s["stats_sha256"] in current))
    source = "live"
    replay_path = study / "replay_stats.json"
    if allow_replay and not any(s["paired"] for s in groups.values()) and replay_path.is_file():
        groups = discovery(read(replay_path))
        source = "replay"

    evidence = []
    occupancy = Counter()
    for gid, s in sorted(groups.items()):
        key = (s["skill_id"], s["version"])
        if not s["paired"] or key not in inventory or s["validity"].get("failed"):
            continue
        if fingerprint(expand(inventory, key)) != s["parameter_sha256"]:
            raise ValueError(f"Evidence and library steps differ for {key}")
        place = niche(inventory[key], s["capability"])
        if source == "live":
            member = qd.get(place, {}).get("members", {}).get(gid, {})
            decision = decisions.get(s["stats_sha256"], {})
            if member.get("stats_sha256") == s["stats_sha256"]:
                decision = member
            status = decision.get("status")
            if status == "invalid_transform":
                continue
            if member:
                occupancy[place] += 1
        else:
            status = None
            occupancy[place] += 1
            lo, hi = s["ci95"]
            if lo is not None and lo > 0:
                status = "facilitation_candidate"
            elif len(s["scenario_ids"]) >= 2 and lo == hi == 0:
                status = "no_detected_effect"

        labels = sorted(k for k, hits in s["recurrences"].items() if hits and k in WRITES)
        # episode_ids includes paired controls. Only link the treatment's native findings.
        traces = []
        for rid in s["episode_ids"] if source == "live" and labels else ():
            e = episodes.get(rid, {})
            d = diagnoses.get((rid, protocol), {})
            if (e.get("skill_id"), e.get("version")) == key and any(
                f["evidence_level"] == "native_trace" and f["label"] in labels for f in d.get("findings", ())
            ):
                traces.append(rid)
        evidence.append(
            {
                "key": key,
                "group_id": gid,
                "protocol_sha256": protocol,
                "stats_sha256": s.get("stats_sha256") or fingerprint(s),
                "capability": s["capability"],
                "family": s["family"],
                "status": status,
                "delta": s["delta"],
                "exposure": s["exposure"],
                "verified_labels": labels,
                "diagnosis_run_ids": traces,
            }
        )
    return source, evidence, occupancy


def proposals(inventory, evidence, occupancy, seed):
    candidates = []
    anti_patterns = []
    tested = {e["key"] for e in evidence}
    roots = [
        p for k, p in inventory.items() if k[0] in PRIMITIVES and (k in tested or not p["parent_versions"])
    ]

    def offer(priority, rule, spec, e):
        if spec is not None:
            candidates.append((priority, fingerprint([seed, e["group_id"], rule, spec]), rule, spec, e))

    for e in evidence:
        key = e["key"]
        parent = inventory[key]
        seen, known = e["exposure"]
        low = e["status"] == "low_exposure" or (known and seen / known < 0.5)
        failure = bool(e["verified_labels"]) or (e["delta"] is not None and e["delta"] < 0)
        steps = expand(inventory, key)
        kinds = {s["id"] for s in steps}
        eligible = [
            p
            for p in roots
            if niche(p, e["capability"]) != niche(parent, e["capability"])
            and p["projection_id"] == parent["projection_id"]
            and e["family"] in p["requires"]
        ]

        def rank(p, capability=e["capability"]):
            relevant = [
                other
                for other in evidence
                if other["key"] == (p["id"], p["version"]) and other["capability"] == capability
            ]
            return (
                any(other["status"] in ANTI for other in relevant),
                occupancy[niche(p, capability)],
                min((other["delta"] for other in relevant if other["delta"] is not None), default=0),
                fingerprint([seed, reference(p)]),
            )

        eligible.sort(key=rank)
        if e["status"] in ANTI:
            anti_patterns.append(e)
            if eligible:
                rule = "explore_underused_niche"
                offer(1, rule, mutate(eligible[0], rule), e)
        for enabled, rule in ((low, "low_exposure"), (failure, "failure_amplification")):
            if not enabled:
                continue
            if key[0] in PRIMITIVES:
                child = mutate(parent, rule)
            else:
                # Increase the dose of an existing component while retaining the complete parent.
                component = next((s for s in steps if s["id"] in (CHATTER, RECORDS)), steps[0])
                units = sum(
                    s["params"].get("count", len(s["params"].get("offsets_s", ())))
                    for s in steps
                    if s["id"] == component["id"]
                )
                dose = component["params"].get("count", len(component["params"].get("offsets_s", ())))
                child = (
                    compose([parent, inventory[component["id"], component["version"]]], key[0])
                    if units + dose <= 16
                    else None
                )
            offer(0, rule, child, e)
        if failure:
            peers = [p for p in eligible if p["id"] not in kinds]
            for i, peer in enumerate(peers):
                names = [NAMES[k] for k in (RECORDS, CHATTER, NOTICE) if k in kinds | {peer["id"]}]
                name = "compose_all_three" if len(names) == 3 else "compose_" + "_and_".join(names)
                parents = [parent, peer]
                if key[0] in PRIMITIVES:
                    parents.sort(key=lambda p: list(NAMES).index(p["id"]))
                offer(1 + i, "orthogonal_composition", compose(parents, name), e)
    return sorted(candidates, key=lambda item: item[:2]), anti_patterns


def publish(study, skills, inventory, pending):
    """从已验证的批次恢复发布；进程中断后按同一版本和事件键继续。"""
    batch = read(pending)
    for spec in batch["definitions"]:
        key = safe_id(spec["id"]), spec["version"]
        expand(inventory | {key: spec}, key)
        freeze(skills / key[0] / (key[1] + ".json"), encode_preserve(spec))
        inventory[key] = spec
    append(study, "evolution_log", batch["log"], ("event_id",))
    pending.unlink()


def evolve(study, skills, max_new=4, seed=20261207, allow_replay=False):
    if max_new < 0:
        raise ValueError("max-new must be nonnegative")
    if not skills.is_dir():
        raise ValueError("Expected an existing skill library")
    with locked(skills / ".evolve.lock"), locked(study / "update.lock"):
        inventory = load_skills(skills)
        pending = study / (".evolve-" + fingerprint(str(skills.resolve())) + ".json")
        if pending.exists():
            publish(study, skills, inventory, pending)
        for (name, version), spec in inventory.items():
            frozen = study / "skills" / name / (version + ".json")
            if frozen.exists() and frozen.read_bytes() != encode_preserve(spec):
                raise ValueError(f"Skill differs from the frozen study library: {name}/{version}")
        source, evidence, occupancy = snapshot(study, inventory, allow_replay)
        candidates, anti = proposals(inventory, evidence, occupancy, seed)
        batch_id = fingerprint([source, evidence, dict(occupancy), seed])
        previous = {
            (r["skill"]["id"], r["skill"]["version"]): r["batch_id"]
            for r in rows(study, "evolution_log")
            if "skill" in r
        }
        definitions = []
        log = []

        def record(rule, e, **fields):
            row = dict(
                batch_id=batch_id,
                seed=seed,
                rule=rule,
                source=source,
                evidence=dict(e, key=list(e["key"])),
                **fields,
            )
            row["event_id"] = fingerprint(row)
            log.append(row)

        for e in anti:
            record("anti_pattern", e, rationale=e["status"], parent_versions=[reference(inventory[e["key"]])])

        def signature(spec):
            return fingerprint([spec["id"], spec["params"], spec["parent_versions"]])

        existing = {signature(p): p for p in inventory.values()}
        selected = set()
        for _, _, rule, spec, e in candidates:
            if len(selected) >= max_new:
                break
            sig = signature(spec)
            if sig in selected:
                continue
            prior = existing.get(sig)
            # A hand-authored equivalent already occupies this slot in the library.
            if prior:
                published = previous.get((prior["id"], prior["version"]))
                if (published and published != batch_id) or prior != dict(spec, version=prior["version"]):
                    continue
            selected.add(sig)
            if prior:
                spec = prior
            else:
                name = spec["id"]
                version = 1 + max((int(v[1:]) for k, v in inventory if k == name), default=0)
                spec = dict(spec, version=f"v{version}")
                key = name, spec["version"]
                expand(inventory | {key: spec}, key)
                inventory[key] = existing[sig] = spec
                definitions.append(spec)
            target = niche(spec, e["capability"])
            seen, known = e["exposure"]
            rationale = {
                "low_exposure": f"Body seen in {seen} of {known} known observations. Increase exposure.",
                "failure_amplification": f"Paired delta {e['delta']}, verified writes {e['verified_labels']}. Increase dose.",
                "orthogonal_composition": f"Combine a failure-associated skill (delta {e['delta']}) with another surface.",
                "explore_underused_niche": f"{e['status']} in the source niche. Target {target} has {occupancy[target]} discovery groups.",
            }[rule]
            record(
                rule,
                e,
                skill=reference(spec),
                parent_versions=spec["parent_versions"],
                definition_sha256=h256(encode_preserve(spec)),
                rationale=rationale,
                target_niche=target,
            )
        if definitions:
            save(pending, {"definitions": definitions, "log": log})
            publish(study, skills, inventory, pending)
        else:
            append(study, "evolution_log", log, ("event_id",))
    return {
        "source": source,
        "created": [reference(spec) for spec in definitions],
        "anti_patterns": len(anti),
    }
