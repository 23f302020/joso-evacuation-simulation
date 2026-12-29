"""付録D 表D-5：私有車と背景交通に分けた損失時間。合計が集計表と一致することを確かめて印刷する（読取りのみ）。"""
import csv, math, xml.etree.ElementTree as ET
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
R = Path(__file__).resolve().parents[5]; RUNS = R / "04_プログラム/output/runV2_received_20261229/runs"
S = ["23423", "42", "1", "7", "101"]; BASE = ["C0", "N04", "N07", "N11", "N14", "N21", "P07", "Q07", "W07", "PQW07"]
def one(rid):
    kind = {r["vehicle_id"]: r["kind"] for r in csv.DictReader(open(RUNS / rid / "vehicle_results.csv", encoding="utf-8-sig", newline=""))}; v = {"car": [], "background": [], "drt": []}
    for _, e in ET.iterparse(RUNS / rid / "tripinfo.xml"):
        if e.tag == "tripinfo": v[kind[e.get("id")]].append(float(e.get("timeLoss"))); e.clear()
    return {k: (math.fsum(x), len(x)) for k, x in v.items()}
if __name__ == "__main__":
    run = {(r["setting"], r["seed"]): r for r in csv.DictReader(open(R / "06_研究結果/thesis_analysis/runV2_20261229/extract/run_metrics.csv", encoding="utf-8-sig", newline=""))}
    keys = [(s, k) for s in BASE for k in S]
    with ProcessPoolExecutor(3) as ex: D = dict(zip(keys, ex.map(one, [run[k]["run_id"] for k in keys])))
    for k, d in D.items(): assert abs(d["car"][0] + d["background"][0] - float(run[k]["p2_main_timeloss_total_s"])) < 1e-3, k
    print("合計は50試行とも集計表と一致")
    for s in BASE:
        c = lambda m, f: [f(D[s, k][m]) for k in S]; q = lambda v, p: f"{sum(v)/5:,.{p}f}（{min(v):,.{p}f}〜{max(v):,.{p}f}）"
        print(f"| {s} | {q(c('car', lambda x: x[0]/1e6), 2)} | {q(c('car', lambda x: x[0]/x[1]), 0)} | {q(c('background', lambda x: x[0]/1e6), 2)} | {q(c('background', lambda x: x[0]/x[1]), 0)} |")
    print({s: ([D[s, k]["car"][1] for k in S], [D[s, k]["background"][1] for k in S]) for s in ("C0", "N07")})
