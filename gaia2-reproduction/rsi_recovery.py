"""Supervise frozen GAIA2 live runs without changing their runner or protocol.

The parent holds the campaign lock. Only unscored, recoverable attempts are
archived before publication to episodes.jsonl. The native per-request budget,
pacer, simulation clock and request timeout remain in force.
"""

import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.error import HTTPError

from rsi import archive as a
from rsi import execute, plan
from rsi.native import runtime_identity

# The provider's "lifetime" field on this key is a daily balance. Local caps
# are independent and never reset when a provider reports a fresh allowance.
WINDOWS = {"3h": 10800, "12h": 43200}
TRANSIENT = {
    "APITimeoutError",
    "TimeoutError",
    "ReadTimeout",
    "ConnectTimeout",
    "APIConnectionError",
    "RateLimitError",
}
PROBE_ERRORS = {
    "TimeoutError",
    "URLError",
    "ConnectionError",
    "ConnectionResetError",
    "RemoteDisconnected",
    "HTTPError",
}


def recoverable(reason):
    return reason == "Insufficient remaining budget" or reason in {
        "Unknown balance or price: " + name for name in PROBE_ERRORS
    }


def state(study):
    path = study / "budget.json"
    return a.read(path) if path.exists() else {"spent": 0, "reserved": {}, "charges": [], "paused": None}


def holds(study, since=None):
    # A timeout with no response header may still be billed. Preserve its
    # maximum possible cost across restarts and across provider reset periods.
    markers = (a.read(p) for p in (study / "attempts").glob("live-*/*/retry.json"))
    return sum(execute.money(m["hold"]) for m in markers if since is None or m["at"] > since)


def remaining(study, previous, ceiling, now):
    prior = [state(p) for p in previous]
    current = state(study)
    if current["reserved"] or any(b["reserved"] for b in prior):
        raise execute.Paused("Outstanding reservations require reconciliation")
    reason = current["paused"]
    if reason and not recoverable(reason):
        raise execute.Paused(reason)
    held = holds(study)
    all_held = held + sum(holds(p) for p in previous)
    caps = {
        "study": ceiling["study"] - held,
        "lifetime": ceiling["lifetime"] - all_held - sum(b["spent"] for b in prior),
    }
    available = {k: v - current["spent"] for k, v in caps.items()}
    for k, window in WINDOWS.items():

        def used(b, window=window):
            return sum(c for ts, c in b["charges"] if ts > now - window)

        recent = sum(holds(p, since=now - window) for p in (*previous, study))
        caps[k] = ceiling[k] - recent - sum(used(b) for b in prior)
        available[k] = caps[k] - used(current)
    return caps, available


def balance(probe):
    try:
        remote = probe()
    except HTTPError as exc:
        if exc.code not in (408, 429) and exc.code < 500:
            raise
        return None
    except OSError:
        return None
    # An overdrawn provider window can be negative until reset.
    return min(execute.money(max(v, 0.0)) for v in (remote["lifetime"], remote["3h"], remote["12h"]))


def admit_wave(study, previous, ceiling, bound, workers, probe, clock, sleep):
    """Probe while idle. No worker, request reservation or budget lock sleeps here."""
    path = study / "waiting.json"
    delay = 30
    while True:
        now = clock()
        caps, local = remaining(study, previous, ceiling, now)
        if min(local["lifetime"], local["study"]) < bound:
            raise execute.Paused("Local experiment or study limit reached")
        remote = balance(probe)
        capacity = min(remote or 0, *local.values())
        if capacity >= bound:
            # The frozen client treats the daily provider ceiling as permanent.
            # Only reset its cached snapshot at a quiescent boundary after a
            # fresh probe. Local spend, charges and reservations stay intact.
            with a.locked(study / "budget.lock"):
                b = state(study)
                if b["reserved"] or (b["paused"] and not recoverable(b["paused"])):
                    raise execute.Paused("Budget changed during recovery")
                b.pop("probe_cache", None)
                b.pop("provider_ceilings", None)
                b["paused"] = None
                a.save(study / "budget.json", b)
            if path.exists():
                print("Balance verified, resuming", study.name, flush=True)
                path.unlink(missing_ok=True)
            return caps, min(workers, int(capacity / bound))
        why = "balance_probe" if remote is None else "provider_quota" if remote < bound else "rolling_limit"
        a.save(path, {"reason": why, "checked_at": now, "next_check": now + delay, "available": remote})
        print("Waiting", study.name, why, "next probe in", delay, "s", flush=True)
        sleep(delay)
        delay = min(delay * 2, 300)


