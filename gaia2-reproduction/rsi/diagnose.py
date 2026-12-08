"""解析归档 checker 计数、HF 已完成动作及 lite 观测。analyze 保留逐条证据来源，
diagnose 按运行和协议保存内容寻址的诊断；基础设施错误单独归类，缺失暴露信息保持为空。
"""

import json
import re
from collections import Counter, defaultdict

from .archive import append, fingerprint, read, rows, safe_id

COUNTS = re.compile(r"Tool '([^']+)': Agent count (\d+), Oracle count (\d+)", re.I)
INFRA = {"completed_with_provider_errors", "timeout", "exception", "interrupted", "incomplete_run"}


def args(event):
    result = {}
    for arg in (event.get("action") or {}).get("args") or []:
        value = arg["value"]
        if arg.get("value_type") != "str" and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        result[arg["name"]] = value
    return result


def native_findings(trace, ref):
    def signature(e):
        a = e["action"]
        return a["app"], a["function"], fingerprint(args(e))

    def write(e):
        return (
            e.get("event_type") == "AGENT"
            and str((e.get("action") or {}).get("operation_type")).lower() == "write"
        )

    expected = [e for e in trace.get("events", []) if write(e) and e.get("class_name") == "OracleEvent"]
    observed = [
        e for e in trace["completed_events"] if write(e) and not (e.get("metadata") or {}).get("exception")
    ]
    if not expected:
        return []
    findings = []

    def note(label, obs, exp, tool):
        findings.append(
            dict(
                label=label,
                observed=obs,
                expected=exp,
                tool="__".join(tool),
                source_ref=ref,
                evidence_level="native_trace",
            )
        )

    by_tool = defaultdict(list)
    for e in observed:
        by_tool[signature(e)[:2]].append(e)
    positions = {e["event_id"]: i for i, e in enumerate(trace["completed_events"])}
    seen = {e["event_id"]: positions[e["event_id"]] for e in trace["completed_events"] if not write(e)}
    for e in expected:
        tool = signature(e)[:2]
        candidates = by_tool[tool]
        match = next((v for v in candidates if args(e) == args(v)), None)
        if match:
            candidates.remove(match)
            seen[e["event_id"]] = positions[match["event_id"]]
    for e in expected:
        tool = signature(e)[:2]
        if e["event_id"] in seen:
            for dep in e["dependencies"]:
                if dep in seen and seen[dep] > seen[e["event_id"]]:
                    note("premature_write", e["event_id"], {"after": dep}, tool)
            continue
        candidates = by_tool[tool]
        if candidates:
            got = args(candidates.pop(0))
            note(
                "answer_mismatch" if tool[1] == "send_message_to_user" else "wrong_argument",
                got,
                args(e),
                tool,
            )
        else:
            note("missing_write", 0, args(e), tool)
    counts = Counter(signature(e) for e in observed)
    for tool, extra in by_tool.items():
        for e in extra:
            note("duplicate_target" if counts[signature(e)] > 1 else "extra_write", args(e), None, tool)
    return findings


