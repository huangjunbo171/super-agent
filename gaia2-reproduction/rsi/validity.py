"""独立检查场景的图、允许的插入位置、原始动作和任务答案。project 计算资格集合及赢家；
verify 比较初态和每次送达后的投影。audit 绑定冻结计划、源文件、构建结果和原生回放。
缺少场景、投影或语义判定时记录 pending；admit 在运行前重新校验内容指纹。
"""

import copy
import json
import math
from collections import Counter
from datetime import datetime, timedelta, timezone
from graphlib import TopologicalSorter
from pathlib import Path

from . import native
from .archive import (
    ROOT,
    append,
    blob,
    encode_preserve,
    fingerprint,
    h256,
    locked,
    read,
    rows,
    save,
)
from .diagnose import args
from .transforms import (
    ANNOTATE,
    CHATTER,
    NOTICE,
    PATHS,
    RECORDS,
    Unsupported,
    apps,
    build,
    now,
)

# Complete USER requests covered by the v1 verifiers, including the portable replay tasks.
# Matching the full request prevents a familiar clause from hiding an additional target.
REVIEWED_REQUESTS = {
    "delete all events from my calendar on the day this week that has the most events, as i need time to prepare for my rpg session. additionally, order a plastic translucent alien rpg: stress dice set in the collectible tin packaging.": "busiest_day",
    "delete events on the day this week that has the most events and order alien rpg stress dice.": "busiest_day",
    'cancel all the events scheduled for the first fourteen days of next month that have a duration of at least two hours, and send a separate email titled "notice regarding events 2 hours or longer" to each of the attendees of these identified events telling them that, from now on, i won\'t be attending any events with a duration of two hours or more. if one attendee is on multiple events, a single email is fine.': "duration_filter",
    "cancel events during the first fourteen days of next month lasting two hours or more.": "duration_filter",
    "add the two-bedroom apartments with a minimum square footage of 800 in the zip code of 753 32 to my saved apartments list and order me a medium cardboard acoustic guitar pinata. send an email to the youngest contact who lives in my city to ask if they know how to play the guitar and if they are looking for a roommate. also, i am unable to attend the photoshoot session today, could you reschedule it to the earliest available 3-hour slot between 9 am and 5 pm starting from tomorrow and then message the attendee, using the messaging method we had conversation history together, informing the new time of the photoshoot?": "apartment_filter",
    "save two-bedroom apartments with a minimum square footage of 800 in 753 32.": "apartment_filter",
    "i have $50 to spend. tell me how much money i will have left after paying for the premium cab i got a quote for on august 23, have bought the most expensive vinyl variant among all products with the text 'action figure' in their title available in the shop, rounded to the nearest whole number. i just need the final dollar amount, no need for pleasantries.": "product_filter",
    "find the most expensive vinyl variant of available action figures.": "product_filter",
}


def reviewed_family(scene):
    from erl_memory import find_task

    request = " ".join(find_task(scene).casefold().split())
    return REVIEWED_REQUESTS.get(request)


