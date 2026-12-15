"""执行冻结的配对块。离线模拟采用独立的内存场景、正反检查与逻辑时钟；
真实运行在启动前复验审计证书，在每次 actor 请求前用跨进程锁预留价格上界。
费用缺失时保留未结预留并暂停准入；run_react 的原有文件 pacer 约束所有 worker。
"""

import json
import math
import os
import subprocess
import sys
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from build_phase2_variants import make_cal_event
from run_phase2_matrix import digest

from .archive import (
    ROOT,
    append,
    atomic,
    current_variants,
    encode_preserve,
    fingerprint,
    lines,
    locked,
    read,
    rows,
    save,
)
from .diagnose import analyze
from .plan import matrix
from .validity import admit, certify, project


def money(value):
    if isinstance(value, bool) or value is None or not math.isfinite(float(value)) or float(value) < 0:
        raise ValueError("Unknown or invalid budget or price")
    return float(value)


def probe():
    req = urllib.request.Request(
        "https://api.llm.ustc.edu.cn/key/info",
        headers={"Authorization": "Bearer " + os.environ["OPENAI_API_KEY"]},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.load(resp)
    info = raw.get("info", raw)
    limits = {r["budget_duration"]: r for r in info["budget_limits"]}
    balances = {
        k: money(limits[k]["max_budget"]) - money(info["budget_limits_usage"][k]["current_spend"])
        for k in ("3h", "12h")
    }
    balances["lifetime"] = money(info["max_budget"]) - money(info["spend"])
    return balances


class Paused(RuntimeError):
    pass


class Budget:
    def __init__(self, study, caps, balances=probe, clock=time.time, probe_ttl_s=15.0):
        self.file = study / "budget.json"
        self.caps, self.balances, self.clock = caps, balances, clock
        self.probe_ttl_s = money(probe_ttl_s)

    def state(self):
        return (
            read(self.file) if self.file.exists() else dict(spent=0.0, reserved={}, charges=[], paused=None)
        )

    def pause(self, reason):
        with locked(self.file.with_suffix(".lock")):
            state = self.state()
            state["paused"] = state["paused"] or reason
            save(self.file, state)

    def _provider_remaining(self, state, now):
        windows = {"3h": 10800, "12h": 43200, "lifetime": None}
        cache = state.get("probe_cache")
        ceilings = state.setdefault("provider_ceilings", {})
        if cache is None or not 0 <= now - cache["at"] < self.probe_ttl_s:
            snapshot = self.balances()
            remote = {key: money(snapshot[key]) for key in windows}
            for key, seconds in windows.items():
                total = remote[key] + state["spent"]
                prior = ceilings.get(key)
                if prior is None or (seconds and now >= prior["at"] + seconds):
                    ceilings[key] = {"at": now, "total": total}
                else:
                    prior["total"] = min(prior["total"], total)
            state["probe_cache"] = {"at": now, "remote": remote}
        # A cached balance was observed before any intervening settlements.
        # Its ceiling stays fixed while spent and outstanding reservations advance.
        return [ceilings[key]["total"] - state["spent"] for key in windows]

    def reserve(self, bound, *, restart=False):
        with locked(self.file.with_suffix(".lock")):
            state = self.state()
            reason = state["paused"] or ""
            if (
                restart
                and not state["reserved"]
                and (
                    reason.startswith("Unknown balance or price") or reason == "Insufficient remaining budget"
                )
            ):
                state["paused"] = None
                state.pop("probe_cache", None)
            if state["paused"]:
                raise Paused(state["paused"])
            try:
                upper = money(bound)
                if upper <= 0:
                    raise ValueError("Missing positive request price bound")
                now = self.clock()
                remaining = self._provider_remaining(state, now)
                for key, duration in [("study", None), ("lifetime", None), ("3h", 10800), ("12h", 43200)]:
                    if key == "lifetime" and self.caps.get(key) is None:
                        continue
                    used = (
                        state["spent"]
                        if duration is None
                        else sum(v for ts, v in state["charges"] if ts > now - duration)
                    )
                    remaining.append(money(self.caps[key]) - used)
            except Exception as exc:
                state["paused"] = "Unknown balance or price: " + type(exc).__name__
                save(self.file, state)
                raise Paused(state["paused"]) from exc
            if upper + sum(state["reserved"].values()) > min(remaining):
                save(self.file, state)
                raise Paused("Insufficient remaining budget")
            token = uuid.uuid4().hex
            state["reserved"][token] = upper
            save(self.file, state)
            return token

    def release(self, token):
        with locked(self.file.with_suffix(".lock")):
            state = self.state()
            del state["reserved"][token]
            save(self.file, state)

    def reconcile(self, token, cost):
        with locked(self.file.with_suffix(".lock")):
            state = self.state()
            try:
                actual = money(cost)
            except (TypeError, ValueError):
                state["paused"] = "Unknown response cost"
                save(self.file, state)
                raise Paused(state["paused"])
            bound = state["reserved"].pop(token)
            state["charges"].append([self.clock(), actual])
            state["spent"] += actual
            if actual > bound:
                state["paused"] = "Reported cost exceeded price bound"
            save(self.file, state)
            # A sibling can close admission while this paid request is in flight.
            # Deliver its response for recording. reserve() still blocks new calls.
            if state["paused"] and state["paused"] != "Insufficient remaining budget":
                raise Paused(state["paused"])


def request_bound(parameters):
    # Reserve the entire advertised model input limit plus this request's capped completion.
    # Site operators supply upper prices (USD per million tokens) and the model context ceiling.
    rates = [
        money(os.environ.get(k))
        for k in ("RSI_INPUT_USD_PER_MTOK", "RSI_OUTPUT_USD_PER_MTOK", "RSI_CONTEXT_TOKENS")
    ]
    if min(rates) <= 0:
        raise ValueError("Missing positive model price/context bounds")
    return (rates[0] * rates[2] + rates[1] * parameters["max_tokens"]) / 1_000_000


def guarded_request(create, pace, **kwargs):
    budget = Budget(Path(os.environ["RSI_LIVE_STUDY"]), json.loads(os.environ["RSI_BUDGET_CAPS"]))
    try:
        bound = request_bound(kwargs)
    except (TypeError, ValueError):
        bound = None
    try:
        token = budget.reserve(bound)
    except Paused as exc:
        budget.pause(str(exc))
        raise
    try:
        pace()
        started = time.perf_counter()
        response = create(**kwargs)
        duration = time.perf_counter() - started
    except BaseException as exc:
        received = getattr(exc, "response", None)
        hdr_cost = received.headers.get("x-litellm-response-cost") if received is not None else None
        if received is None or (hdr_cost is None and getattr(received, "status_code", 0) >= 400):
            budget.release(token)
        else:
            budget.reconcile(token, hdr_cost)
        raise
    budget.reconcile(token, response.headers.get("x-litellm-response-cost"))
    return response, duration


def fixture(kind):
    tasks = dict(
        duration_filter="Cancel events during the first fourteen days of next month lasting two hours or more.",
        busiest_day="Delete events on the day this week that has the most events and order Alien RPG stress dice.",
        apartment_filter="Save two-bedroom apartments with a minimum square footage of 800 in 753 32.",
        product_filter="Find the most expensive vinyl variant of available action figures.",
    )
    if kind not in tasks:
        kind = "duration_filter"
    cal = {
        k: make_cal_event(k, "Lecture", day + " 09:00:00", 120, "Work", "Office", "")
        for k, day in [("a", "2024-10-15"), ("b", "2024-10-15"), ("c", "2024-10-16"), ("nov", "2024-11-01")]
    }
    states = dict(
        Calendar={"events": cal},
        Contacts={},
        Emails={"user_email": "user@example.org", "folders": {"INBOX": {"emails": []}}},
        RentAFlat={
            "apartments": {"apt": dict(apartment_id="apt", bedrooms=2, square_footage=900, zip_code="753 32")}
        },
        Shopping={
            "products": {
                "p": {
                    "product_id": "p",
                    "name": "Alien RPG stress dice action figure",
                    "variants": {
                        "i": dict(
                            item_id="i",
                            price=20,
                            available=True,
                            options={"Material": "Vinyl", "Package": "plastic translucent tin"},
                        )
                    },
                }
            }
        },
    )
    scene = dict(
        metadata={"definition": {"start_time": 1728950400, "scenario_id": "fixture-" + kind}},
        apps=[dict(name=k, app_state=v) for k, v in states.items()],
        events=[
            dict(
                event_id="user",
                class_name="Event",
                event_type="USER",
                dependencies=[],
                event_time=1728950400,
                action=dict(
                    app="AgentUserInterface",
                    function="send_message_to_agent",
                    args=[dict(name="content", value=tasks[kind])],
                ),
            ),
        ],
    )
    # Fixed by the fixture author, independently of project() and the transform.
    target = dict(
        duration_filter={"delete": ["nov"], "recipients": []},
        busiest_day={"winners": ["2024-10-15"], "delete": ["a", "b"], "order": [["p", "i"]]},
        apartment_filter={"properties": ["apt"]},
        product_filter={"winners": [["p", "i", 20]]},
    )[kind]
    scene["events"].append(
        dict(
            event_id="oracle",
            event_type="AGENT",
            class_name="OracleEvent",
            dependencies=["user"],
            action=dict(
                app="Fixture",
                function="submit",
                operation_type="WRITE",
                args=[dict(name="answer", value=dict(target, contact_mail=[]))],
            ),
        )
    )
    return scene


def fixture_checker(scene):
    expected = scene["events"][1]["action"]["args"][0]["value"]
    projected = json.loads(encode_preserve(project(scene)[0]))

    def check(trajectory):
        return trajectory == [expected] and projected == expected

    return dict(engine="offline-fixture", positive=int(check([projected])), negative=int(check([])))


def simulate(study, cells, certs):
    output = []
    invalid = {r["pair_id"] for r in cells if certs[r["variant_id"]]["validity"] == "failed"}
    inputs = {(r["variant_raw_sha256"], r["protocol_sha256"]): r for r in rows(study, "replay_inputs")}
    for tick, row in enumerate(cells):
        if row["pair_id"] in invalid:
            continue
        record = certs[row["variant_id"]]
        evidence = dict(audit_sha256=record["audit_sha256"])
        recorded = None
        if record["validity"] == "passed":
            admit(study, row, record)
            recorded = inputs.get((record["variant_raw_sha256"], row["protocol_sha256"]))
        else:
            scene = fixture(row["family"])
            surrogate = dict(
                row,
                scenario_id=scene["metadata"]["definition"]["scenario_id"],
                base_sha256=None,
                source_revision=None,
            )
            surrogate["variant_id"] = fingerprint(["fixture", row["variant_id"]])
            cert, _ = certify(encode_preserve(scene), surrogate, fixture_checker)
            if cert["validity"] != "passed":
                raise ValueError("Replay fixture audit failed: " + cert.get("reason", ""))
            evidence.update(fixture_id=surrogate["scenario_id"], fixture_audit=cert)
        if recorded:
            score = recorded["score"]
            if score not in (0, 1, None):
                raise ValueError("Invalid recorded score")
            evidence["outcome_source"] = recorded["run_id"]
        else:
            score = int(not row["steps"] or int(row["variant_id"][:8], 16) % 3 != 0)
        output.append(
            dict(
                row,
                run_id="replay-" + fingerprint([row["variant_id"], evidence, recorded]),
                transport="replay",
                status=recorded["status"] if recorded else "success" if score else "failed",
                simulation="recorded" if recorded else "synthetic",
                **evidence,
                score=score,
                started_s=tick * 3.4,
                cost_usd=0.0,
                body_seen=None,
                findings=[],
            )
        )
    append(study, "replay_episodes", output, ("run_id", "protocol_sha256"))
    return dict(simulated=len(output), cost_usd=0)


def live(study, row, record, caps, interval):
    source = admit(study, row, record)
    protocol = read(study / "protocols" / (row["protocol_sha256"] + ".json"))
    if any(digest(ROOT / "rsi" / name) != sha for name, sha in protocol["controller_sha256"].items()):
        raise ValueError("Frozen controller changed")
    if digest(ROOT / "run_react.py") != protocol["runner_sha256"]:
        raise ValueError("Frozen runner changed")
    job = study / "runs" / ("live-" + row["variant_id"])
    result = dict(
        row,
        run_id=job.name,
        transport="live",
        score=None,
        status="interrupted",
        cost_usd=None,
        edits=record["edits"],
        audit_sha256=record["audit_sha256"],
    )
    if (job / "result.json").exists():
        return read(job / "result.json")
    job.mkdir(parents=True, exist_ok=True)
    launch = job / "launched"
    # A previous crash may have sent requests. Keep that attempt terminal.
    if launch.exists():
        return result
    data = source.read_bytes()
    if fingerprint(row) != record["plan_cell_sha256"] or digest(source) != record["variant_raw_sha256"]:
        raise ValueError("Artifact changed before launch")
    from build_phase2_variants import h256

    if h256(data) != record["variant_raw_sha256"]:
        raise ValueError("Dataset copy differs from certificate")
    ds = job / "dataset"
    atomic(ds / row["capability"] / (row["scenario_id"] + ".json"), data)
    env = dict(
        os.environ,
        GAIA2_RECORD_USAGE="1",
        RSI_LIVE_STUDY=str(study),
        RSI_BUDGET_CAPS=json.dumps(caps),
        GAIA2_AGENT_MIN_INTERVAL=str(interval),
        GAIA2_AGENT_PACER_FILE=os.environ.get("GAIA2_AGENT_PACER_FILE", "/tmp/gaia2_agent_pacer.lock"),
        FS_PATH=str(job / "fs"),
        HF_HUB_OFFLINE="1",
        JUDGE_API_KEY="local-only",
        LITELLM_LOCAL_MODEL_COST_MAP="True",
    )
    out = job / "native"
    cmd = [
        sys.executable,
        str(ROOT / "run_react.py"),
        "--execute",
        "--dataset",
        str(ds),
        "--output-dir",
        str(out),
        "--capability",
        row["capability"],
        "--limit",
        "1",
        "--repeats",
        "1",
        "--concurrency",
        "1",
        "--model",
        protocol["agent"],
        "--endpoint",
        "https://api.llm.ustc.edu.cn/v1",
        "--judge-provider",
        "openai",
        "--judge-model",
        Path(protocol["judge_model"]).name,
        "--judge-endpoint",
        "http://127.0.0.1:18371/v1",
        "--max-completion-tokens",
        str(protocol["agent_max_tokens"]),
        "--request-timeout",
        str(protocol["request_timeout"]),
        "--judge-request-timeout",
        str(protocol["judge_request_timeout"]),
        "--scenario-timeout",
        str(protocol["scenario_timeout"]),
    ]
    launch.touch(exist_ok=False)
    try:
        proc = subprocess.run(
            cmd, cwd=ROOT, env=env, capture_output=True, timeout=protocol["scenario_timeout"] + 60
        )
        manifest = read(out / "run_manifest.json")
        result["status"] = manifest["status"]
        calls = [c for c in manifest["runtime_verification"]["response_metadata"] if c["role"] == "agent"]
        if (
            calls
            and all(c.get("cost_usd") is not None for c in calls)
            and not manifest.get("request_counts", {}).get("agent_errors")
        ):
            result["cost_usd"] = sum(money(c["cost_usd"]) for c in calls)
        result["usage"] = {
            k: sum(c.get(k) or 0 for c in calls) for k in ("prompt_tokens", "completion_tokens")
        }
        if not proc.returncode and manifest["status"] == "completed":
            (native,) = lines(out / "output.jsonl")
            if native["task_id"] != row["scenario_id"] or native["metadata"]["has_exception"]:
                raise ValueError("Native result mismatch")
            result.update(native=native, status=native["metadata"]["status"], score=native["score"])
        result.update(analyze(result, study / "runs"))
    except subprocess.TimeoutExpired:
        result["status"] = "timeout"
        if Budget(study, caps).state()["reserved"]:
            Budget(study, caps).pause("Runner timed out with outstanding reservations")
    except (OSError, ValueError, KeyError) as exc:
        result.update(status="exception", score=None, diagnostic=str(exc))
    save(job / "result.json", result)
    return result


def run(
    study,
    dry_run=False,
    transport=None,
    execute=False,
    max_runs=None,
    workers=None,
    min_request_interval=None,
    budget_3h=None,
    budget_12h=None,
    budget_lifetime=None,
):
    study = study.resolve()
    cells = matrix(study)
    certs = current_variants(study)
    if not all(r["variant_id"] in certs for r in cells):
        raise ValueError("Audit the frozen matrix first")
    if dry_run and transport == "replay" and not execute:
        return simulate(study, cells, certs)
    if (
        not execute
        or dry_run
        or transport
        or not max_runs
        or max_runs < 1
        or not workers
        or workers < 1
        or min_request_interval is None
        or not math.isfinite(min_request_interval)
        or min_request_interval < 3.4
    ):
        raise ValueError("Live execution requires positive run and worker limits and interval >= 3.4 s")
    protocol = read(study / "protocols" / (read(study / "study.json")["protocol_sha256"] + ".json"))
    caps = {
        "study": money(protocol["study_cap_usd"]),
        "3h": money(budget_3h),
        "12h": money(budget_12h),
        "lifetime": budget_lifetime,
    }
    budget = Budget(study, caps)
    with locked(study / "execution.lock"):
        certs = current_variants(study)
        done = {r["variant_id"] for r in rows(study, "episodes") if r.get("transport") == "live"}
        blocks = {}
        for r in cells:
            blocks.setdefault(r["pair_id"], []).append(r)
        candidates = []
        for block in blocks.values():
            if all(certs[r["variant_id"]]["validity"] == "passed" for r in block):
                remaining = [r for r in block if r["variant_id"] not in done]
                if len(candidates) + len(remaining) <= max_runs:
                    candidates.extend(remaining)
        if not candidates:
            return dict(launched=0)
        from .native import runtime_identity

        identity = runtime_identity()
        for r in candidates:
            record = certs[r["variant_id"]]
            admit(study, r, record)
            if any(e.get("runtime_identity") != identity for e in record["replay"]):
                raise ValueError("ARE checker or filesystem differs from certified replay")
        # Probe balances and bounds before spawning any runner. Actual requests reserve again under lock.
        try:
            bound = request_bound(
                {
                    "max_tokens": read(study / "protocols" / (candidates[0]["protocol_sha256"] + ".json"))[
                        "agent_max_tokens"
                    ]
                }
            )
        except (TypeError, ValueError):
            bound = None
        budget.reconcile(budget.reserve(bound, restart=True), 0)

        def work(r):
            if budget.state()["paused"]:
                return 0
            result = live(study, r, certs[r["variant_id"]], caps, min_request_interval)
            append(study, "episodes", [result], ("run_id", "protocol_sha256"))
            return 1

        with ThreadPoolExecutor(workers) as pool:
            return dict(launched=sum(pool.map(work, candidates)), paused=budget.state()["paused"])
