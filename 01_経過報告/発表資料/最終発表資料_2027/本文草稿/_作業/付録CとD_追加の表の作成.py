"""付録C 表C-4（Type3と住民全体の避難の区分）、付録D 表D-6（最大同時停止台数と入場待ち）、表4-2の割合の列、
本文に書いた域外退出の内訳を、集計表と試行の出力から計算して表示する。ファイルは書かない。
使い方: 4年次本研究/04_プログラム で  venv/Scripts/python.exe -B -X utf8 <このファイル>"""
import csv
from collections import Counter
from pathlib import Path
R = Path(__file__).resolve().parents[5]; A = R / "06_研究結果/thesis_analysis/runV2_20261229"; RUNS = R / "04_プログラム/output/runV2_received_20261229/runs"
SETTINGS = ["C0", "N04", "N07", "N11", "N14", "N21", "P07", "Q07", "W07", "PQW07"]
def rd(p):
    with open(A / p, encoding="utf-8-sig", newline="") as f: return list(csv.DictReader(f))
def by(rows):
    o = {s: [r for r in rows if r["setting"] == s] for s in SETTINGS}; assert all(len(v) == 5 for v in o.values()); return o
def cell(rows, m, k=1.0, d=1, e=0):
    v = [float(r[m]) / k for r in rows]
    if not any(v): return "0"
    return f"{sum(v)/5:,.{d}f}（{min(v):,.{e}f}〜{max(v):,.{e}f}）"
if __name__ == "__main__":
    M, S = by(rd("extract/run_metrics.csv")), by(rd("secondary/secondary_by_run.csv"))
    print("表4-2の割合"); print({s: f"{sum(float(r['type4_left_behind_rate']) for r in M[s])*20:.1f}" for s in SETTINGS})
    print("表C-4")
    for s in SETTINGS: print("| " + " | ".join([s] + [cell(S[s], f"{g}_{m}_count") for g in ("type3", "all") for m in ("admitted", "boundary_exit", "left_behind")]) + " |")
    print("開始前", {(g, s): cell(S[s], f"{g}_evacuated_before_start_count") for g in ("type3", "all") for s in SETTINGS})
    print("表D-6")
    for s in SETTINGS: print("| " + " | ".join([s, cell(M[s], "p2_main_traffic_halting_max", 1, 0), cell(M[s], "p2_main_departdelay_total_s", 1e3, 1, 1), cell(M[s], "p2_main_unrecorded_pending_wait_total_s", 1e6, 2, 2)]) + " |")
    print("経路なし", {cell(M[s], "p2_main_unrecorded_other_car") for s in SETTINGS}, {cell(M[s], "p2_main_unrecorded_background_not_inserted") for s in SETTINGS})
    c = Counter()
    for r in M["N07"]:
        with open(RUNS / r["run_id"] / "person_results.csv", encoding="utf-8-sig", newline="") as f:
            for p in csv.DictReader(f):
                if p["status"] == "boundary_exit": c["たもと" if p["terminal_id"].startswith("kinu_foot") else p["terminal_id"], p["mode"], p["person_type"] == "type4"] += 1
    print("N07の域外退出（5 seed合計）", dict(c))
