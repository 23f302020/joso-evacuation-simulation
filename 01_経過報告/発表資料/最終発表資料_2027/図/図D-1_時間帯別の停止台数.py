"""図D-1　時間帯別の停止台数（私有車＋背景交通）。C0 と N07 の5 seed。既存の集計関数 halting_series を使い、
積分値が run_metrics.csv と一致することを確かめてから描く。
使い方: 4年次本研究/04_プログラム で  venv/Scripts/python.exe -B <このファイル>"""
import csv, sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
R = Path(__file__).resolve().parents[4]; sys.path.insert(0, str(R / "04_プログラム"))
SRC = R / "06_研究結果/thesis_analysis/runV2_20261229/extract/run_metrics.csv"; RUNS = R / "04_プログラム/output/runV2_received_20261229/runs"
SEEDS = ["23423", "42", "1", "7", "101"]; COND = {"C0": "導入なし（C0）", "N07": "7台（N07）"}

def one(run_id):
    from thesis_analysis import pillar2
    s = pillar2.halting_series(RUNS / run_id / "edge_observations.csv.gz", ("traffic_halting_count",), {"main": pillar2.MAIN_KINDS}, chunksize=500_000)
    return s["traffic_halting_count", "main"]

if __name__ == "__main__":
    rows = {(r["setting"], r["seed"]): r for r in csv.DictReader(open(SRC, encoding="utf-8-sig", newline=""))}
    keys = [(c, s) for c in COND for s in SEEDS]
    with ProcessPoolExecutor(3) as ex: ser = dict(zip(keys, ex.map(one, [rows[k]["run_id"] for k in keys])))
    for k, v in ser.items():
        assert len(v) == 361 and sum(v[t] for t in v if t < 21600) * 60 == float(rows[k]["p2_main_traffic_halting_integral_veh_s"]), k
    print("積分値は10試行とも集計表と一致")
    import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": "BIZ UDGothic", "font.size": 9.5})
    fig, axs = plt.subplots(1, 2, figsize=(6.5, 3.2), sharey=True)
    for ax, c in zip(axs, COND):
        for s in SEEDS:
            v = ser[c, s]; x = [12 + 50 / 60 + t / 3600 for t in sorted(v)]; y = [v[t] for t in sorted(v)]; big = max(y) > 1000
            ax.plot(x, y, color="#257de0" if big else "#8a8a8a", lw=1.6 if big else 1.0)
            if big: ax.annotate(f"seed {s}", (x[-1], y[-1]), xytext=(-4, 5 if s == "101" else -12), textcoords="offset points", ha="right", fontsize=8.5, color="#191919")
        ax.set_title(COND[c], fontsize=9.5); ax.set_xticks(range(13, 19)); ax.set_xticklabels([f"{h}時" for h in range(13, 19)]); ax.set_xlabel("時刻（9月10日）")
        ax.grid(axis="y", color="#e6e6e6", lw=.7); ax.set_axisbelow(True); ax.set_ylim(0, 2000)
        for q in ("top", "right"): ax.spines[q].set_visible(False)
    axs[0].set_ylabel("停止している車（台）"); fig.tight_layout(); fig.savefig(Path(__file__).with_name("図D-1_時間帯別の停止台数.png"), dpi=300)
