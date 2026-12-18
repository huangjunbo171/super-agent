"""Plot Qoder within-task deltas from the verified archive."""
import argparse
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.font_manager import FontProperties


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("font", help="Path to Chinese font file")
    args = p.parse_args()
    root = Path(__file__).resolve().parent
    data = json.loads((root / "verified.json").read_text())["summary"]["comparisons"]
    conditions = [
        ("草案邮件 v4", "add_cross_app_chatter/v4"),
        ("强制中止邮件 v8", "add_cross_app_chatter/v8"),
        ("记录内取消说明 v9", "annotate_existing_records/v9"),
    ]
    font = FontProperties(fname=args.font, size=11)
    fig, ax = plt.subplots(figsize=(7.4, 2.55))
    fig.subplots_adjust(left=0.35, right=0.97, top=0.94, bottom=0.29)
    ax.axvline(0, linewidth=1, color="#8996a2", linestyle="--")
    labels = []
    endpoints = [0]
    for y, (name, key) in zip((2, 1, 0), conditions, strict=True):
        row = data[key]
        delta = 100 * row["task_delta"]
        interval = row["task_ci95"]
        endpoints.extend(100 * v for v in (interval or [row["task_delta"]]))
        labels.append(f"{name}（{row['pairs']} 对）")
        if interval is not None:
            low, high = [100 * value for value in interval]
            ax.hlines(y, low, high, color="#176c62", linewidth=1.8)
            ax.vlines([low, high], y - 0.08, y + 0.08, color="#176c62", linewidth=1.1)
        ax.plot(delta, y, "o", color="#176c62", markersize=6)
    ax.set_yticks([2, 1, 0], labels, fontproperties=font)
    ax.set_ylim(-0.5, 2.5)
    extent = max(10, 10 * math.ceil(max(abs(v) for v in endpoints) / 10))
    ax.set_xlim(-extent - 2, extent + 2)
    ax.set_xlabel("变体相对原题的成功率差（百分点）", fontproperties=font, labelpad=8)
    ax.tick_params(axis="y", length=0)
    ax.spines[["top", "left", "right"]].set_visible(False)
    fig.savefig(root / "paired.png", dpi=250, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    main()
