"""Recount the four-system GAIA2 trajectory release from its published judgments."""

import argparse
import csv
import json
import re
import ssl
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


REPOSITORY = "XueyangFeng/POrchestra"
REVISION = "b68106eadc780dc1e7f46671e95bd431931c4f8d"
RAW_ROOT = f"https://raw.githubusercontent.com/{REPOSITORY}/{REVISION}/"
LINK_ROOT = f"https://github.com/{REPOSITORY}/blob/{REVISION}/"
SYSTEMS = {
    "POrchestra": "",
    "Claude Code": "claude-code/",
    "Codex": "codex/",
    "OpenCode": "opencode/",
}
CAPABILITIES = ("Adaptability", "Execution", "Search", "Time")
OUTCOMES = {"Correct": True, "Incorrect / not passed": False}
INDEX_ROW = re.compile(r"^\| \[.*?\]\((scenario_universe_\w+/README\.md)\) \| (.+) \|$")
JUDGMENT = re.compile(
    r"<summary>Judging rationale</summary>\s*```[^\n]*\n(.*?)\n```",
    flags=re.DOTALL,
)
JUDGMENT_KINDS = {
    "count_mismatch": "动作计数不一致",
    "unmatched_action": "参考动作未匹配",
    "turn_mismatch": "评分回合不一致",
    "other_or_missing": "其他或无具体判词",
}
TLS_CONTEXT = ssl.create_default_context()


def read_source(path):
    for attempt in range(3):
        try:
            with urlopen(RAW_ROOT + path, timeout=25, context=TLS_CONTEXT) as response:
                return response.read().decode("utf-8")
        except (URLError, TimeoutError) as error:
            if attempt == 2 or isinstance(error, HTTPError) and 400 <= error.code < 500:
                raise


def read_index(config):
    system, round_number = config
    directory = f"trajectories/{SYSTEMS[system]}round{round_number}/"
    index_path = directory + "README.md"
    rows = []
    capability = None
    for line in read_source(index_path).splitlines():
        if line.startswith("## "):
            capability = line[3:].strip()
        match = INDEX_ROW.fullmatch(line)
        if match is None:
            continue
        task_path, remaining_columns = match.groups()
        columns = remaining_columns.split(" | ")
        outcomes = [OUTCOMES[cell] for cell in columns if cell in OUTCOMES]
        if len(outcomes) != 1 or capability not in CAPABILITIES:
            raise ValueError(f"Unexpected row in {index_path}: {line[-240:]}")
        rows.append({
            "system": system,
            "round": round_number,
            "capability": capability,
            "scenario_id": task_path.split("/")[0],
            "passed": outcomes[0],
            "trace_path": directory + task_path,
        })
    counts = Counter(row["capability"] for row in rows)
    keys = {(row["scenario_id"], row["capability"]) for row in rows}
    if counts != Counter({name: 32 for name in CAPABILITIES}) or len(keys) != 128:
        raise ValueError(f"Expected 32 distinct tasks per capability in {index_path}; got {counts}")
    return rows


def read_judgment(row):
    page = read_source(row["trace_path"])
    match = JUDGMENT.search(page)
    rationale = match.group(1).strip() if match else None
    primary = " ".join(rationale.lower().split()) if rationale else ""
    if primary.startswith("failure: agent and oracle counters do not match"):
        kind = "count_mismatch"
    elif primary.startswith("failure: agent did not perform the following oracle tool call"):
        kind = "unmatched_action"
    elif primary.startswith("validation called at turn"):
        kind = "turn_mismatch"
    else:
        kind = "other_or_missing"
    return {**row, "judgment_kind": kind, "judgment_rationale": rationale}


def shared_failure_rows(rows):
    by_case = defaultdict(list)
    for row in rows:
        by_case[(row["capability"], row["scenario_id"])].append(row)

    common_time_ids = sorted(
        scenario_id
        for (capability, scenario_id), samples in by_case.items()
        if capability == "Time" and len(samples) == 12 and not any(row["passed"] for row in samples)
    )
    inspected = {*common_time_ids, "scenario_universe_22_ci06m6"}
    return [row for row in rows if row["scenario_id"] in inspected and not row["passed"]], common_time_ids


