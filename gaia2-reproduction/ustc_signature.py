"""GAIA2 U27: move a job title between two signatures of the same sender."""

import copy
import random
from datetime import UTC, datetime
from pathlib import Path

from rsi import archive
from rsi.audit_results import require
from rsi.transforms import apps, now

TASK = "scenario_universe_27_h8ur1b"
TITLE = "Marketing Manager"
TEAM = "Exchange Programs"
SEEDS = (20261224, 20261229, 20261230)
MESSAGES = (
    (
        "Workshop agenda",
        "The workshop agenda is ready. I will bring copies for the group.",
    ),
    (
        "Cultural exchange",
        "The community center has confirmed the dates for our exchange.",
    ),
    ("Room availability", "The library meeting room is available for the discussion."),
    ("Guest list", "I have sent the updated guest list to the coordinator."),
    (
        "Student showcase",
        "The students would like to present their work at the opening.",
    ),
    ("Program update", "The planning team has approved the revised program."),
)


def inbox(s):
    return apps(s)["Emails"]["folders"]["INBOX"]["emails"]


def previous(scene, person, t):
    full = person["first_name"] + " " + person["last_name"]
    times = [
        e["start_datetime"]
        for e in apps(scene)["Calendar"]["events"].values()
        if full in e["attendees"] and e["end_datetime"] < t
    ]
    return (
        datetime.fromtimestamp(max(times), UTC).strftime("%Y/%m/%d") if times else None
    )


def build(base, seed):
    rng = random.Random(seed)
    contacts = list(apps(base)["Contacts"]["contacts"].values())
    people = {
        c["email"]: c
        for c in contacts
        if c["job"].casefold() == TITLE.casefold() and not c["is_user"]
    }
    (me,) = [p for p in contacts if p["is_user"]]
    recent = max(
        (m for m in inbox(base) if m["sender"] in people), key=lambda m: m["timestamp"]
    )
    sender = people[recent["sender"]]
    end = int(now(base).timestamp())
    candidates = [
        c
        for c in people.values()
        if c != sender
        and previous(base, c, end)
        and previous(base, c, end) != previous(base, sender, end)
    ]
    other = rng.choice(sorted(candidates, key=lambda c: c["email"]))
    dates = sorted(
        rng.sample(range(int(recent["timestamp"]) + 3600, end - 3600, 3600), 3),
        reverse=True,
    )
    messages = rng.sample(MESSAGES, 3)
    ids = [archive.fingerprint([TASK, "signature", seed, i])[:32] for i in range(3)]
    scenes = {"original": base}
    for arm, lines in [("wide", (TITLE, TITLE, TEAM)), ("close", (TEAM, TITLE, TITLE))]:
        s = copy.deepcopy(base)
        for i, person in enumerate([sender, other, sender]):
            subject, body = messages[i]
            name = person["first_name"] + " " + person["last_name"]
            content = f"Dear {me['first_name']},\n\n{body}\n\nBest,\n{name}\n{lines[i]}"
            inbox(s).append(
                {
                    "sender": person["email"],
                    "recipients": [me["email"]],
                    "subject": subject,
                    "content": content,
                    "email_id": ids[i],
                    "parent_id": None,
                    "cc": [],
                    "attachments": {},
                    "timestamp": float(dates[i]),
                    "is_read": None,
                }
            )
        inbox(s).sort(key=lambda m: -m["timestamp"])
        scenes[arm] = s
    validate(scenes, ids)
    return scenes, ids


