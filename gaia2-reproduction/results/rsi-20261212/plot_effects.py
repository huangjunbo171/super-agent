"""Draw the paired v9 success-rate differences directly from the verified summary."""

import argparse
import json
from pathlib import Path


def plot(root, font):
    import matplotlib as mpl

    mpl.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.font_manager import FontProperties

    summary = json.loads((root / "summary-16.json").read_text())
    selected = summary["selection"]["selected"]
    rows = [summary["rounds"][n]["vs_original"][selected] for n in ("14", "15", "16")]
    cn = FontProperties(fname=font, size=12)
    ink, accent = "#243347", "#09695D"
    fig, ax = plt.subplots(figsize=(7.5, 2.75))
    fig.subplots_adjust(left=0.29, right=0.97, bottom=0.3, top=0.96)
    ax.axvline(0, color="#8A96A2", linewidth=1.1, linestyle=(0, (3, 3)), zorder=0)
    labels = []
    for y, name, row in zip(
        (2, 1, 0), ("第 14 轮  发现", "第 15 轮  复验", "第 16 轮  留出"), rows, strict=True
    ):
        lo, hi = [100 * x for x in row["task_ci95"]]
        effect = 100 * row["task_delta"]
        color = ink if y == 2 else accent
        ax.hlines(y, lo, hi, color=color, linewidth=1.9)
        ax.vlines([lo, hi], y - 0.083, y + 0.083, color=color, linewidth=1.4)
        ax.plot(effect, y, "o", color=color, markersize=7)
        labels.append(f"{name}（{row['pairs']} 题）")
    ax.set(ylim=(-0.56, 2.56), xlim=(-61, 42), xticks=[-60, -40, -20, 0, 20, 40])
    ax.set_yticks([2, 1, 0], labels, fontproperties=cn)
    ax.tick_params(axis="y", length=0, pad=7, labelcolor=ink)
    ax.tick_params(axis="x", length=3, labelsize=10, colors=ink)
    ax.spines[["top", "right", "left"]].set_visible(False)
    ax.spines["bottom"].set_color("#ABB5BE")
    ax.set_xlabel("v9 与原题的成功率差（百分点）", fontproperties=cn, color=ink, labelpad=6)
    fig.savefig(root / "paired-effects.png", dpi=260, facecolor="white")
    plt.close(fig)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("font", help="Chinese font file, for example Hiragino Sans GB.ttc")
    plot(Path(__file__).resolve().parent, p.parse_args().font)