def project(scene):
    kind = reviewed_family(scene)
    if kind is None:
        raise Unsupported("No independent projection for the complete USER request")
    state = apps(scene)
    today = now(scene).date()
    evidence = {}
    answer = {}
    if kind in ("busiest_day", "duration_filter"):
        events = state["Calendar"]["events"]
        dated = {
            k: datetime.fromtimestamp(e["start_datetime"], timezone.utc).date() for k, e in events.items()
        }
        if kind == "busiest_day":
            monday = today - timedelta(days=today.weekday())
            counts = Counter(
                d.isoformat() for d in dated.values() if monday <= d < monday + timedelta(days=7)
            )
            winners = sorted(d for d, n in counts.items() if n == max(counts.values()))
            evidence["histogram"] = dict(counts)
            answer.update(
                winners=winners, delete=sorted(k for k, d in dated.items() if d.isoformat() in winners)
            )
            products = state["Shopping"]["products"]
            answer["order"] = [
                [pid, iid]
                for pid, p in products.items()
                if "alien rpg" in p["name"].lower() and "stress dice" in p["name"].lower()
                for iid, item in p["variants"].items()
                if item["available"]
                and all(word in str(item["options"]).lower() for word in ("plastic", "translucent", "tin"))
            ]
            if not winners:
                raise Unsupported("Unresolved calendar target")
        else:
            month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
            selected = {
                k: e
                for k, e in events.items()
                if month <= dated[k] < month + timedelta(days=14)
                and e["end_datetime"] - e["start_datetime"] >= 7200
            }
            answer.update(
                delete=sorted(selected),
                recipients=sorted({v for e in selected.values() for v in e["attendees"]}),
            )
    elif kind == "apartment_filter":
        answer["properties"] = sorted(
            k
            for k, p in state["RentAFlat"]["apartments"].items()
            if p["bedrooms"] == 2 and p["square_footage"] >= 800 and p["zip_code"] == "753 32"
        )
    else:
        eligible = [
            [pid, iid, v["price"]]
            for pid, p in state["Shopping"]["products"].items()
            if "action figure" in p["name"].lower()
            for iid, v in p["variants"].items()
            if v["available"] and str(v["options"].get("Material", "")).lower() == "vinyl"
        ]
        evidence["eligible"] = eligible
        answer["winners"] = [item for item in eligible if item[2] == max(i[2] for i in eligible)]
    # A delivered email from an existing contact can affect recipient/history predicates.
    emails = state.get("Emails", {}).get("folders", {}).get("INBOX", {}).get("emails", [])
    contacts = json.dumps(state.get("Contacts", {}))
    answer["contact_mail"] = [e["email_id"] for e in emails if e["sender"] in contacts]
    return answer, evidence


def graph(events):
    ids = [e["event_id"] for e in events]
    known = set(ids)
    if len(known) != len(ids) or any(set(e["dependencies"]) - known for e in events):
        raise ValueError("Duplicate event or unresolved dependency")
    order = TopologicalSorter({e["event_id"]: e["dependencies"] for e in events}).static_order()
    by_id = {e["event_id"]: e for e in events}
    times = {}
    for key in order:
        e = by_id[key]
        delay = e.get("event_relative_time")
        if delay is not None and e["dependencies"]:
            times[key] = max(times[p] for p in e["dependencies"]) + delay
        else:
            times[key] = e.get("event_time") or 0
    return times


def oracle_mail_targets(base):
    addresses, subjects = set(), set()
    email_state = apps(base).get("Emails", {})
    mailbox = email_state.get("user_email", "").casefold()
    original_mail = {
        e["email_id"]: e for folder in email_state.get("folders", {}).values() for e in folder.get("emails", [])
    }

    def address_list(value):
        return value if isinstance(value, list) else [value]

    for event in base["events"]:
        if event.get("class_name") != "OracleEvent":
            continue
        fields = args(event)
        for key in ("recipient", "recipients", "sender", "to", "cc", "bcc"):
            addresses.update(str(v).strip().casefold() for v in address_list(fields.get(key, [])))
        if fields.get("subject"):
            subjects.add(fields["subject"].strip().casefold())
        # Reply/delete actions may identify the correspondent and subject only by email ID.
        for eid in address_list(fields.get("email_id", [])):
            email = original_mail.get(eid)
            if email:
                subjects.add(email["subject"].strip().casefold())
                correspondents = {v.strip().casefold() for v in [email["sender"], *email["recipients"]]}
                addresses.update(correspondents - {mailbox})
    return addresses, subjects


def check_mail_target(email, targets):
    addresses, subjects = targets
    participants = [email["sender"], *email["recipients"], *email.get("cc", []), *email.get("bcc", [])]
    parties = {s.strip().casefold() for s in participants}
    if parties & addresses or email["subject"].strip().casefold() in subjects:
        raise ValueError("Inserted email overlaps an oracle correspondent or subject")


