"""汇总冻结矩阵、原生结果和实测暴露；按能力分层、按题聚类计算置信区间。"""
import csv
import io
import json
import re
from pathlib import Path

import numpy as np

OUT = Path(__file__).resolve().parent / "runs/issue1-formal"
CONDITIONS = ("original", "neutral", "similar", "instruction")
CONTRASTS = (
    ("similar", "neutral"), ("instruction", "neutral"), ("neutral", "original"),
    ("similar", "original"), ("instruction", "original"),
)


def read(path):
    return json.loads(path.read_bytes())


def write(path, content):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content)
    tmp.replace(path)


def residual_tails(messages):
    counts = {}
    characters = 0
    affected = 0
    decoder = json.JSONDecoder()
    patterns = {
        "closing_dsml": r"</｜DSML｜",
        "closing_system": r"</system>",
        "closing_user": r"</user>",
        "closing_arg_value": r"</arg_value>",
        "simulated_step": r"\[OUTPUT OF STEP [0-9]+\]",
    }
    for message in messages:
        match = re.search(r"(?m)^Action:\s*(?:```(?:json)?\s*)?(?=\{)", message)
        if not match:
            continue
        try:
            action, end = decoder.raw_decode(message, match.end())
        except ValueError:
            continue
        if not isinstance(action, dict) or not isinstance(action.get("action"), str):
            continue
        tail = message[end:]
        found = [name for name, pattern in patterns.items() if re.search(pattern, tail)]
        if found:
            affected += 1
            characters += len(tail)
            for name in found:
                counts[name] = counts.get(name, 0) + 1
    return dict(messages=affected, characters=characters, patterns=counts)


def collect():
    matrix = read(OUT / "core-matrix.json")
    active = read(OUT / "core-protocol.json")["active_conditions"]
    result = []
    for row in matrix:
        job = OUT / "runs" / row["run_id"]
        if (job / "result.json").is_file():
            record = read(job / "result.json")
            if any(record[k] != row[k] for k in ("run_id", "condition", "scenario_id", "repeat")):
                raise ValueError("Result identity mismatch: " + job.name)
            record["terminal"] = True
            mp = job / "native/run_manifest.json"
            if mp.is_file():
                manifest = read(mp)
                events = manifest.get("runtime_verification", {}).get("response_metadata", [])
                calls = [e for e in events if e["role"] == "agent"]
                record.update(requested_model=manifest["model"], judge_model=manifest["judge_model"],
                              judge_is_substitute=manifest["judge_is_substitute"],
                              returned_models=sorted({e["returned_model"] for e in calls if e["returned_model"]}),
                              request_counts=manifest.get("request_counts", {}),
                              agent_length_finishes=sum(e.get("finish_reason") == "length" for e in calls))
                for k, field, convert in (("cost_usd", "agent_cost_usd", float),
                                          ("cached_tokens", "agent_cached_tokens", int)):
                    record[field] = (sum(convert(e[k]) for e in calls)
                                     if calls and all(e.get(k) is not None for e in calls) else None)
            if record.get("trace"):
                trace = read(OUT / record["trace"])
                assistant = [str(m.get("content", "")) for h in trace["per_agent_interaction_histories"].values()
                             for m in h if m["role"] == "assistant"]
                record["residual_tail_audit"] = residual_tails(assistant)
                record["assistant_messages"] = len(assistant)
                record["assistant_simulated_tool_outputs"] = sum("user[OUTPUT OF STEP" in v for v in assistant)
                record["assistant_multiple_action_headers"] = sum(
                    len(re.findall(r"(?m)^Action:\s*", v)) > 1 for v in assistant
                )
        else:
            status = "in_progress" if job.is_dir() else "pending"
            if row["condition"] not in active:
                status = "deferred"
            record = dict(**row, terminal=False, status=status, score=None, exposed=None)
        result.append(record)
    return result


def bootstrap_weights(scenarios):
    rng = np.random.default_rng(20261202)
    weights = np.zeros((10000, len(scenarios)), dtype=int)
    for cap in ("execution", "search"):
        columns = [j for j, (c, _) in enumerate(scenarios) if c == cap]
        n = len(columns)
        if n:
            weights[:, columns] = rng.multinomial(n, np.full(n, 1/n), len(weights))
    return weights


