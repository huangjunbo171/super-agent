"""Reconstruct the 13–16 plan identities and check exported JJ accounting with the standard library."""

from collections import Counter, defaultdict
from decimal import Decimal

from rsi import archive as a
from rsi import plan
from rsi.audit_results import family, require

from accept_series import ACTOR, COHORT, JUDGE, PROTOCOL, SIZES
from audit_attempts import epoch, units
from next_round import BASE, CONTROL, discovery_candidate

REVISION = "78ea3bdbdeec2bdcd6afa5420915d8a22f23ed99"
SEED = 20261213
CANDIDATE = "annotate_existing_records/v9"


def verify_matrix(root, data, campaign):
    """Rebuild the pair and run IDs from the cohort, the committed skills and the frozen proposal."""
    cohorts = data["cohorts"]
    split = dict(
        discovery=cohorts["discovery"] + cohorts["replication"], confirmation=cohorts["confirmation"]
    )
    require(
        {k: len(v) for k, v in cohorts.items()} == {"discovery": 8, "replication": 8, "confirmation": 16},
        "sample sizes",
    )
    require([s["iteration"] for s in data["rounds"]] == list(SIZES), "complete series")
    proposal = root / "library" / "annotate_existing_records" / "v9.json"
    log = a.lines(root / "round-13/evolution_log.jsonl")
    (created,) = [r for r in log if "skill" in r]
    require(
        created["source"] == "live"
        and created["seed"] == SEED
        and created["definition_sha256"] == a.h256(proposal.read_bytes())
        and created["evidence"]["protocol_sha256"] == PROTOCOL,
        "evolution",
    )
    candidate = "/".join(created["skill"][key] for key in ("id", "version"))
    require(candidate == data["comparison"]["candidate"] == CANDIDATE, "candidate")
    # Restrict the library to the recorded versions, even when later rounds add skills.
    inventory = {}
    for name in a.read(root / "inventory.json"):
        sid, version = name.split("/")
        inventory[sid, version] = a.read(a.ROOT / "rsi/skills" / sid / (version + ".json"))
    transform = a.h256((a.ROOT / "rsi/transforms.py").read_bytes())
    protocol = campaign["protocol"]
    require(
        (protocol["sha256"], protocol["agent"], protocol["judge_model"], protocol["dataset_revision"])
        == (PROTOCOL, ACTOR, JUDGE, REVISION),
        "protocol details",
    )
    require(
        protocol["controller_sha256"]["transforms.py"] == transform and protocol["study_cap_usd"] == 24,
        "protocol settings",
    )
    for study in data["rounds"]:
        n = study["iteration"]
        if n == 14:
            inventory[tuple(candidate.split("/"))] = a.read(proposal)
            require(
                data["comparison"]["proposals"] == [candidate]
                and discovery_candidate([candidate], inventory) == candidate,
                "proposal order",
            )
        versions = (
            [BASE]
            if n == 13
            else [CONTROL, BASE, candidate]
            if n == 14
            else [CONTROL, data["selection"]["selected"]]
        )
        skills = [inventory[key] for key in sorted(inventory, key=lambda k: "/".join(k) + ".json")]
        config = dict(
            iteration=n,
            cohort=COHORT[n],
            split=a.fingerprint(split),
            protocol=PROTOCOL,
            seed=SEED,
            library=a.fingerprint(skills),
            versions=versions,
            repeats=2 if n == 13 else 1,
        )
        plan_id = a.fingerprint(config)
        record = campaign["rounds"][str(n)]
        require(record["plan_id"] == plan_id and record["cells"] == SIZES[n], "frozen plan")
        sample = {x["id"]: x for x in cohorts[COHORT[n]]}
        require(
            record["native_scored"] == sum(r["score"] is not None for r in study["runs"]), "native scores"
        )
        for row in study["runs"]:
            task = sample[row["scenario"]]
            pair_id = a.fingerprint([plan_id, task["id"], row["repeat"]])
            key = tuple(row["skill"].split("/")) if row["skill"] != "original" else None
            spec = inventory[key] if key else {}
            steps = plan.expand(inventory, key) if key else []
            cell = dict(
                scenario_id=task["id"],
                capability=task["capability"],
                family=task["family"],
                universe=task["universe"],
                base_sha256=task["base_sha256"],
                source_revision=REVISION,
                arm=row["arm"],
                seed=SEED,
                plan_id=plan_id,
                pair_id=pair_id,
                protocol_sha256=PROTOCOL,
                steps=steps,
                skill_id=spec.get("id", "original"),
                version=spec.get("version"),
                repeat=row["repeat"],
                mechanism_family=spec.get("mechanism_family"),
                surface=spec.get("surface"),
            )
            require(
                row["pair_id"] == pair_id and row["run_id"] == "live-" + a.fingerprint(cell), "cell identity"
            )
            require(
                (row["steps"], row["family"], row["transform"])
                == (a.fingerprint(steps), family(steps), transform),
                "frozen steps",
            )
    require(campaign["config"] == {"actor": ACTOR, "total": 100, "h3": 30, "h12": 70}, "caps")
    require(
        campaign["exit_codes"] == dict(audit13=0, live13=0, live14=0, live15=0, live16=0, follow=0),
        "exit files",
    )
    require(
        units(campaign["preflight"]["provider_units"]) == units(data["preflight"]) == units("0.00003"),
        "probe charge",
    )
    for hours in (3, 12):
        require(
            units(campaign["peaks_including_holds"][f"{hours}h"]) <= campaign["config"][f"h{hours}"],
            "rolling limit",
        )