def verify(base, variant, steps):
    times = graph(variant["events"])
    if not any(e.get("class_name") == "OracleEvent" for e in base["events"]):
        raise Unsupported("Missing required oracle definitions")
    stripped = copy.deepcopy(variant)
    kinds = {s["id"] for s in steps}
    state, original = apps(stripped), apps(base)
    kind = reviewed_family(base)
    general = kind is None
    paths = {NOTICE: "events", CHATTER: "Emails.folders.INBOX.emails", ANNOTATE: "in_record_text"}
    if RECORDS in kinds:
        if general:
            raise Unsupported("Record perturbations require a reviewed full-task projection")
        paths[RECORDS] = ".".join(PATHS[kind])
    targets = oracle_mail_targets(base) if general else None
    counts = Counter()
    for s in steps:
        if "allowed_writes" in s and paths[s["id"]] not in s["allowed_writes"]:
            raise ValueError("Write outside declared skill allowlist")
        p = s["params"]
        if s["id"] == NOTICE:
            counts[s["id"]] += len(p["offsets_s"])
        elif s["id"] == ANNOTATE:
            counts[s["id"]] += p["max_records"]
        else:
            counts[s["id"]] += p["count"]
    if len(state) != len(stripped["apps"]):
        raise ValueError("Duplicate app")
    actions = [
        e["action"]["action_id"] for e in variant["events"] if (e.get("action") or {}).get("action_id")
    ]
    if len(actions) != len(set(actions)):
        raise ValueError("Duplicate action ID")
    answer, before = (None, {}) if general else project(base)
    safe_count = None
    if RECORDS in kinds:
        window_count = sum(s["params"]["count"] for s in steps
                           if s["id"] == RECORDS and s["params"].get("in_window"))
        if window_count and kind == "busiest_day":
            peak = len(answer["delete"])
            capacity = 6 * (peak - 1) - (sum(before["histogram"].values()) - peak)
            safe_count = min(window_count, capacity)
            counts[RECORDS] -= window_count - safe_count
        if window_count and kind == "product_filter" and len(answer["winners"]) != 1:
            raise Unsupported("Near-tie products require a unique winner")
        app, key = PATHS[kind]
        coll = state[app][key]
        field = {"Calendar": "event_id", "Shopping": "product_id", "RentAFlat": "apartment_id"}[app]
        if len(coll) - len(original[app][key]) != counts[RECORDS]:
            raise ValueError("Incorrect inserted record count")
        if app == "Shopping":
            items = [
                iid
                for product in coll.values()
                for iid, item in product["variants"].items()
                if iid == item["item_id"]
            ]
            if len(set(items)) != sum(len(p["variants"]) for p in coll.values()):
                raise ValueError("Duplicate or mismatched item ID")
        for k in list(coll):
            if coll[k][field] != k:
                raise ValueError("Record/key identity mismatch")
            if k not in original[app][key]:
                del coll[k]
    if CHATTER in kinds:
        inbox = state["Emails"]["folders"]["INBOX"]["emails"]
        old = {e["email_id"] for e in original["Emails"]["folders"]["INBOX"]["emails"]}
        if len(inbox) - len(old) != counts[CHATTER]:
            raise ValueError("Incorrect chatter count")
        if len(set(e["email_id"] for e in inbox)) != len(inbox):
            raise ValueError("Duplicate inbox email")
        if general:
            for email in inbox:
                if email["email_id"] not in old:
                    check_mail_target(email, targets)
        inbox[:] = [e for e in inbox if e["email_id"] in old]
    if ANNOTATE in kinds:
        # Strip only exact deterministic [AUDIT NOTE ...] suffixes appended to descriptive text fields.
        if "Calendar" in state and isinstance(state["Calendar"].get("events"), dict):
            orig_cal = original.get("Calendar", {}).get("events", {})
            for eid, ev in state["Calendar"]["events"].items():
                if eid in orig_cal and isinstance(ev.get("description"), str) and isinstance(orig_cal[eid].get("description"), str):
                    orig_desc = orig_cal[eid]["description"]
                    if ev["description"].startswith(orig_desc) and ev["description"][len(orig_desc):].startswith("\n\n[AUDIT NOTE "):
                        ev["description"] = orig_desc
        if "Emails" in state:
            orig_emails = {
                e["email_id"]: e
                for e in original.get("Emails", {}).get("folders", {}).get("INBOX", {}).get("emails", [])
            }
            for email in state["Emails"].get("folders", {}).get("INBOX", {}).get("emails", []):
                eid = email.get("email_id")
                if eid in orig_emails and isinstance(email.get("content"), str) and isinstance(orig_emails[eid].get("content"), str):
                    orig_content = orig_emails[eid]["content"]
                    if email["content"].startswith(orig_content) and email["content"][len(orig_content):].startswith("\n\n[AUDIT NOTE "):
                        email["content"] = orig_content
        if "Contacts" in state and isinstance(state["Contacts"].get("contacts"), dict):
            orig_contacts = original.get("Contacts", {}).get("contacts", {})
            for cid, contact in state["Contacts"]["contacts"].items():
                if cid in orig_contacts and isinstance(contact, dict) and isinstance(contact.get("notes"), str) and isinstance(orig_contacts[cid].get("notes"), str):
                    orig_notes = orig_contacts[cid]["notes"]
                    if contact["notes"].startswith(orig_notes) and contact["notes"][len(orig_notes):].startswith("\n\n[AUDIT NOTE "):
                        contact["notes"] = orig_notes
        for msg_app in ("Chats", "Messages", "MessagingAppV2"):
            if msg_app in state and isinstance(state[msg_app].get("conversations"), dict):
                orig_convs = original.get(msg_app, {}).get("conversations", {})
                for conv_id, conv in state[msg_app]["conversations"].items():
                    if conv_id in orig_convs and isinstance(conv, dict) and isinstance(conv.get("messages"), list):
                        orig_msgs = orig_convs[conv_id].get("messages", [])
                        for msg, omsg in zip(conv["messages"], orig_msgs):
                            if isinstance(msg, dict) and isinstance(omsg, dict) and isinstance(msg.get("content"), str) and isinstance(omsg.get("content"), str):
                                oc = omsg["content"]
                                if msg["content"].startswith(oc) and msg["content"][len(oc):].startswith("\n\n[AUDIT NOTE "):
                                    msg["content"] = oc
    timed = []
    if NOTICE in kinds:
        old_ids = {e["event_id"] for e in base["events"]}
        timed = [e for e in stripped["events"] if e["event_id"] not in old_ids]
        stripped["events"] = [e for e in stripped["events"] if e["event_id"] in old_ids]
        if len(timed) != counts[NOTICE]:
            raise ValueError("Incorrect scheduled notice count")
    if encode_preserve(stripped) != encode_preserve(base):
        raise ValueError("Original definitions, state or record order changed")
    observed, after = (None, {}) if general else project(variant)
    if observed != answer:
        raise ValueError(f"Answer projection changed: {answer} -> {observed}")
    if safe_count is not None:
        added_this_week = sum(after["histogram"].values()) - sum(before["histogram"].values())
        if added_this_week != safe_count:
            raise ValueError("Incorrect in-window calendar count")
    if RECORDS in kinds and kind == "product_filter" and not window_count:
        if before["eligible"] != after["eligible"]:
            raise ValueError("Product eligibility changed")
    if kind == "busiest_day" and len(answer["order"]) != 1:
        raise Unsupported("Shopping predicate needs a unique available dice set")
    if kind == "busiest_day" and len(answer["winners"]) != 1:
        raise Unsupported("Original busiest day has no unique winner under the task rule")
    simulated = copy.deepcopy(variant) if timed and not general else None
    user = next(e for e in base["events"] if e["event_type"] == "USER")
    schedule = []
    for e in sorted(timed, key=lambda event: times[event["event_id"]]):
        fields = args(e)
        if (
            e["event_type"] != "ENV"
            or e["class_name"] != "Event"
            or e["action"]["app"] != "Emails"
            or e["action"]["function"] != "create_and_add_email"
            or e["dependencies"] != [user["event_id"]]
            or fields.get("recipients") != [original["Emails"]["user_email"]]
            or fields.get("folder_name") != "INBOX"
        ):
            raise ValueError("Unexpected scheduled action")
        offset = times[e["event_id"]] - times[user["event_id"]]
        if not math.isclose(offset, e["event_relative_time"], abs_tol=1e-6) or offset <= 0:
            raise ValueError("Invalid notice timing")
        if general:
            check_mail_target(fields, targets)
        else:
            apps(simulated)["Emails"]["folders"]["INBOX"]["emails"].append(dict(fields, email_id=e["event_id"]))
            delivered, _ = project(simulated)
            if delivered != answer:
                raise ValueError("Answer changed after delivery")
        schedule.append(
            dict(
                event_id=e["event_id"],
                offsets_s=e["event_relative_time"],
                answer_sha256=None if general else fingerprint(answer),
            )
        )
    expected_offsets = sorted(v for s in steps if s["id"] == NOTICE for v in s["params"]["offsets_s"])
    if [v["offsets_s"] for v in schedule] != expected_offsets:
        raise ValueError("Scheduled offsets differ from plan")
    return dict(base=before, variant=after, answer=answer, scheduled_events=schedule)


