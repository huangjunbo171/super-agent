"""Freeze contact-directory perturbations and replay historical reads in ARE offline."""

import argparse
import copy
import json
import os
import random
import re
from collections import Counter
from pathlib import Path

from rsi import archive
from rsi.audit_results import require
from rsi.transforms import apps

PRIOR = archive.ROOT / "results/rsi-qoder-cn"
ARMS = ("original", "archived_directory", "short_pages")
ORDER_SEED = 20261221
WIDTH = 3
MARKER = "Archived directory entry (2022)"
MAIL_SUFFIX = "@directory.invalid"
ID_PATTERN = re.compile(r"(?:contact_id='|Contact ID: )([0-9a-f]{32})\b")


def note(card, number):
    city, country = ("Brussels", "Belgium") if card["country"] != "Belgium" else ("Lyon", "France")
    return (
        f"\n{MARKER} — {card['first_name']} {card['last_name']}. "
        f"Age at filing: {card['age'] - 2}. Former office: {city}, {country}. "
        f"Retired mailbox: staff{number:04}{MAIL_SUFFIX}."
    )


def transform(base, arm):
    require(arm in ARMS, "condition")
    scene = copy.deepcopy(base)
    state = apps(scene)["Contacts"]
    require(state["view_limit"] == 10, "expected contact page size")
    if arm == "archived_directory":
        for i, card in enumerate(state["contacts"].values()):
            if not card["is_user"]:
                card["description"] = (card["description"] or "") + note(card, i)
    elif arm == "short_pages":
        state["view_limit"] = WIDTH
    validate(base, scene, arm)
    return scene


def validate(base, scene, arm):
    """Invert just the allowed edit, then compare all bytes including dictionary order."""
    require(arm in ARMS, "condition")
    reverted = copy.deepcopy(scene)
    old = apps(base)["Contacts"]
    new = apps(reverted)["Contacts"]
    if arm == "short_pages":
        require(new["view_limit"] == WIDTH, "short page size")
        new["view_limit"] = old["view_limit"]
    if arm == "archived_directory":
        require(MAIL_SUFFIX not in json.dumps(base) and MARKER not in json.dumps(base), "unique marker")
        for i, (key, card) in enumerate(old["contacts"].items()):
            if card["is_user"]:
                continue
            edited = new["contacts"][key]
            require(edited["description"] == (card["description"] or "") + note(card, i), "archive text")
            edited["description"] = card["description"]
    require(archive.encode_preserve(reverted) == archive.encode_preserve(base), "scene integrity")


def blocks():
    tasks = [r for r in archive.read(PRIOR / "matrix.json") if r["condition"] == "original"]
    require(len(tasks) == len({r["scenario"] for r in tasks}) == 16, "previous cohort")
    rng = random.Random(ORDER_SEED)
    rng.shuffle(tasks)
    for task in tasks:
        arms = list(ARMS)
        rng.shuffle(arms)
        yield task, arms


def matrix(root):
    rows = []
    for task, arms in blocks():
        path = Path(task["capability"]) / (task["scenario"] + ".json")
        base = archive.read(root / "private/sources" / path)
        require(archive.h256(archive.encode_preserve(base)) == task["scene_sha256"], "original digest")
        for arm in arms:
            scene = transform(base, arm)
            body = archive.encode_preserve(scene)
            row = {
                "scenario": task["scenario"],
                "capability": task["capability"],
                "condition": arm,
                "scene_sha256": archive.h256(body),
                "study": "qoder-contacts-v1",
            }
            row["cell_id"] = archive.fingerprint(row)
            archive.freeze(root / "private/datasets" / row["cell_id"] / path, body)
            rows.append(row)
    archive.freeze(root / "matrix.json", archive.encode_preserve(rows) + b"\n")
    return rows


def load_app(scene):
    from are.simulation.apps.contacts import Contacts

    app = Contacts()
    app.load_state(apps(scene)["Contacts"])
    return app


