"""python -m rsi 的命令入口。evolve 选择发现集证据、种子和新版本上限，输出 JSON 摘要。"""

import argparse
import json
from pathlib import Path

from .archive import bootstrap, status
from .diagnose import diagnose
from .evolve import evolve
from .execute import Paused, run
from .plan import plan, update
from .validity import audit


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m rsi")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, paths in [
        ("bootstrap", ["phase1", "phase2", "protocol-dir", "out"]),
        ("diagnose", ["study"]),
        ("plan", ["study", "split", "skills"]),
        ("audit", ["study", "sources"]),
        ("run", ["study"]),
        ("update", ["study"]),
        ("evolve", ["study", "skills"]),
        ("status", ["study"]),
    ]:
        p = sub.add_parser(name)
        for key in paths:
            p.add_argument("--" + key, required=True, type=Path)
        if name in ("diagnose", "audit"):
            p.add_argument("--native-runs", type=Path)
            p.add_argument(
                "--allow-summary-evidence" if name == "diagnose" else "--offline", action="store_true"
            )
        elif name == "plan":
            p.add_argument("--seed", required=True, type=int)
            p.add_argument("--design", required=True, choices=["paired"])
            p.add_argument("--max-pairs", required=True, type=int)
        elif name == "run":
            p.epilog = (
                "Live actor: DeepSeek on the USTC endpoint, with the frozen local JJ judge. "
                "Set OPENAI_API_KEY, DEMO_FS_PATH, RSI_CONTEXT_TOKENS (model input ceiling), "
                "RSI_INPUT_USD_PER_MTOK and RSI_OUTPUT_USD_PER_MTOK (upper prices). "
                "Study cap: USD 24. The ledger retains unresolved charges. "
                "Replay optionally reads replay_inputs.jsonl with variant_raw_sha256, protocol_sha256, run_id, status and score."
            )
            mode = p.add_mutually_exclusive_group(required=True)
            mode.add_argument("--dry-run", action="store_true")
            mode.add_argument("--execute", action="store_true")
            p.add_argument("--transport", choices=["replay"])
            for key in (
                "max-runs",
                "workers",
                "min-request-interval",
                "budget-3h",
                "budget-12h",
                "budget-lifetime",
            ):
                p.add_argument("--" + key, type=int if key in ("max-runs", "workers") else float)
        elif name == "update":
            p.add_argument("--discovery-only", action="store_true")
        elif name == "evolve":
            p.add_argument("--max-new", default=4, type=int)
            p.add_argument("--seed", default=20261207, type=int)
            p.add_argument(
                "--allow-replay",
                action="store_true",
                help="use replay if discovery has no paired live scores",
            )
    opts = vars(parser.parse_args(argv))
    name = opts.pop("command")
    if (
        name == "run"
        and opts["dry_run"]
        and any(
            v is not None for k, v in opts.items() if k not in ("study", "dry_run", "execute", "transport")
        )
    ):
        parser.error("Live limits require --execute")
    try:
        result = {
            "bootstrap": bootstrap,
            "diagnose": diagnose,
            "plan": plan,
            "audit": audit,
            "run": run,
            "update": update,
            "evolve": evolve,
            "status": status,
        }[name](**opts)
    except (OSError, ValueError, TypeError, KeyError, Paused) as exc:
        parser.exit(2, f"{name}: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