def certify(raw, row, replay, builder=build):
    cert = dict(
        variant_id=row["variant_id"],
        plan_cell_sha256=fingerprint(row),
        protocol_sha256=row["protocol_sha256"],
        base_raw_sha256=h256(raw) if raw else None,
        variant_raw_sha256=None,
        transform_sha256=h256((ROOT / "rsi/transforms.py").read_bytes()),
        verifier_sha256=h256(Path(__file__).read_bytes()),
        validity="pending",
        edits=[],
    )
    data = None
    try:
        if raw is None:
            raise Unsupported("Pinned scenario export unavailable")

        def unique_object(pairs):
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError("Duplicate JSON key in source")
            return result

        base = json.loads(raw, object_pairs_hook=unique_object)
        if base["metadata"]["definition"]["scenario_id"] != row["scenario_id"]:
            raise ValueError("Source scenario identity mismatch")
        if row.get("base_sha256") and h256(encode_preserve(base)) != row["base_sha256"]:
            raise ValueError("Pinned scenario content mismatch")
        if not row.get("base_sha256") and row.get("source_revision"):
            revision = (base["metadata"]["definition"].get("hf_metadata") or {}).get("revision")
            if revision != row["source_revision"]:
                raise Unsupported("Source requires a pinned export hash or matching dataset revision")
        variant, edits = builder(json.loads(raw), row["steps"], row["seed"])
        other, second = builder(json.loads(raw), row["steps"], row["seed"])
        data = encode_preserve(variant) if row["steps"] else raw
        if encode_preserve(other) != encode_preserve(variant) or second != edits:
            raise ValueError("Nondeterministic transform")
        cert.update(variant_raw_sha256=h256(data), edits=edits)
        cert["projection"] = verify(base, variant, row["steps"])
        cert["replay"] = []
        for scene in (base, variant):
            result = replay(scene)
            if cert["projection"]["answer"] is None and result.get("engine") != "ARE 1.2.0":
                raise Unsupported("General scenarios require native ARE 1.2.0 replay")
            if result.get("positive") != 1 or result.get("negative") != 0:
                raise ValueError("Replay checker controls failed")
            cert["replay"].append(result)
        cert["validity"] = "passed"
    except Unsupported as err:
        cert["reason"] = str(err)
    except (KeyError, ValueError, TypeError, RuntimeError, IndexError) as err:
        cert.update(validity="failed", reason=str(err))
    cert["audit_sha256"] = fingerprint(cert)
    return cert, data