def export_results(output, rows, examples, common_time_ids):
    output.mkdir(parents=True, exist_ok=True)
    with (output / "judgments.csv").open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=["system", "round", "capability", "scenario_id", "passed", "source"])
        writer.writeheader()
        for row in rows:
            writer.writerow({**{name: row[name] for name in writer.fieldnames if name in row}, "source": LINK_ROOT + row["trace_path"]})

    audited = [{**row, "source": LINK_ROOT + row["trace_path"]} for row in examples]
    (output / "fail_case_judgments.json").write_text(json.dumps(audited, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    time_samples = [row for row in audited if row["scenario_id"] in common_time_ids]
    by_case = {
        scenario_id: Counter(row["judgment_kind"] for row in time_samples if row["scenario_id"] == scenario_id)
        for scenario_id in common_time_ids
    }
    if any(sum(counts.values()) != len(SYSTEMS) * 3 for counts in by_case.values()):
        raise ValueError("Common Time cases must contain every system and round")
    time_counts = {
        "totals": Counter(row["judgment_kind"] for row in time_samples),
        "by_scenario": by_case,
    }
    (output / "time_failure_counts.json").write_text(json.dumps(time_counts, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    lines = [
        "# POrchestra 作者公开轨迹复核",
        "",
        "从作者发布的 12 份逐题索引重新统计，以索引中的 Correct 判定为准。每套系统在同样的 128 道题上运行三轮。",
        "这是作者另行发布的四系统对照。论文表 1 比较不同子 Agent 模型和方法，作者轨迹索引未列四系统每轮所用的模型。此次复核没有发起模型调用。",
        f"[数据版本](https://github.com/{REPOSITORY}/tree/{REVISION}/trajectories) · [论文表 1](https://arxiv.org/html/2610.13485#S4.T1)",
        "",
        "| 系统 | 动态适应 | 执行 | 搜索 | Time | 总体 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for system in SYSTEMS:
        selected = [row for row in rows if row["system"] == system]
        cells = []
        for name in (*CAPABILITIES, None):
            matching = [row for row in selected if name is None or row["capability"] == name]
            passed = sum(row["passed"] for row in matching)
            cells.append(f"{passed}/{len(matching)}（{passed / len(matching):.1%}）")
        lines.append("| " + " | ".join([system, *cells]) + " |")

    lines.extend([
        "",
        f"Time 共 32 个不同场景。其中 {len(common_time_ids)} 个场景在四套系统各三轮、合计 12 次中全部失败。",
        "`judgments.csv` 保留 1,536 条运行结果与来源，`fail_case_judgments.json` 保留全部共同失败 Time 题及一个动态适应案例的判词。",
        "",
        "### 共同失败 Time 题的首要判词",
        "",
        "这里统计裁判先报告的失败原因。参考动作未匹配可能涉及工具参数、语义或时间条件，需要结合运行轨迹判断。",
        "",
        "| 场景 | " + " | ".join(JUDGMENT_KINDS.values()) + " |",
        "|---|" + "---:|" * len(JUDGMENT_KINDS),
    ])
    for scenario_id, counts in by_case.items():
        lines.append("| `" + scenario_id + "` | " + " | ".join(str(counts[kind]) for kind in JUDGMENT_KINDS) + " |")
    lines.append("| 合计 | " + " | ".join(str(time_counts["totals"][kind]) for kind in JUDGMENT_KINDS) + " |")
    (output / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).parent / "results" / "porchestra")
    args = parser.parse_args()

    configs = [(system, round_number) for system in SYSTEMS for round_number in range(1, 4)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        indexes = list(pool.map(read_index, configs))
        expected = {(row["scenario_id"], row["capability"]) for row in indexes[0]}
        for config, index in zip(configs, indexes):
            if {(row["scenario_id"], row["capability"]) for row in index} != expected:
                raise ValueError(f"Mismatched task set: {config}")
        rows = [row for index in indexes for row in index]
        sample_rows, common_time_ids = shared_failure_rows(rows)
        examples = list(pool.map(read_judgment, sample_rows))

    export_results(args.output_dir, rows, examples, common_time_ids)
    print(f"Recounted {len(rows)} judgments and extracted {len(examples)} failure records into {args.output_dir}")


if __name__ == "__main__":
    main()
