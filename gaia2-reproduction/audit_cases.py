"""Replay selected write-action and dependency checks on public scenario graphs."""

import json
from collections import Counter
from copy import deepcopy
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def reference_order(events):
    remaining = list(events)
    seen = set()
    ordered = []
    while remaining:
        for index, event in enumerate(remaining):
            if set(event["requires"]) <= seen:
                ordered.append(remaining.pop(index))
                seen.add(event["id"])
                break
        else:
            raise ValueError("Oracle graph has an unresolved dependency")
    return ordered


def write_counts(events):
    return Counter(event["function"] for event in events if event["type"] == "AGENT")


def audit(reference, candidate):
    """Check the properties manipulated here. Event IDs align synthetic traces to the oracle."""
    failures = []
    actual = write_counts(candidate)
    expected = write_counts(reference)
    for function in sorted(actual.keys() | expected.keys()):
        if actual[function] != expected[function]:
            failures.append({"kind": "write_count", "function": function,
                             "expected": expected[function], "observed": actual[function]})

    seen = set()
    oracle = {event["id"]: event for event in reference}
    for event in candidate:
        original = oracle.get(event["id"])
        if original is not None:
            required = set(original["requires"]) - seen
            if required:
                failures.append({"kind": "dependency", "function": event["function"],
                                 "missing_before_action": sorted(required)})
            if event["function"].endswith("__order_ride"):
                for key in ("ride_time", "end_location"):
                    expected_value = original["args"].get(key)
                    actual_value = event["args"].get(key)
                    if actual_value != expected_value:
                        failures.append({"kind": "ride_argument", "argument": key,
                                         "expected": expected_value, "observed": actual_value})
        seen.add(event["id"])
    return failures


def overcreate_calendar(events):
    assert sum(event["function"].endswith("__add_calendar_event") for event in events) == 3
    events.extend({"id": f"extra-calendar-{index}", "type": "AGENT", "function": "Calendar__add_calendar_event"}
                  for index in range(5))


def book_before_confirmation(events):
    order = next(event for event in events if event["function"].endswith("__order_ride"))
    at = next(index for index, event in enumerate(events) if event["id"] in order["requires"])
    events.remove(order)
    order["args"]["ride_time"] = "2024-10-23 09:00:00"
    events.insert(at, order)


def confirm_reschedule_by_email(events):
    reply_function = next(event["function"] for event in events
                          if event["type"] == "AGENT" and event["function"].endswith("__reply_to_email"))
    events.append({"id": "extra-confirmation", "type": "AGENT", "function": reply_function})


def omit_ride_time(events):
    order = next(event for event in events if event["function"].endswith("__order_ride"))
    order["args"]["ride_time"] = None


REGRESSIONS = {
    "4bytkx": (overcreate_calendar, {"write_count"}),
    "fqdxfe": (book_before_confirmation, {"dependency", "ride_argument"}),
    "52zclh": (confirm_reschedule_by_email, {"write_count"}),
    "2rzj8j": (omit_ride_time, {"ride_argument"}),
}


def main():
    fixture_path = ROOT / "data" / "case_events.json"
    scenarios = json.loads(fixture_path.read_text(encoding="utf-8"))
    results = {"source_revision": scenarios["revision"],
               "evaluation": "offline_graph_regression_without_model_or_llm_judge", "cases": []}
    for suffix, (mutate, expected_failures) in REGRESSIONS.items():
        case = scenarios["cases"][suffix]
        reference = reference_order(case["events"])
        original_failures = audit(reference, reference)
        if original_failures:
            raise ValueError(f"Reference trace unexpectedly failed for {suffix}: {original_failures}")
        trace = deepcopy(reference)
        mutate(trace)
        failures = audit(reference, trace)
        if {failure["kind"] for failure in failures} != expected_failures:
            raise ValueError(f"Unexpected regression results for {suffix}: {failures}")
        results["cases"].append({"id": case["id"], "row": case["row"],
                                 "reference_pass": True, "mutated_trace_failures": failures})
        print(f"{case['id']}: reference passed, mutation caught ({', '.join(sorted(expected_failures))})")
    out = ROOT / "data" / "regression_results.json"
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