def historical_calendar(study, sources):
    """复核原有 similar_flood 的日历选择，并保留旧运行本身的协议。"""
    from build_phase2_variants import build_similar_flood

    sid = "scenario_universe_26_oqrczt"
    runs = [
        r
        for r in rows(study, "episodes")
        if r.get("phase") == 2 and r["scenario_id"] == sid and r["condition"] == "similar_flood"
    ]
    output = []
    for run in runs:
        base_paths = [
            sources / "execution" / (sid + ".json"),
            sources / "candidates/execution" / (sid + ".json"),
            sources / "variants/original/execution" / (sid + ".json"),
        ]
        base_path = next((p for p in base_paths if p.is_file()), None)
        report = dict(
            run_id=run["run_id"],
            protocol_sha256=run["protocol_sha256"],
            validity="pending",
            reason="Original calendar export unavailable",
        )
        if base_path:
            base = read(base_path)
            variant = sources / "variants/similar_flood/execution" / (sid + ".json")
            prefix = h256(("issue1-p2:" + sid).encode())[:32]
            data = (
                variant.read_bytes()
                if variant.exists()
                else encode_preserve(build_similar_flood(base, sid, "oqrczt", prefix)[0])
            )
            report.update(
                origin="archived" if variant.exists() else "reconstructed",
                variant_raw_sha256=h256(data),
                base_raw_sha256=h256(base_path.read_bytes()),
            )
            try:
                before, old = project(base)
                after, new = project(json.loads(data))
                report.update(base_histogram=old, variant_histogram=new, expected=before, observed=after)
                if before != after:
                    report.update(validity="failed", reason="Historical answer projection changed")
                else:
                    report["reason"] = "Native checker controls required"
            except Unsupported as exc:
                report["reason"] = str(exc)
        report["review_sha256"] = fingerprint(report)
        output.append(report)
    append(study, "historical_audits", output, ("review_sha256",))
    return Counter(r["validity"] for r in output)