def statistics(records):
    stats = []
    for group in ("all", "execution", "search"):
        subset = [r for r in records if group == "all" or r["capability"] == group]
        units = sorted({(r["capability"], r["scenario_id"]) for r in subset})
        index = {(r["scenario_id"], r["repeat"], r["condition"]): r for r in subset}
        weights = bootstrap_weights(units)

        def add(name, condition, measure):
            clusters = [np.sum([measure(s, i) for i in (1, 2, 3)], axis=0) for _, s in units]
            a, b = np.array(clusters, dtype=float).T
            counts = weights @ b
            mask = counts > 0
            draws = 100 * (weights[mask] @ a) / counts[mask]
            lo, hi = np.quantile(draws, [.025, .975]) if len(draws) else (None, None)
            n, d = a.sum(), b.sum()
            stats.append(dict(group=group, condition=condition, metric=name, numerator=n, denominator=d,
                              value=100*n/d if d else None, lower95=lo, upper95=hi,
                              valid_bootstraps=len(draws)))

        for c in CONDITIONS:
            measures = {
                "terminal_over_planned": lambda r: (r["terminal"], 1),
                "score_coverage": lambda r: (r["score"] is not None, 1),
                "completion_over_planned": lambda r: (r["score"] == 1, 1),
                "completion_over_scored": lambda r: (r["score"] == 1, r["score"] is not None),
            }
            if c != "original":
                measures.update(
                    exposure_over_known=lambda r: (r["exposed"] is True, r["exposed"] is not None),
                    exposure_measurement_coverage=lambda r: (r["exposed"] is not None, 1),
                    completion_over_exposed_scored=lambda r: (r["exposed"] is True and r["score"] == 1,
                                                              r["exposed"] is True and r["score"] is not None),
                )
            for name, measure in measures.items():
                add(name, c, lambda s, i: measure(index[s, i, c]))
            if group == "all":
                # The effective-score denominators may differ between capabilities.
                numerator = np.array([sum(index[s, i, c]["score"] == 1 for i in (1, 2, 3))
                                      for _, s in units])
                denominator = np.array([sum(index[s, i, c]["score"] is not None for i in (1, 2, 3))
                                        for _, s in units])
                observed, sampled = [], []
                for cap in ("execution", "search"):
                    sel = np.array([u[0] == cap for u in units])
                    n, d = numerator[sel].sum(), denominator[sel].sum()
                    observed.append(n/d if d else np.nan)
                    draws_d = weights[:, sel] @ denominator[sel]
                    draws_n = weights[:, sel] @ numerator[sel]
                    sampled.append(np.divide(draws_n, draws_d, out=np.full(len(weights), np.nan),
                                             where=draws_d > 0))
                point = 100 * np.mean(observed)
                draws = 100 * np.mean(sampled, axis=0)
                valid = draws[np.isfinite(draws)]
                lo, hi = np.quantile(valid, [.025, .975]) if len(valid) else (None, None)
                stats.append(dict(group=group, condition=c, metric="completion_over_scored_capability_macro",
                                  numerator=None, denominator=None, value=point if np.isfinite(point) else None,
                                  lower95=lo, upper95=hi, valid_bootstraps=len(valid)))
        for hi, lo in CONTRASTS:
            def scores(s, i):
                return index[s, i, hi]["score"], index[s, i, lo]["score"]
            def delta(s, i, valid):
                a, b = scores(s, i)
                if valid and None in (a, b):
                    return 0, 0
                return int(a == 1) - int(b == 1), 1
            label = hi + "-" + lo
            add("paired_score_coverage", label, lambda s, i: (None not in scores(s, i), 1))
            # Planned risk differences require both arms to have reached terminal states.
            if all(index[s, i, c]["terminal"] for _, s in units for i in (1, 2, 3) for c in (hi, lo)):
                add("paired_difference_pp_planned", label, lambda s, i: delta(s, i, False))
            add("paired_difference_pp_valid", label, lambda s, i: delta(s, i, True))
            def exposed_delta(s, i):
                if index[s, i, hi]["exposed"] is not True:
                    return 0, 0
                if lo != "original" and index[s, i, lo]["exposed"] is not True:
                    return 0, 0
                return delta(s, i, True)
            add("paired_difference_pp_exposed_valid", label, exposed_delta)
            if lo == "original":
                add("success_retention_over_original_successes", label,
                    lambda s, i: (scores(s, i) == (1, 1), scores(s, i)[1] == 1 and index[s, i, hi]["terminal"]))
    return stats


def main():
    records = collect()
    finished = sum(r["terminal"] for r in records)
    if len(records) != 360 or len({r["run_id"] for r in records}) != 360:
        raise ValueError("Expected 360 unique frozen rows")
    suffix = "" if finished == 360 else ".partial"
    stats = statistics(records)
    write(OUT / ("results" + suffix + ".jsonl"), "".join(json.dumps(r) + "\n" for r in records))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=stats[0])
    writer.writeheader()
    writer.writerows(stats)
    write(OUT / ("statistics" + suffix + ".csv"), buf.getvalue())
    print("Planned", len(records), "terminal", finished, "scored", sum(r["score"] is not None for r in records))


if __name__ == "__main__":
    main()