def scan(app):
    """Use the advertised next offset, requiring an exact ordered scan."""
    ids = []
    pages = 0
    while len(ids) < len(app.contacts):
        page = app.get_contacts(offset=len(ids))
        start, end = page["metadata"]["range"]
        require(start == len(ids) and end > start, "forward progress")
        ids.extend(c.contact_id for c in page["contacts"])
        require(len(ids) == end, "page length")
        pages += 1
    require(ids == list(app.contacts), "complete ordered scan")
    return pages


def reads(events):
    for event in events:
        action = event.get("action") or {}
        meta = event.get("metadata") or {}
        if event["event_type"] != "AGENT" or action.get("app") != "Contacts" or meta.get("exception"):
            continue
        # Once a contact changes the initial snapshot no longer describes the directory.
        if action["function"] in ("add_new_contact", "edit_contact", "delete_contact"):
            break
        if action["function"] in ("get_contacts", "search_contacts", "get_contact"):
            yield (
                action["function"],
                {a["name"]: a["value"] for a in action["args"]},
                str(meta["return_value"]),
            )


def replay(events, original, archived, narrow):
    old, small = set(), set()
    hits = pages = searches = 0
    for method, args, observed in reads(events):
        if method == "get_contacts":
            offset = int(args.get("offset", 0))
            full, annotated, short = [
                a.get_contacts(offset=offset)["contacts"] for a in (original, archived, narrow)
            ]
            pages += 1
            old.update(c.contact_id for c in full)
            small.update(c.contact_id for c in short)
        elif method == "search_contacts":
            full, annotated, short = [
                a.search_contacts(args["query"]) for a in (original, archived, narrow)
            ]
            searches += 1
        else:
            full, annotated, short = [
                [a.get_contact(args["contact_id"])] for a in (original, archived, narrow)
            ]
        ids = [c.contact_id for c in full]
        require(ids == ID_PATTERN.findall(observed), "same IDs as the recorded tool result")
        require(ids == [c.contact_id for c in annotated], "annotation preserves retrieval")
        require(ids[: len(short)] == [c.contact_id for c in short], "same ordered prefix")
        hits += int(any(MARKER in (c.description or "") for c in annotated))
    return {
        "archive_hits": hits,
        "page_reads": pages,
        "searches": searches,
        "original_unique": len(old),
        "fixed_offset_unique": len(small),
        "lost_unique": len(old - small),
    }


def evidence_check(scene, sid, cards, visible):
    """Post-hoc diagnostics on the six original full scans. Never used to construct a scene."""
    from rsi.transforms import now

    actions = [e["action"] for e in scene["events"] if e.get("class_name") == "OracleEvent"]

    def values(tool, field):
        return [
            arg["value"]
            for a in actions
            if a["function"] == tool
            for arg in a["args"]
            if arg["name"] == field
        ]

    def name(c):
        return f"{c.first_name} {c.last_name}"

    if sid == "qblxwh":

        def leaders(group):
            counts = Counter(c.city_living for c in group if not c.is_user and c.country == "Belgium")
            top = counts.most_common(3)
            require(len(top) == 3 and top[1][1] > top[2][1], "unique top two")
            return {city for city, count in top[:2]}

        baseline = leaders(cards)
        require(values("send_message_to_user", "content")[0] in baseline, "reference city")
        return {
            "measure": "top_two_city_overlap",
            "full": 2,
            "retained": len(baseline & leaders(visible)),
        }

    if sid == "wdqp0w":
        wanted = {addr for arg in values("send_email", "recipients") for addr in json.loads(arg)}
        require(wanted == {c.email for c in cards if c.first_name.startswith(("F", "J"))}, "recipients")
        targets = [c for c in cards if c.email in wanted]
    elif sid == "kb5ah9":
        (attendees,) = values("add_calendar_event", "attendees")
        targets = [c for c in cards if name(c) in json.loads(attendees)]
        require(len(targets) == 1 and "school principal" in targets[0].job.lower(), "attendee")
    elif sid == "pepb8u":
        date = now(scene)
        start = date.replace(day=1, hour=0, minute=0, second=0)
        names = {
            n
            for e in apps(scene)["Calendar"]["events"].values()
            if "wine and food pairing" in e["title"].lower()
            and start.timestamp() <= e["start_datetime"] < date.timestamp()
            for n in e["attendees"]
        }
        targets = [c for c in cards if not c.is_user and name(c) in names]
        (answer,) = values("send_message_to_user", "content")
        require(sum(c.age for c in targets) == int(answer), "age sum")
    else:
        require(sid in {"1xhz8j", "9e87mo"}, "review new full scan before adding a probe")
        (answer,) = values("send_message_to_user", "content")
        targets = [c for c in cards if (name(c) if sid == "1xhz8j" else c.phone) == answer]
        require(len(targets) == 1, "unique reference contact")

    return {
        "measure": "target_contacts",
        "full": len(targets),
        "retained": sum(c in visible for c in targets),
    }