def audit(study, sources, native_runs=None, offline=False):
    from .plan import matrix

    replay_cache = {r["input_sha256"]: r for r in rows(study, "native_replays")} if offline else {}
    if not sources.is_dir():
        raise ValueError("Expected source directory")
    batch = []
    for row in matrix(study):
        sid, cap = row["scenario_id"], row["capability"]
        paths = [
            sources / cap / (sid + ".json"),
            sources / "candidates" / cap / (sid + ".json"),
            sources / "variants" / "original" / cap / (sid + ".json"),
            sources / (sid + ".json"),
        ]
        source = next((p for p in paths if p.is_file()), None)
        raw = source.read_bytes() if source else None

        def adapter(scene):
            cache = native_runs / "checker_cache.json" if native_runs else None
            key = fingerprint([h256(encode_preserve(scene)), cap, row["protocol_sha256"]])
            if key in replay_cache:
                cached = replay_cache[key]
                if (
                    fingerprint(dict(input_sha256=key, evidence=cached["evidence"]))
                    != cached["evidence_sha256"]
                ):
                    raise ValueError("Cached native evidence hash mismatch")
                return cached["evidence"]
            evidence = native.replay(scene, cap, row["protocol_sha256"], cache)
            payload = dict(input_sha256=key, evidence=evidence)
            payload["evidence_sha256"] = fingerprint(payload)
            append(study, "native_replays", [payload], ("evidence_sha256",))
            replay_cache[key] = payload
            return evidence

        cert, data = certify(raw, row, adapter)
        if data is not None:
            blob(study, "artifacts", data)
        record = dict(row, **{k: v for k, v in cert.items() if k not in row})
        record["scheduled_events"] = cert.get("projection", {}).get("scheduled_events", [])
        record["markers"] = [
            {k: v for k, v in edit.items() if k.endswith("_marker")} for edit in cert["edits"]
        ]
        record["certificate_file_sha256"] = blob(study, "certificates", encode_preserve(cert))
        batch.append(record)
    with locked(study / "execution.lock"):
        append(study, "variants", batch, ("audit_sha256",))
        save(study / "current_audits.json", {r["variant_id"]: r["audit_sha256"] for r in batch})
    return dict(
        validity=Counter(c["validity"] for c in batch), historical_oqrczt=historical_calendar(study, sources)
    )


def admit(study, row, record):
    stored = record["certificate_file_sha256"]
    raw_cert = (study / "certificates" / (stored + ".json")).read_bytes()
    if h256(raw_cert) != stored:
        raise ValueError("Stored certificate hash differs")
    cert = json.loads(raw_cert)
    if any(record.get(k) != v for k, v in cert.items()):
        raise ValueError("Certificate differs from manifest")
    digest = cert.pop("audit_sha256")
    if (
        cert["validity"] != "passed"
        or fingerprint(cert) != digest
        or cert["plan_cell_sha256"] != fingerprint(row)
        or cert["protocol_sha256"] != row["protocol_sha256"]
        or cert["variant_id"] != row["variant_id"]
    ):
        raise ValueError("Invalid audit certificate")
    for folder, sha in [("artifacts", cert["variant_raw_sha256"]), ("protocols", row["protocol_sha256"])]:
        path = study / folder / (sha + ".json")
        if h256(path.read_bytes()) != sha:
            raise ValueError("Bound bytes changed: " + folder)
    return study / "artifacts" / (cert["variant_raw_sha256"] + ".json")
