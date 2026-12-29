"""図4-1（逃げ遅れの3つの見方）・図4-2（損失時間）・図4-3（停止台数の時間積分）。台数別、5 seedの平均と最小〜最大。
集計表（thesis_analysis の run_metrics.csv）だけを読む。値はここに書かない。
使い方: 4年次本研究 で  04_プログラム/venv/Scripts/python.exe <このファイル>"""
import csv
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
R = Path(__file__).resolve().parents[4]; OUT = Path(__file__).resolve().parent
SRC = R / "06_研究結果/thesis_analysis/runV2_20261229/extract/run_metrics.csv"
FLEET = {"C0": 0, "N04": 4, "N07": 7, "N11": 11, "N14": 14, "N21": 21}; SEEDS = ["23423", "42", "1", "7", "101"]
MAIN, SEED, INK, SUB = "#257de0", "#b4b4b4", "#191919", "#666666"
plt.rcParams.update({"font.family": "BIZ UDGothic", "axes.unicode_minus": False, "font.size": 9.5, "text.color": INK,
                     "axes.labelcolor": INK, "xtick.color": INK, "ytick.color": INK})
rows = {(r["setting"], r["seed"]): r for r in csv.DictReader(open(SRC, encoding="utf-8-sig", newline=""))}
assert len(rows) == 115
X = list(FLEET.values())

def panel(ax, metric, ylabel, scale=1.0, ylim=None, join=True):
    v = {s: [float(rows[c, s][metric]) / scale for c in FLEET] for s in SEEDS}
    cols = list(zip(*v.values())); mean = [sum(c) / len(c) for c in cols]
    for i, s in enumerate(SEEDS):   # join=False：点が重ならないよう横に少しずらし、線で結ばない
        ax.plot(X if join else [q + .5 + .22 * i for q in X], v[s], color=SEED, lw=.9 if join else 0, marker="o", ms=2.6 if join else 3.6, zorder=2)
    ax.vlines(X, [min(c) for c in cols], [max(c) for c in cols], color=MAIN, lw=1.6, zorder=3)
    ax.plot(X, mean, ls="none", marker="o", ms=7, mfc=MAIN, mec="white", mew=1.2, zorder=4)
    ax.axvline(7, color=SUB, lw=.9, ls=(0, (4, 3)), zorder=1)
    ax.set_xticks(X); ax.set_xlim(-1.2, 22.2 if join else 23); ax.set_xlabel("デマンド交通の台数（台）"); ax.set_ylabel(ylabel)
    if ylim: ax.set_ylim(*ylim)
    ax.grid(axis="y", color="#e6e6e6", lw=.7); ax.set_axisbelow(True)
    for k in ("top", "right"): ax.spines[k].set_visible(False)
    return mean

def legend(fig, join=True):
    from matplotlib.lines import Line2D
    fig.legend(handles=[Line2D([], [], color=MAIN, lw=1.6, marker="o", ms=7, mfc=MAIN, mec="white", label="5 seedの平均と最小〜最大"),
                        Line2D([], [], color=SEED, lw=.9 if join else 0, marker="o", ms=2.6 if join else 3.6, label="各seedの値（線で結ぶ）" if join else "各seedの値（右にずらす）"),
                        Line2D([], [], color=SUB, lw=.9, ls=(0, (4, 3)), label="7台：2015年度の運行規模")],
               loc="upper center", ncol=3, frameon=False, fontsize=9, handlelength=1.6, handletextpad=.5, columnspacing=1.1)

fig, axs = plt.subplots(1, 3, figsize=(6.3, 3.6))
panel(axs[0], "type4_left_behind_count", "人数（人）", ylim=(400, 460)); axs[0].set_title("(a) 逃げ遅れ", fontsize=9.5)
panel(axs[1], "type4_left_behind_or_exit_count", "人数（人）", ylim=(400, 460)); axs[1].set_title("(b) 逃げ遅れ＋域外退出", fontsize=9.5)
panel(axs[2], "type4_admitted_count", "人数（人）", ylim=(0, 60)); axs[2].set_title("(c) 施設受入", fontsize=9.5)
for a in axs[:2]: a.text(.98, .02, "400人から", transform=a.transAxes, ha="right", va="bottom", fontsize=9, color=SUB)
legend(fig); fig.tight_layout(rect=(0, 0, 1, .92), w_pad=1.2); fig.savefig(OUT / "図4-1_逃げ遅れ人数_台数別.png", dpi=300); plt.close(fig)
for name, metric, lab in (("図4-2_損失時間_台数別", "p2_main_timeloss_total_s", "損失時間の総量（百万秒）"),
                          ("図4-3_停止台数の時間積分_台数別", "p2_main_traffic_halting_integral_veh_s", "停止台数の時間積分（百万台・秒）")):
    fig, ax = plt.subplots(figsize=(6.3, 3.6)); m = panel(ax, metric, lab, 1e6, join=False); ax.set_ylim(bottom=0)
    legend(fig, join=False); fig.tight_layout(rect=(0, 0, 1, .92)); fig.savefig(OUT / f"{name}.png", dpi=300); plt.close(fig)
    print(name, [round(q, 2) for q in m])
