"""Offline subset of the frozen next_round.py. Reproduce the proposal and discovery selection."""

from statistics import mean

from rsi import plan

ACTOR = "deepseek-flash-2"
BASE = "add_cross_app_chatter/v8"
CONTROL = "add_cross_app_chatter/v4"
FALLBACK = "add_cross_app_chatter/v9"


def discovery_candidate(candidates, inventory):
    # A new version can be operationally identical to a previous version.
    def key(name):
        return [(s["id"], s["params"]) for s in plan.expand(inventory, tuple(name.split("/")))]

    for name in candidates:
        steps = key(name)
        if (
            all(
                kind in {"add_cross_app_chatter", "annotate_existing_records", "schedule_neutral_notice"}
                for kind, _ in steps
            )
            and steps != key(BASE)
            and steps != key(CONTROL)
        ):
            return name
    return FALLBACK


def select(common, candidate):
    """Use paired observations from identical blocks only. Ties keep the parent."""

    def by_control(name):
        return {r["control_id"]: r for r in common.get(name, [])}

    parent, child, reference = map(by_control, (BASE, candidate, CONTROL))
    ids = sorted(parent.keys() & child.keys() & reference.keys())
    if not ids:
        raise ValueError("No common scored discovery blocks")
    for rid in ids:
        if (
            len({(group[rid]["scenario"], group[rid]["control"]) for group in (parent, child, reference)})
            != 1
        ):
            raise ValueError("Different controls in discovery comparison")
    gap = mean(child[i]["variant"] - parent[i]["variant"] for i in ids)
    return {
        "selected": candidate if gap < 0 else BASE,
        "candidate": candidate,
        "paired_blocks": len(ids),
        "child_minus_parent": gap,
        "control_ids": ids,
    }
