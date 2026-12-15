"""Read a completed round on JJ. Export only identifiers, timing, counts and costs."""

import argparse
import hashlib
import json
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from rsi.archive import read, rows
from rsi.audit_results import require

from accept_series import ACTOR, JUDGE, PROTOCOL, SIZES


def epoch(value):
    return datetime.fromisoformat(value).timestamp()


TZ = timezone(timedelta(hours=8))
UNIT = Decimal("0.00000001")


def units(value):
    amount = Decimal(str(value))
    require(amount.is_finite() and amount >= 0, "invalid charge")
    return amount.quantize(UNIT)


def local_time(timestamp):
    return datetime.fromtimestamp(timestamp, TZ).isoformat(timespec="microseconds")


def reconcile(charges, responses, pauses):
    """Match each response to one equal charge within its process lifetime.

    An in-flight settlement can raise Paused after writing its charge, before
    the runner records the response. Report such entries separately, never
    assign one to an arbitrary worker, and reject unexplained differences.
    """
    by_amount = defaultdict(list)
    by_day = Counter()
    for at, value in sorted(charges):
        fee = units(value)
        if fee:
            by_amount[fee].append(at)
            by_day[local_time(at)[:10]] += fee
    extra = []
    for fee in sorted(set(responses) | set(by_amount)):
        if not fee:
            continue
        intervals = sorted(responses.get(fee, []), key=lambda item: item[1])
        eligible = []
        for at in by_amount[fee]:
            if any(begin <= at <= end for begin, end in intervals):
                eligible.append(at)
                continue
            active = [ref for start, stop, ref in pauses if start <= at <= stop]
            require(active, "charge outside paused attempts")
            extra.append(
                {"at": local_time(at), "provider_units": float(fee), "overlapping_attempts": sorted(active)}
            )
        # Match by earliest deadline. A leftover inside a response window
        # would be ambiguous, so require exact coverage inside those windows.
        require(len(intervals) == len(eligible), "charge and response multiplicities")
        for start, stop in intervals:
            pos = next((i for i, at in enumerate(eligible) if start <= at <= stop), None)
            require(pos is not None, "charge outside response window")
            eligible.pop(pos)
    paid = sum(by_day.values(), Decimal(0))
    captured = sum(fee * len(hits) for fee, hits in responses.items())
    difference = sum((units(r["provider_units"]) for r in extra), Decimal(0))
    require(paid == captured + difference, "unreconciled charge")
    return {
        "provider_units": float(paid),
        "response_units": float(captured),
        "ledger_only_units": float(difference),
        "ledger_only": sorted(extra, key=lambda e: e["at"]),
        "daily_units": {day: float(cost) for day, cost in sorted(by_day.items())},
        "paid_charges": sum(len(group) for group in by_amount.values()),
        "zero_charges": sum(units(value) == 0 for _, value in charges),
    }


def inspect_attempts(study):
    complete = read(study / "complete.json")
    budget = read(study / "budget.json")
    require(not budget["reserved"] and not budget["paused"], "unresolved budget")
    final = {r["run_id"]: r for r in rows(study, "episodes") if r.get("transport") == "live"}
    require(len(final) == complete["planned"], "final count")
    calls = Counter()
    responses = defaultdict(list)
    pauses = []
    final_ids = set()
    attempts = []
    for folder in (study / "runs", study / "attempts"):
        archived = folder.name == "attempts"
        pattern = "live-*/*/retry.json" if archived else "live-*/result.json"
        for path in sorted(folder.glob(pattern)):
            job = path.parent
            result = read(job / "result.json")
            rid = result["run_id"]
            require(rid in final and (job.parent if archived else job).name == rid, rid)
            m = read(job / "native/run_manifest.json")
            start_time, finish_time = epoch(m["started_at"]), epoch(m["finished_at"])
            require(start_time <= finish_time, "invalid run window")
            local = Counter()
            amount = Decimal(0)
            for call in m["runtime_verification"]["response_metadata"]:
                expected = {"agent": ACTOR, "judge": JUDGE}[call["role"]]
                require(call["requested_model"] == call["returned_model"] == expected, rid)
                local[expected] += 1
                if expected == ACTOR:
                    fee = units(call["cost_usd"])
                    amount += fee
                    responses[fee].append((start_time, finish_time))
            calls.update(local)
            if not archived:
                require(result == final[rid] and rid not in final_ids, rid)
                final_ids.add(rid)
                continue
            require(result["score"] is None, rid)
            for k in ("protocol_sha256", "variant_id", "pair_id", "audit_sha256", "repeat"):
                require(result[k] == final[rid][k], rid)
            marker = read(path)
            sequence = int(job.name)
            if marker["reason"] == "budget":
                require(m["request_counts"].get("agent_error_Paused", 0) > 0, "pause evidence")
                pauses.append((start_time, finish_time, f"{rid}/{sequence}"))
            else:
                require(
                    marker["reason"] == "APITimeoutError"
                    and m["request_counts"].get("agent_error_APITimeoutError") == 1,
                    "timeout evidence",
                )
            following = job.parent / str(sequence + 1)
            if not following.exists():
                following = study / "runs" / rid
            start = epoch(read(following / "native/run_manifest.json")["started_at"])
            require(start >= marker["retry_after"] >= marker["at"], "retry before backoff")
            attempts.append(
                {
                    "run_id": rid,
                    "attempt": sequence,
                    "started": local_time(start_time),
                    "finished": local_time(finish_time),
                    "next_start": local_time(start),
                    "reason": marker["reason"],
                    "hold": marker["hold"],
                    "calls": dict(local),
                    "provider_units": float(amount),
                    "seconds_to_next_start": round(start - epoch(m["finished_at"]), 3),
                    "final_status": final[rid]["status"],
                }
            )
    require(len(attempts) == complete.get("archived_attempts", 0), "archive size")
    held = round(sum(t["hold"] for t in attempts), 8)
    require(held == round(complete.get("timeout_hold", 0), 8), "holds")
    require(final_ids == final.keys(), "terminal manifests")
    ledger = reconcile(budget["charges"], responses, pauses)
    require(units(ledger["provider_units"]) == units(budget["spent"]) == units(complete["spent"]), "ledger")
    probe = budget["probe_cache"]
    ledger.update(
        calls=dict(calls),
        attempts=attempts,
        timeout_hold=held,
        last_probe={"at": local_time(probe["at"]), "daily_remaining": round(probe["remote"]["lifetime"], 8)},
    )
    return ledger