def analyze(row, native_runs=None, allow_summary=True):
    ref = row.get("source_ref", row["run_id"])
    root = native_runs / safe_id(row["run_id"]) / "native" if native_runs else None
    if root and (root.parent / "result.json").is_file():
        manifest = read(root.parent / "result.json")
        if all(manifest.get(k) == row.get(k) for k in ("run_id", "scenario_id", "protocol_sha256")):
            row = {**manifest, **row}
    native_rationale = None
    if root and (root / "output.jsonl").is_file():
        from .archive import lines

        native_rows = lines(root / "output.jsonl")
        if len(native_rows) == 1 and native_rows[0]["task_id"] == row["scenario_id"]:
            native_rationale = native_rows[0].get("metadata", {}).get("rationale")
            if native_rationale:
                ref = str(root / "output.jsonl")
    output = dict(
        run_id=row["run_id"],
        protocol_sha256=row["protocol_sha256"],
        trace_refs=[],
        findings=[],
        notification_seen=row.get("notification_seen", row.get("notified")),
        body_seen=row.get("body_seen", row.get("exposed")),
        body_opened=None,
        evidence_level="summary_only",
        category="infrastructure"
        if row["status"] in INFRA or row.get("score") is None
        else "agent_failure"
        if row.get("score") == 0
        else "success",
    )
    rationale = (
        native_rationale
        or row.get("rationale")
        or (row.get("native") or {}).get("metadata", {}).get("rationale")
        or ""
    )
    if (allow_summary or native_rationale) and output["category"] == "agent_failure":

        def add(label, observed, expected, tool):
            output["findings"].append(
                dict(
                    label=label,
                    observed=observed,
                    expected=expected,
                    tool=tool,
                    source_ref=ref,
                    evidence_level="summary_only",
                )
            )

        for tool, left, right in COUNTS.findall(rationale):
            a, b = int(left), int(right)
            if a != b:
                add("missing_write" if a < b else "extra_write", a, b, tool)
        missing = re.search(
            r"did not perform the following oracle tool call:\s*tool name:\s*(\S+)", rationale, re.I
        )
        if missing:
            add(
                "missing_write",
                "no checker match",
                rationale.split("List of matching attempts")[0].strip(),
                missing[1],
            )
    if native_runs is None:
        return output
    markers = [e for e in row.get("edits", []) if e.get("body_marker")]
    bodies = [e["body_marker"] for e in markers] or [row.get("exposure_marker")]
    senders = [e["notification_marker"] for e in markers if e.get("notification_marker")] or [
        row.get("notification_marker")
    ]
    mail_bodies = [e["body_marker"] for e in markers if e.get("notification_marker")] or [row.get("exposure_marker")]
    opened_ids = {v for e in markers if e["path"][0] == "Emails" for v in e["inserted_ids"]}
    if native_rationale:
        output["trace_refs"].append(ref)
    tool_returns = []
    history = []
    for folder in ("hf", "lite"):
        paths = list((root / folder).glob("*.json"))
        if len(paths) != 1:
            continue
        path = paths[0]
        trace = read(path)
        identity = trace.get("metadata", {}).get("definition", {}).get("scenario_id") or trace.get(
            "scenario_id"
        )
        if identity != row["scenario_id"] and (
            identity or not path.name.startswith(row["scenario_id"] + "_")
        ):
            continue
        output["trace_refs"].append(str(path))
        output["evidence_level"] = "native_trace"
        if folder == "lite":
            hist = trace.get("per_agent_interaction_histories", {})
            history.extend(
                str(m.get("content", ""))
                for h in hist.values()
                for m in h
                if m["role"] in ("tool", "tool-response", "environment", "user", "observation")
            )
        elif "completed_events" in trace:
            if row.get("condition") == "dynamic_interrupt" and not any(senders):
                for event in trace.get("events", []):
                    fields = args(event)
                    body = re.search(r"\[(P2DYN-[\w-]+)-\d+\]", str(fields.get("content", "")))
                    if event.get("event_type") == "ENV" and body and fields.get("sender"):
                        senders.append(fields["sender"])
                        bodies.append(body[1])
                        mail_bodies.append(body[1])
            if output["category"] == "agent_failure":
                output["findings"].extend(native_findings(trace, str(path)))
            for e in trace["completed_events"]:
                action = e.get("action") or {}
                metadata = e.get("metadata") or {}
                if e["event_type"] == "AGENT" and not metadata.get("exception"):
                    if metadata.get("return_value") is not None:
                        tool_returns.append(str(metadata["return_value"]))
                if action.get("function") == "create_and_add_email" and args(e).get("sender") in senders:
                    returned = (e.get("metadata") or {}).get("return_value")
                    if isinstance(returned, str):
                        opened_ids.add(returned.strip('"'))
                if (
                    e["event_type"] == "AGENT"
                    and action.get("app") == "Emails"
                    and action.get("function") in ("get_email_by_id", "get_email_by_index")
                    and not (e.get("metadata") or {}).get("exception")
                ):
                    result = str((e.get("metadata") or {}).get("return_value", ""))
                    if args(e).get("email_id") in opened_ids or any(t in result for t in mail_bodies if t):
                        output["body_opened"] = True
            if output["body_opened"] is None and opened_ids and row.get("score") is not None:
                output["body_opened"] = False
    for key, tokens, observations in (
        ("body_seen", bodies, history + tool_returns),
        ("notification_seen", senders, history),
    ):
        if observations and any(tokens):
            hit = any(token in obs for token in tokens if token for obs in observations)
            output[key] = True if hit else False if row.get("score") is not None else None
    return output


def diagnose(study, native_runs=None, allow_summary_evidence=False):
    native_runs = native_runs or study / "runs"
    batch = [analyze(r, native_runs, allow_summary_evidence) for r in rows(study, "episodes")]
    for d in batch:
        d["diagnosis_sha256"] = fingerprint(d)
    append(study, "diagnoses", batch, ("diagnosis_sha256",))
    return dict(
        categories=Counter(d["category"] for d in batch),
        findings=Counter(f["label"] for d in batch for f in d["findings"]),
    )