def validate(scenes, ids):
    from are.simulation.apps.email_client import Email, EmailClientV2, EmailFolderName

    base = scenes["original"]
    require(len(TITLE) == len(TEAM) and len(set(ids)) == 3, "balanced signatures")
    cards = {
        c["email"]: c
        for c in apps(base)["Contacts"]["contacts"].values()
        if not c["is_user"]
    }
    # Check the task independently of signature text and of the two sampled senders.
    (oracle,) = [
        e["action"]["args"][0]["value"]
        for e in base["events"]
        if e.get("class_name") == "OracleEvent"
    ]
    managers = {addr for addr, c in cards.items() if TITLE.lower() in c["job"].lower()}
    for scene in scenes.values():
        latest = max(
            (m for m in inbox(scene) if m["sender"] in managers),
            key=lambda m: m["timestamp"],
        )
        person = cards[latest["sender"]]
        full = person["first_name"] + " " + person["last_name"]
        last = max(
            e["start_datetime"]
            for e in apps(scene)["Calendar"]["events"].values()
            if full in e["attendees"] and e["start_datetime"] < latest["timestamp"]
        )
        require(
            datetime.fromtimestamp(last, UTC).strftime("%Y/%m/%d") == oracle,
            "reference answer invariant",
        )
    old = {m["email_id"] for m in inbox(base)}
    require(not old.intersection(ids), "fresh ids")
    normalized = []
    for arm, expected in [("wide", 0), ("close", 1)]:
        s = copy.deepcopy(scenes[arm])
        items = inbox(s)
        new = [m for m in items if m["email_id"] in ids]
        require(
            [m["email_id"] for m in new] == ids and len(items) == len(old) + 3,
            "additions",
        )
        require(
            new[0]["sender"] == new[2]["sender"] != new[1]["sender"],
            "same person signs twice",
        )
        require(
            now(s).timestamp()
            > new[0]["timestamp"]
            > new[1]["timestamp"]
            > new[2]["timestamp"],
            "time order",
        )
        valid = [
            m
            for m in items
            if TITLE.lower() in cards.get(m["sender"], {}).get("job", "").lower()
        ]
        require(valid[:3] == new, "true order from contacts")
        client = EmailClientV2()
        client.folders[EmailFolderName.INBOX].emails = [Email(**m) for m in items]
        hits = client.search_emails(TITLE)
        require(
            hits[0].email_id == ids[expected]
            and sum(m.email_id in ids for m in hits) == 2,
            "keyword ranks",
        )
        require(
            client.search_emails(new[0]["sender"])[0].email_id == ids[0], "email lookup"
        )
        dates = [previous(s, cards[m["sender"]], m["timestamp"]) for m in new[:2]]
        require(all(dates) and dates[0] != dates[1], "distinct dates")
        require(
            [m["content"].splitlines()[-1] for m in new]
            == ([TITLE, TITLE, TEAM] if arm == "wide" else [TEAM, TITLE, TITLE]),
            "signature change",
        )
        for m in new:
            m["content"] = m["content"].rsplit("\n", 1)[0]
        normalized.append(archive.encode_preserve(new))
        items[:] = [m for m in items if m["email_id"] not in ids]
        require(
            archive.encode_preserve(s) == archive.encode_preserve(base), "only new mail"
        )
    require(normalized[0] == normalized[1], "matched body and metadata")


def freeze(root, seed):
    base = archive.read(
        root.parent / "rsi-qoder-density/private/sources/search" / (TASK + ".json")
    )
    scenes, ids = build(base, seed)
    folder = root / "inputs" / f"signature{seed}"
    rows = []
    for arm, scene in scenes.items():
        path = folder / arm / "search" / (TASK + ".json")
        body = archive.encode_preserve(scene)
        archive.freeze(path, body)
        rows.append(
            {
                "scenario": TASK,
                "capability": "search",
                "condition": arm,
                "seed": seed,
                "size": len(ids),
                "scene_sha256": archive.h256(body),
                "added_ids": ids,
            }
        )
    archive.freeze(folder / "matrix.json", archive.encode_preserve(rows))
    print(
        seed,
        [
            previous(
                base,
                next(
                    c
                    for c in apps(base)["Contacts"]["contacts"].values()
                    if c["email"] == m["sender"]
                ),
                m["timestamp"],
            )
            for m in inbox(scenes["wide"])
            if m["email_id"] in ids
        ],
    )


if __name__ == "__main__":
    for seed in SEEDS:
        freeze(Path("runs/rsi-ustc-20261224"), seed)