def inspect_campaign(root):
    """Verify exit files, plan counts and rolling totals from the original locked ledgers."""
    config = read(root / "campaign.json")
    require(config == {"actor": ACTOR, "total": 100, "h3": 30, "h12": 70}, "campaign config")
    preflight = read(root / "preflight-cost/budget.json")
    require(not preflight["reserved"] and not preflight["paused"], "preflight closure")
    (probe,) = preflight["charges"]
    require(units(probe[1]) == units(preflight["spent"]) == units("0.00003"), "preflight amount")
    events = [(probe[0], units(probe[1]))]
    protocol = read(root / "round-13/protocols" / f"{PROTOCOL}.json")
    fields = (
        "protocol_version",
        "dataset_revision",
        "are_version",
        "agent",
        "agent_temperature",
        "agent_max_tokens",
        "agent_min_interval_seconds",
        "thinking",
        "judge_temperature",
        "request_timeout",
        "judge_request_timeout",
        "scenario_timeout",
        "study_cap_usd",
        "runner_sha256",
        "controller_sha256",
    )
    public = {key: protocol[key] for key in fields}
    public["judge_model"] = Path(protocol["judge_model"]).name
    public["sha256"] = PROTOCOL
    require((public["agent"], public["judge_model"]) == (ACTOR, JUDGE), "protocol models")
    rounds = {}
    exits = {}
    for name in ("audit13", "follow", *(f"live{n}" for n in SIZES)):
        exits[name] = int((root / f"{name}.exit").read_text())
        require(exits[name] == 0, "exit code")
    for n, size in SIZES.items():
        folder = root / f"round-{n}"
        require(not (folder / "waiting.json").exists(), "pending wait")
        final = read(folder / "complete.json")
        verified = read(folder / "verified.json")
        require(verified["protocol"] == PROTOCOL, "protocol")
        source = folder / "protocols" / f"{PROTOCOL}.json"
        require(hashlib.sha256(source.read_bytes()).hexdigest() == PROTOCOL, "protocol bytes")
        require(verified["cells"] == final["planned"] == final["live"] == size, "completion")
        log = (root / f"live{n}.log").read_text().splitlines()
        suspended = sum(line.startswith("Suspended live-") for line in log)
        require(suspended == final.get("archived_attempts", 0), "logged suspensions")
        rounds[n] = dict(
            plan_id=verified["plan_id"],
            cells=size,
            native_scored=final["native_scored"],
            suspended=suspended,
            resumed=sum(line.startswith("Balance verified, resuming ") for line in log),
            quota_waits=sum(line.startswith(f"Waiting round-{n} provider_quota ") for line in log),
        )
        ledger = read(folder / "budget.json")
        require(not ledger["reserved"] and not ledger["paused"], "ledger closure")
        events.extend((ts, units(fee)) for ts, fee in ledger["charges"])
        for marker in (folder / "attempts").glob("live-*/*/retry.json"):
            item = read(marker)
            events.append((item["at"], units(item["hold"])))
    peaks = {}
    for hours in (3, 12):
        active = deque()
        peak = current = Decimal(0)
        for ts, amount in sorted(events):
            while active and active[0][0] <= ts - 3600 * hours:
                current -= active.popleft()[1]
            active.append((ts, amount))
            current += amount
            peak = max(peak, current)
        require(peak <= config[f"h{hours}"], "rolling budget")
        peaks[f"{hours}h"] = float(peak)
    total = sum(cost for ts, cost in events)
    require(total <= config["total"], "campaign limit")
    return dict(
        preflight={"at": local_time(probe[0]), "provider_units": float(units(probe[1]))},
        config=config,
        protocol=public,
        exit_codes=exits,
        rounds=rounds,
        peaks_including_holds=peaks,
        total_including_holds=float(total),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("round", choices=["campaign", *map(str, SIZES)])
    name = parser.parse_args().round
    output = inspect_campaign(Path.cwd()) if name == "campaign" else inspect_attempts(Path(f"round-{name}"))
    print(json.dumps(output, sort_keys=True, indent=2))