def retry_reason(job, result, paused, bound, probe):
    if result["score"] is not None:
        return None
    manifest = job / "native/run_manifest.json"
    counts = a.read(manifest).get("request_counts", {}) if manifest.exists() else {}
    for kind in sorted(TRANSIENT):
        if counts.get("agent_error_" + kind):
            return kind
    # Gateways sometimes surface depleted credit as a generic HTTP error.
    # Require confirmation from the provider before replaying such a task.
    if any(
        counts.get("agent_error_" + k) for k in ("APIStatusError", "BadRequestError", "InternalServerError")
    ):
        remote = balance(probe)
        if remote is not None and remote < bound:
            return "provider_quota"
    if counts.get("agent_error_Paused") and recoverable(paused):
        return "budget"
    return None


def suspend(study, row, result, bound, now, probe=execute.probe):
    """Rename the entire failed attempt atomically, including its retry marker."""
    job = study / "runs" / ("live-" + row["variant_id"])
    reason = retry_reason(job, result, state(study)["paused"], bound, probe)
    if not reason:
        a.append(study, "episodes", [result], ("run_id", "protocol_sha256"))
        return False
    root = study / "attempts" / job.name
    root.mkdir(parents=True, exist_ok=True)
    attempt = 1 + len(list(root.glob("*/retry.json")))
    counts = a.read(job / "native/run_manifest.json")["request_counts"]
    uncertain = sum(counts.get("agent_error_" + k, 0) for k in TRANSIENT - {"RateLimitError"})
    marker = {
        "reason": reason,
        "hold": bound * uncertain,
        "at": now,
        "retry_after": now + min(30 * 2 ** min(4, attempt - 1), 300),
    }
    a.save(job / "retry.json", marker)
    job.rename(root / str(attempt))
    print("Suspended", job.name, reason, "attempt", attempt, flush=True)
    return True


def run(study, *, cells, previous, workers, ceiling, probe=execute.probe, clock=time.time, sleep=time.sleep):
    """Run a verified pilot or matrix. Call again with the same cells after a restart."""
    study = Path(study).resolve()
    previous = tuple(previous)
    if any(not (p / "budget.json").is_file() for p in previous):
        raise execute.Paused("Previous study ledger missing")
    if workers < 1 or not cells:
        raise ValueError("Expected a positive worker count and a nonempty plan")
    with a.locked(study / "execution.lock"):
        protocol_id = a.read(study / "study.json")["protocol_sha256"]
        protocol = a.read(study / "protocols" / (protocol_id + ".json"))
        if ceiling["study"] != protocol["study_cap_usd"]:
            raise ValueError("Study budget differs from protocol")
        for key in ("study", "lifetime", "3h", "12h"):
            execute.money(ceiling[key])
        bound = execute.request_bound({"max_tokens": protocol["agent_max_tokens"]})
        planned = {r["variant_id"]: r for r in plan.matrix(study)}
        certs = a.current_variants(study)
        done = {r["variant_id"] for r in a.rows(study, "episodes") if r.get("transport") == "live"}
        identity = runtime_identity()
        pending = deque()
        seen = set()
        for row in cells:
            vid = row["variant_id"]
            if vid in seen or planned.get(vid) != row or row["protocol_sha256"] != protocol_id:
                raise ValueError("Duplicate or unplanned variant")
            seen.add(vid)
            if vid in done:
                continue
            cert = certs[vid]
            execute.admit(study, row, cert)
            if not cert["replay"] or any(e["runtime_identity"] != identity for e in cert["replay"]):
                raise ValueError("Runtime differs from certified replay")
            pending.append(row)
        if (study / "complete.json").exists() and pending:
            raise ValueError("Completed study has missing episodes")
        launched = 0
        while pending:
            # Retry only after backoff, including after a supervisor restart.
            retry_at = max(
                (a.read(p)["retry_after"] for p in (study / "attempts").glob("live-*/*/retry.json")),
                default=0,
            )
            now = clock()
            if retry_at > now:
                a.save(study / "waiting.json", {"reason": "backoff", "next_check": retry_at})
                sleep(retry_at - now)
            caps, width = admit_wave(study, previous, ceiling, bound, workers, probe, clock, sleep)
            draining = False
            with ThreadPoolExecutor(width) as pool:
                running = {}
                while running or (pending and not draining):
                    while pending and not draining and len(running) < width:
                        row = pending.popleft()
                        future = pool.submit(execute.live, study, row, certs[row["variant_id"]], caps, 3.4)
                        running[future] = row
                        launched += 1
                    finished, _ = wait(running, return_when=FIRST_COMPLETED)
                    for future in finished:
                        row = running.pop(future)
                        result = future.result()
                        if suspend(study, row, result, bound, clock(), probe):
                            pending.appendleft(row)
                            draining = True
                    if state(study)["paused"]:
                        draining = True
        return {"launched": launched, "paused": state(study)["paused"]}