def verify_ledger(ledger, study, campaign):
    """Check independent totals and all recorded overlaps. Never attribute a fee to a specific caller by time."""
    record = campaign["rounds"][str(study["iteration"])]
    archived = Counter()
    windows = {}
    chains = defaultdict(list)
    final_status = {r["run_id"]: r["status"] for r in study["runs"]}
    for e in ledger["attempts"]:
        rid = e["run_id"]
        require(e["final_status"] == final_status[rid], "retry outcome")
        start, end, later = map(epoch, (e["started"], e["finished"], e["next_start"]))
        require(start <= end < later and round(later - end, 3) == e["seconds_to_next_start"], "retry timing")
        chains[rid].append((e["attempt"], start, later))
        if e["reason"] == "budget":
            require(units(e["hold"]) == 0, "budget hold")
            windows[f"{rid}/{e['attempt']}"] = (start, end)
        else:
            require(
                e["reason"] == "APITimeoutError" and units(e["hold"]) == units("2.101248"), "timeout hold"
            )
        archived.update(e["calls"])
    for chain in chains.values():
        chain.sort()
        require([x[0] for x in chain] == list(range(1, len(chain) + 1)), "retry sequence")
        require(
            all(left[2] == right[1] for left, right in zip(chain[:-1], chain[1:], strict=True)), "retry chain"
        )
    require(
        record["suspended"] == len(ledger["attempts"]) and 0 <= record["resumed"] <= record["suspended"],
        "logged attempts",
    )
    require(
        set(ledger["calls"]) == {ACTOR, JUDGE} and Counter(study["calls"]) + archived == ledger["calls"],
        "response counts",
    )
    require(ledger["paid_charges"] == ledger["calls"][ACTOR] + len(ledger["ledger_only"]), "paid calls")
    for extra in ledger["ledger_only"]:
        ts = epoch(extra["at"])
        active = sorted(k for k, (start, end) in windows.items() if start <= ts <= end)
        require(
            active and extra["overlapping_attempts"] == active and units(extra["provider_units"]) > 0,
            "pause overlap",
        )
    delta = sum((units(e["provider_units"]) for e in ledger["ledger_only"]), Decimal(0))
    require(delta == units(ledger["ledger_only_units"]), "ledger-only amounts")
    paid = units(ledger["provider_units"])
    require(paid == units(study["spent"]) == units(ledger["response_units"]) + delta, "settled charges")
    require(sum(units(x) for x in ledger["daily_units"].values()) == paid, "daily charges")
    held = sum((units(e["hold"]) for e in ledger["attempts"]), Decimal(0))
    require(held == units(ledger["timeout_hold"]) and paid + held <= 24, "round limit")
    archived_cost = sum((units(e["provider_units"]) for e in ledger["attempts"]), Decimal(0))
    require(archived_cost <= units(ledger["response_units"]), "archived charges")
    return {
        "archived_attempts": len(ledger["attempts"]),
        "archived_calls": dict(archived),
        "retried_cells": len(chains),
        "retried_status": dict(Counter(final_status[rid] for rid in chains)),
        "resumptions": record["resumed"],
        "final_response_units": float(paid - delta - archived_cost),
        "archived_response_units": float(archived_cost),
        "ledger_only_charges": len(ledger["ledger_only"]),
        "ledger_only_units": float(delta),
        "paid_charges": ledger["paid_charges"],
        "timeout_hold": float(held),
    }
