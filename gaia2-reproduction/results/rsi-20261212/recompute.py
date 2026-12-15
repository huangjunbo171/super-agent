"""Reproduce the campaign table and link scored pairs to redacted action evidence.

Run with the gaia2-reproduction directory on PYTHONPATH. No server access needed.
"""

import argparse
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

from rsi.audit_results import pairs, require, stats

from accept_series import COHORT, summarize
from audit_attempts import units
from next_round import BASE, CONTROL, select
from verify_campaign import CANDIDATE, verify_ledger, verify_matrix


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def describe(group):
    result = stats(group)
    result["baseline_success"] = result.pop("original")
    result["variant_success"] = result.pop("variant")
    result["same"] = result["pairs"] - result["drops"] - result["gains"]
    return result


def post_selection(group, retried):
    """Secondary descriptive checks on paired outcomes once per new task."""
    result = describe(group)
    require(result["pairs"] == result["tasks"], "one post-selection pair per task")
    changes = result["gains"] + result["drops"]
    lower = min(result["gains"], result["drops"])
    result["exact_p_two_sided"] = min(
        1, 2 * sum(math.comb(changes, k) for k in range(lower + 1)) / 2**changes
    )
    first = [(c, v) for c, v in group if c["run_id"] not in retried and v["run_id"] not in retried]
    result["first_attempt_both"] = describe(first) if first else {"pairs": 0}
    return result


