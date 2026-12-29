"""図D-2　路線別の停止台数の時間積分（私有車＋背景交通）。C0 と N07 の5 seed。
路線は道路網の各区間に付いた路線番号（param ref）で分ける。主要路線は、背景交通の登録で使った4路線
（国道294・354号、県道357・24号）。294 と 354 の重複区間は 294 に入れる。ほかの区間は「その他」。
路線別の合計が集計表 run_metrics.csv と一致することを確かめてから描く。
使い方: 4年次本研究/04_プログラム で  venv/Scripts/python.exe -B -X utf8 <このファイル>"""
import csv, hashlib, sys, xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
R = Path(__file__).resolve().parents[4]; P = R / "04_プログラム"; OUT = R / "06_研究結果/thesis_analysis/runV2_20261229/secondary/route_halting.csv"
SRC = R / "06_研究結果/thesis_analysis/runV2_20261229/extract/run_metrics.csv"; RUNS = P / "output/runV2_received_20261229/runs"
NET = P / "output/sumo/regions/08211/experiments/jdrt_realtime_choice_corrected_v1/inputs/registered01/bounded.net.xml"
SEEDS = ["23423", "42", "1", "7", "101"]; COND = {"C0": "導入なし（C0）", "N07": "7台（N07）"}
ROUTES = {"294": "国道294号", "354": "国道354号", "357": "県道357号", "24": "県道24号", "other": "その他の道路"}
MAIN = ("car", "background")

def edge_routes():
    ref = {}
    for _, e in ET.iterparse(NET):
        if e.tag == "edge":
            if e.get("function") != "internal":
                v = next((p.get("value") for p in e.iter("param") if p.get("key") == "ref"), "") or ""
                ref[e.get("id")] = next((k for k in ROUTES if k in v.split(";")), "other")
            e.clear()
    return ref

def one(run_id):
    import pandas as pd
    ref, tot, ids = edge_routes(), dict.fromkeys(ROUTES, 0), set()
    for c in pd.read_csv(RUNS / run_id / "edge_observations.csv.gz", usecols=["time_sec", "edge_id", "mode", "traffic_halting_count"], dtype={"edge_id": str, "mode": str}, chunksize=500_000):
        if len(ids) < len(ref): ids |= set(c["edge_id"].unique())
        c = c[c["mode"].isin(MAIN) & (c["time_sec"] < 21600) & (c["traffic_halting_count"] > 0)]
        for k, v in c["traffic_halting_count"].groupby(c["edge_id"].map(ref)).sum().items(): tot[k] += int(v) * 60
        assert c["edge_id"].isin(ref.keys()).all(), run_id
    return tot, len(ids), len(ids - ref.keys())

if __name__ == "__main__":
    rows = {(r["setting"], r["seed"]): r for r in csv.DictReader(open(SRC, encoding="utf-8-sig", newline=""))}
    keys = [(c, s) for c in COND for s in SEEDS]
    if "--test" in sys.argv: keys = keys[:1]
    if "--plot" in sys.argv:  # 保存済みの集計から図だけを描き直す
        saved = list(csv.DictReader(open(OUT, encoding="utf-8-sig", newline="")))
        res = {k: ({r["route"]: int(r["halting_integral_veh_s"]) for r in saved if (r["setting"], r["seed"]) == k},) for k in keys}
    else:
        with ProcessPoolExecutor(3) as ex: res = dict(zip(keys, ex.map(one, [rows[k]["run_id"] for k in keys])))
        for k, (v, n, miss) in res.items():
            assert miss == 0 and sum(v.values()) == float(rows[k]["p2_main_traffic_halting_integral_veh_s"]), (k, n, miss, sum(v.values()))
        print("区間の対応漏れ 0、合計は", len(res), "試行とも集計表と一致。道路網 SHA256", hashlib.sha256(NET.read_bytes()).hexdigest()[:12])
        if "--test" in sys.argv: print(res); sys.exit()
        with open(OUT, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f); w.writerow(["setting", "seed", "run_id", "route", "halting_integral_veh_s"])
            for k, (v, *_ ) in res.items():
                for q in ROUTES: w.writerow([*k, rows[k]["run_id"], q, v[q]])
    import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
    plt.rcParams.update({"font.family": "BIZ UDGothic", "font.size": 9.5})
    fig, axs = plt.subplots(1, 2, figsize=(6.3, 2.9), sharex=True, sharey=True); q = list(ROUTES)
    for ax, c in zip(axs, COND):
        for j, s in enumerate(SEEDS):
            v = res[c, s][0]; big = sum(v.values()) > 2e6; y = [i + (j - 2) * 0.13 for i in range(len(q))]
            ax.scatter([v[k] / 1e6 for k in q], y, s=30, color="#257de0" if big else "#8a8a8a", marker="D" if big else "o", edgecolor="white", lw=.6, zorder=3, clip_on=False)
        ax.set_title(COND[c], fontsize=9.5); ax.set_yticks(range(len(q))); ax.set_yticklabels(ROUTES.values()); ax.set_ylim(len(q) - .5, -.5)
        ax.set_xlim(0, 15); ax.set_xticks([0, 5, 10, 15]); ax.set_xlabel("停止台数の時間積分（百万台・秒）"); ax.grid(axis="x", color="#e6e6e6", lw=.7); ax.set_axisbelow(True); ax.tick_params(axis="y", length=0)
        for z in ("top", "right"): ax.spines[z].set_visible(False)
    fig.tight_layout(); fig.savefig(Path(__file__).with_suffix(".png"), dpi=300)
