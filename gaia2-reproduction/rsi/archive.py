"""管理研究目录中的证据。bootstrap 按运行及协议指纹导入历史行，保留未执行的排期。
append 在文件锁内按键去重并原子发布新快照；blob 以实际字节寻址。status 汇总派生索引。
"""

import fcntl
import os
import re
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

from build_phase2_variants import encode_preserve, h256
from erl_memory import fingerprint as fingerprint
from run_phase2_matrix import lines, read

ROOT = Path(__file__).resolve().parent.parent
STORES = ("episodes", "schedule_ledger", "variants", "diagnoses", "skill_stats", "decisions")


@contextmanager
def locked(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        tmp = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def save(path, value):
    atomic(path, encode_preserve(value) + b"\n")


def freeze(path, data):
    with locked(path.parent / ".freeze.lock"):
        if path.exists() and path.read_bytes() != data:
            raise ValueError(f"Frozen input changed: {path}")
        if not path.exists():
            atomic(path, data)


def blob(study, kind, data):
    sha = h256(data)
    freeze(study / kind / (sha + ".json"), data)
    return sha


def rows(study, name):
    path = study / (name + ".jsonl")
    return lines(path) if path.exists() else []


def append(study, name, batch, keys):
    path = study / (name + ".jsonl")
    with locked(path.with_suffix(".lock")):
        old = rows(study, name)
        index = {tuple(r[k] for k in keys): r for r in old}
        added = []
        for row in batch:
            key = tuple(row[k] for k in keys)
            if key in index and index[key] != row:
                if (
                    name in ("episodes", "schedule_ledger")
                    and dict(row, source_ref=index[key].get("source_ref")) == index[key]
                ):
                    continue
                raise ValueError(f"Conflicting immutable {name} row {key}")
            if key not in index:
                index[key] = row
                added.append(row)
        if added or not path.exists():
            atomic(path, b"".join(encode_preserve(r) + b"\n" for r in old + added))
        return len(added)


def safe_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]+", value) or value in {".", ".."}:
        raise ValueError(f"Invalid identifier: {value!r}")
    return value


def bootstrap(phase1, phase2, protocol_dir, out):
    for name in STORES:
        append(out, name, [], ())
    for path in sorted(protocol_dir.glob("*protocol*.json")):
        blob(out, "protocols", path.read_bytes())
    historical = read(protocol_dir / "phase2-protocol.json")
    runtime_keys = (
        "agent",
        "agent_temperature",
        "agent_max_tokens",
        "agent_stop_sequences",
        "thinking",
        "judge_model",
        "judge_temperature",
        "stop_token_ids",
        "request_timeout",
        "judge_request_timeout",
        "scenario_timeout",
    )
    protocol = {k: historical[k] for k in runtime_keys if k in historical}
    from run_phase2_matrix import digest

    protocol.update(
        protocol_version="rsi-v1",
        runner_sha256=digest(ROOT / "run_react.py"),
        dataset_revision=read(ROOT / "data/manifest.json")["revision"],
        filesystem_revision="132e26376f5e963bb59f64bcccdd02188cb08dee",
        are_version="1.2.0",
        agent_min_interval_seconds=3.4,
        study_cap_usd=24,
        controller_sha256={p.name: digest(p) for p in sorted((ROOT / "rsi").glob("*.py"))},
    )
    protocol_hash = blob(out, "protocols", encode_preserve(protocol))
    freeze(out / "study.json", encode_preserve({"protocol_sha256": protocol_hash}))
    for phase, path in ((1, phase1), (2, phase2)):
        if path.is_dir():
            options = (
                ["results.phase1-final.jsonl", "results.phase1.jsonl"]
                if phase == 1
                else ["results.phase2.final.jsonl"]
            )
            path = next((path / n for n in options if (path / n).is_file()), path / options[0])
        episodes, schedule = [], []
        for i, entry in enumerate(lines(path), 1):
            row = dict(entry, phase=phase, source_ref=f"phase{phase}#L{i}")
            if phase == 1 and "run_id" not in row:
                row["run_id"] = f"{row['scenario_id']}-{row['repeat']}-{row['condition']}"
            row.setdefault("protocol_sha256", None)
            if row["status"] in ("pending", "deferred"):
                schedule.append(row)
                continue
            row.update(
                pair_id=None,
                variant_id=row.get("variant_sha256"),
                repeat=row.get("repeat"),
                notification_seen=row.get("notified"),
                body_seen=row.get("exposed"),
                body_opened=None,
                evidence_level="summary_only",
                findings=[],
                trace_refs=[],
                cost_usd=row.get("agent_cost_usd"),
            )
            episodes.append(row)
        for name, batch in [("episodes", episodes), ("schedule_ledger", schedule)]:
            append(out, name, batch, ("run_id", "protocol_sha256"))
    if not (out / "qd_archive.json").exists():
        save(out / "qd_archive.json", {})
    return status(out)


def current_variants(study):
    manifests = rows(study, "variants")
    pointer = study / "current_audits.json"
    if not pointer.exists():
        return {r["variant_id"]: r for r in manifests}
    latest = read(pointer)
    return {r["variant_id"]: r for r in manifests if latest.get(r["variant_id"]) == r["audit_sha256"]}


def status(study):
    read(study / "study.json")
    eps = rows(study, "episodes")
    hist = [r for r in eps if r.get("phase") in (1, 2)]
    certs = current_variants(study)
    diag = {(r["run_id"], r["protocol_sha256"]): r for r in rows(study, "diagnoses")}
    failures = Counter(f["label"] for d in diag.values() for f in d["findings"])
    qd = read(study / "qd_archive.json")
    decisions = {r["group_id"]: r["status"] for r in rows(study, "decisions")}
    budget_file = study / "budget.json"
    ledger = read(budget_file) if budget_file.exists() else dict(spent=0, reserved={}, paused=None)
    budget = dict(
        spent=ledger["spent"],
        reserved=sum(ledger["reserved"].values()),
        in_flight=len(ledger["reserved"]),
        paused=ledger["paused"],
    )
    return dict(
        terminal=len(hist),
        scored=sum(r.get("score") is not None for r in hist),
        schedule=len(rows(study, "schedule_ledger")),
        phase2_protocols=Counter(r["protocol_sha256"] for r in hist if r["phase"] == 2),
        archive_cells=len(qd),
        skill_statuses=Counter(decisions.values()),
        validity=Counter(r["validity"] for r in certs.values()),
        budget=budget,
        live_runs=sum(r.get("transport") == "live" for r in eps),
        replay_runs=len(rows(study, "replay_episodes")),
        top_failure_modes=dict(failures.most_common(6)),
    )