def recompute(path):
    data = read(path)
    campaign = read(path.with_name("campaign-audit.json"))
    verify_matrix(path.parent, data, campaign)
    summary = summarize(data)
    out = {"provider_units": summary["spent_usd"], "rounds": summary["rounds"]}
    tasks = [r["id"] for cohort in data["cohorts"].values() for r in cohort]
    require(len(tasks) == len(set(tasks)) == 32, "cohort overlap")
    fingerprints = {}
    totals = Counter()
    statuses = Counter()
    calls = Counter()
    all_ids = set()
    attempt_calls = Counter()
    attempt_reasons = Counter()
    retried = set()
    selected_pairs = []
    day_totals = Counter({campaign["preflight"]["at"][:10]: units(data["preflight"])})
    cost = Counter()
    rejections = Counter()
    errors = Counter()
    all_replies = defaultdict(Counter)
    for study in data["rounds"]:
        number = study["iteration"]
        rows = study["runs"]
        records = read(path.with_name(f"evidence-{number}.json"))
        evidence = {r["run_id"]: r for r in records}
        ids = {r["run_id"] for r in rows}
        require(len(evidence) == len(records) == len(rows) and ids == evidence.keys(), "action coverage")
        require(not ids.intersection(all_ids), "reused run")
        all_ids.update(ids)
        result = out["rounds"][number]
        result.update(cohort=COHORT[number], provider_units=study["spent"], calls=study["calls"])
        calls.update(study["calls"])
        ledger = read(path.with_name(f"attempts-{number}.json"))
        result.update(verify_ledger(ledger, study, campaign))
        for entry in ledger["attempts"]:
            retried.add(entry["run_id"])
            attempt_reasons[entry["reason"]] += 1
        attempt_calls.update(result["archived_calls"])
        for day, value in ledger["daily_units"].items():
            day_totals[day] += units(value)
        for key in ("final_response_units", "archived_response_units", "ledger_only_units", "timeout_hold"):
            cost[key] += units(result[key])
        totals["ledger_only_charges"] += result["ledger_only_charges"]
        totals["paid_charges"] += ledger["paid_charges"]
        totals["zero_charges"] += ledger["zero_charges"]
        statuses.update(result["status"])
        totals["terminal"] += len(rows)
        totals["scored"] += sum(r["score"] is not None for r in rows)
        by_skill = defaultdict(list)
        for r in rows:
            detail = evidence[r["run_id"]]
            require(
                all(r[k] == detail[k] for k in ("scenario", "repeat", "score", "skill"))
                and r["reply"] == detail.get("reply"),
                r["run_id"],
            )
            require(r["arm"] == ("confirmation" if number == 16 else "discovery"), "split")
            signature = (r["steps"], r["transform"], r["family"])
            require(fingerprints.setdefault(r["skill"], signature) == signature, "skill changed")
            if r["score"] is None:
                require(r["status"] == detail["status"] == "completed_with_provider_errors", "missing score")
                require(detail["errors"] == {"agent_error_InternalServerError": 1}, "provider errors")
                errors.update(detail["errors"])
            else:
                require(
                    detail["actions"]
                    and all(a["expected"] > 0 and a["observed"] >= 0 for a in detail["actions"]),
                    "action counts",
                )
                if r["score"] == 0:
                    require(detail["tool_judge_reject"] and len(detail["unmatched"]) == 1, "judge evidence")
                    tool = detail["unmatched"][0].split("__")[-1]
                    require(any(item["tool"] == tool for item in detail["actions"]), "unmatched tool")
                    rejections[tool] += 1
                if r["skill"] == CANDIDATE:
                    require(
                        detail["annotated"] == dict(Calendar=24, Chats=24, Emails=24, Messages=24),
                        "v9 application coverage",
                    )
                if r["reply"] is not None:
                    all_replies[r["skill"]][r["reply"]] += 1
            by_skill[r["skill"]].append(r)
        result["conditions"] = {}
        for name, group in sorted(by_skill.items()):
            scored = [r for r in group if r["score"] is not None]
            result["conditions"][name] = {
                "terminal": len(group),
                "scored": len(scored),
                "success": sum(r["score"] == 1 for r in scored),
                "all_scored_replies": dict(Counter(r["reply"] for r in scored if r["reply"] is not None)),
            }
        comparisons = defaultdict(list)
        scored_pairs = list(pairs(rows))
        if number >= 15:
            current = [(c, v) for c, v in scored_pairs if v["skill"] == data["selection"]["selected"]]
            selected_pairs.extend(current)
            result["first_attempt_both"] = post_selection(current, retried)["first_attempt_both"]
        for c, v in scored_pairs:
            comparisons[v["skill"]].append(
                {
                    "scenario": v["scenario"],
                    "control_id": c["run_id"],
                    "control": c["score"],
                    "variant": v["score"],
                    "reply": v["reply"],
                    "exposed": v["body_seen"],
                }
            )
        for name, group in comparisons.items():
            stats = study["results"][name]
            require(Counter(r["reply"] or "not_applicable" for r in group) == stats["replies"], "replies")
            require(sum(r["exposed"] is True for r in group) == stats["exposure"], "exposure")
            if number == 13:
                grouped = defaultdict(list)
                for r in group:
                    grouped[r["scenario"]].append(r)
                repeated = [g for g in grouped.values() if len(g) == 2]
                repeat_stats = {
                    "repeated_tasks": len(repeated),
                    "repeated_drops": sum(all(r["control"] > r["variant"] for r in g) for g in repeated),
                    **{
                        k + "_disagreement": sum(g[0][k] != g[1][k] for g in repeated)
                        for k in ("control", "variant")
                    },
                }
                require(all(stats[k] == v for k, v in repeat_stats.items()), "repeats")
                result["repeat_check"] = repeat_stats
        if number == 14:
            choice = select(comparisons, data["comparison"]["candidate"])
            require(choice == read(path.with_name("selection.json")), "selection file")
            require(data["selection"] == choice or len(data["rounds"]) == 2, "selection in index")
            out["selection"] = choice
            require(
                data["comparison"]["parent"] == BASE and data["comparison"]["reference"] == CONTROL,
                "discovery controls",
            )
    paid = sum(day_totals.values())
    total = paid + cost["timeout_hold"]
    require(paid == units(out["provider_units"]), "daily rollup")
    require(sum(cost.values()) + units(data["preflight"]) == total, "response reconciliation")
    require(total == units(campaign["total_including_holds"]) <= 100, "series budget")
    totals["retried_cells"] = len(retried)
    totals["unique_tasks"] = len(tasks)
    totals["archived_attempts"] = sum(attempt_reasons.values())
    require(len(selected_pairs) == 24 and sum(rejections.values()) == statuses["failed"], "review coverage")
    out.update(
        totals=dict(totals),
        status=dict(statuses),
        final_calls=dict(calls),
        archived_calls=dict(attempt_calls),
        calls_including_archived=dict(calls + attempt_calls),
        archived_reasons=dict(attempt_reasons),
        post_selection_vs_original=post_selection(selected_pairs, retried),
        provider_errors=dict(errors),
        rejected_tools=dict(rejections),
        all_scored_replies={name: dict(counts) for name, counts in all_replies.items()},
        preflight_units=campaign["preflight"]["provider_units"],
        daily_units_including_preflight={k: float(v) for k, v in day_totals.items()},
        peaks_including_holds=campaign["peaks_including_holds"],
        total_including_holds=float(total),
        **{key: float(v) for key, v in cost.items()},
    )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("index", type=Path)
    print(json.dumps(recompute(parser.parse_args().index), indent=2, sort_keys=True))