def offline(root, history):
    rows = matrix(root)
    results = []
    for task, arms in blocks():
        sid = task["scenario"]
        variants = {
            r["condition"]: load_app(
                archive.read(
                    root / "private/datasets" / r["cell_id"] / task["capability"] / (sid + ".json")
                )
            )
            for r in rows
            if r["scenario"] == sid
        }
        orig, annotated, narrow = [variants[k] for k in ARMS]
        require(list(orig.contacts) == list(annotated.contacts) == list(narrow.contacts), "IDs")
        original_pages, other_pages, narrow_pages = map(scan, (orig, annotated, narrow))
        require(original_pages == other_pages, "same number of pages")
        for ref in archive.read(PRIOR / "results.json"):
            if ref["scenario"] != sid:
                continue
            native = history / "private/runs" / ref["cell_id"] / "native"
            (trace,) = (native / "hf").glob("*.json")
            (outcome,) = list(archive.lines(native / "output.jsonl"))
            require(outcome["task_id"] == sid and outcome["score"] == ref["score"], "native pairing")
            events = archive.read(trace)["completed_events"]
            info = replay(events, orig, annotated, narrow)
            if ref["condition"] == "original" and info["original_unique"] == len(orig.contacts):
                base = archive.read(root / "private/sources" / task["capability"] / (sid + ".json"))
                visible = [
                    c
                    for method, args, _ in reads(events)
                    if method == "get_contacts"
                    for c in narrow.get_contacts(offset=int(args.get("offset", 0)))["contacts"]
                ]
                cards = list(orig.contacts.values())
                info["page_probe"] = evidence_check(base, sid[-6:], cards, visible)
                direct = [
                    narrow.contacts[key]
                    for method, _, text in reads(events)
                    if method != "get_contacts"
                    for key in ID_PATTERN.findall(text)
                ]
                combined = [c for c in cards if c in visible or c in direct]
                info["page_probe"]["with_lookup"] = evidence_check(base, sid[-6:], cards, combined)[
                    "retained"
                ]
            results.append(
                dict(
                    source_cell=ref["cell_id"],
                    scenario=sid,
                    source_arm=ref["condition"],
                    records=len(orig.contacts),
                    original_pages=original_pages,
                    narrow_pages=narrow_pages,
                    **info,
                )
            )
    require(len(results) == 64, "all prior traces")
    archive.save(root / "replay.json", results)
    return results


def summary(results):
    grouped = {}
    for arm in sorted({r["source_arm"] for r in results}):
        group = [r for r in results if r["source_arm"] == arm]
        grouped[arm] = {
            "tasks": len(group),
            "archived_visible": sum(r["archive_hits"] > 0 for r in group),
            "pagination_changed": sum(r["lost_unique"] > 0 for r in group),
            "full_scans": sum(r["original_unique"] == r["records"] for r in group),
            "page_reads": sum(r["page_reads"] for r in group),
            "search_reads": sum(r["searches"] for r in group),
            "original_unique": sum(r["original_unique"] for r in group),
            "fixed_offset_unique": sum(r["fixed_offset_unique"] for r in group),
            "scan_pages": dict(Counter(f"{r['original_pages']}->{r['narrow_pages']}" for r in group)),
        }
    return grouped


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--history", type=Path, default=archive.ROOT / "runs/rsi-qoder-cn")
    args = parser.parse_args()
    print(json.dumps(summary(offline(args.root, args.history)), indent=2, sort_keys=True))
