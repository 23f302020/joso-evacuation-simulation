"""第4章・第5章・付録Dの表を、集計表から Markdown で作る。値は手で書かない。
使い方: 4年次本研究 で  04_プログラム/venv/Scripts/python.exe <このファイル> > <出力先>"""
import csv, sys
from pathlib import Path
R = Path(__file__).resolve().parents[5]; A = R / "06_研究結果/thesis_analysis/runV2_20261229"
rd = lambda p: list(csv.DictReader(open(p, encoding="utf-8-sig", newline="")))
SEEDS = ["23423", "42", "1", "7", "101"]
run = {(r["setting"], r["seed"]): r for r in rd(A / "extract/run_metrics.csv")}; assert len(run) == 115
sec = {(r["setting"], r["metric"]): r for r in rd(A / "secondary/secondary_by_setting.csv")}
cmp_ = {(r["comparison"], r["metric"]): r for r in rd(A / "judge/comparison_judgement.csv")}
p2 = {r["comparison"]: r for r in rd(A / "judge/pillar2_judgement.csv")}
LB, OR, AD = "type4_left_behind_count", "type4_left_behind_or_exit_count", "type4_admitted_count"
TL, HI = "p2_main_timeloss_total_s", "p2_main_traffic_halting_integral_veh_s"
def ms(v, d, sc=1): v = [x / sc for x in v]; return f"{sum(v)/len(v):,.{d}f}（{min(v):,.{0 if sc == 1 else d}f}〜{max(v):,.{0 if sc == 1 else d}f}）"
def m(s, k, d=1, sc=1): return ms([float(run[s, x][k]) for x in SEEDS], d, sc)
def s2(s, k, d=1): r = sec[s, k]; return f"{float(r['mean']):,.{d}f}（{float(r['min']):,.0f}〜{float(r['max']):,.0f}）"
def diff(c, k, d=1, sc=1): r = cmp_[c, k]; v = float(r["mean_difference"]) / sc; return f"{'−' if v < 0 else '＋' if v > 0 else ''}{abs(v):,.{d}f}"
def sign(c, k): r = cmp_[c, k]; return f"{r['n_negative']}／{r['n_positive']}／{r['n_zero']}"
def J(c, k): return cmp_[c, k]["judgement"]
def P2(c): return p2[c]["pillar2"]
def table(title, head, body): print(f"\n{title}\n\n| " + " | ".join(head) + " |\n|" + " --- |" * len(head)); [print("| " + " | ".join(map(str, r)) + " |") for r in body]
table("表4-1　導入なし条件（C0）の避難の状況（人，5 seedの平均と最小〜最大）", ["区分", "Type4", "Type3", "住民全体"],
      [[n] + [s2("C0", f"{g}_{k}") for g in ("type4", "type3", "all")] for n, k in (("分母", "denominator"), ("施設受入", "admitted_count"), ("域外退出", "boundary_exit_count"), ("開始前避難済み", "evacuated_before_start_count"), ("逃げ遅れ", "left_behind_count"))])
OP = ["P07", "Q07", "W07", "PQW07"]
table("表4-2　台数・運行方法とType4の避難（人，5 seedの平均と最小〜最大）", ["条件", "(a) 逃げ遅れ", "(b) 逃げ遅れ＋域外退出", "(c) 施設受入", "C0との差（逃げ遅れ）", "減少／増加／差なしのseed数", "判定"],
      [[s, m(s, LB), m(s, OR), m(s, AD)] + (["—"] * 3 if s == "C0" else [diff(f"{s}-C0", LB), sign(f"{s}-C0", LB), J(f"{s}-C0", LB)]) for s in ["C0", "N04", "N07", "N11", "N14", "N21"] + OP])
table("（同）運行方法の対照", ["比較", "差", "減少／増加／差なし", "判定"], [[c, diff(c, LB), sign(c, LB), J(c, LB)] for c in ("P07-N07", "Q07-N07", "W07-N07", "PQW07-N07", "P07-N14", "PQW07-N14", "PQW07-N21")])
table("Type3と住民全体の逃げ遅れ", ["条件", "Type3", "住民全体"], [[s, s2(s, "type3_left_behind_count"), s2(s, "all_left_behind_count")] for s in ["C0", "N04", "N07", "N11", "N14", "N21"] + OP])
table("表4-4　道路交通（私有車と背景交通，百万秒・百万台秒・秒/台）", ["条件", "損失時間の総量", "1台あたりの損失時間（秒）", "停止台数の時間積分", "記録外で入場待ちの車（台）", "C0との比較"],
      [[s, m(s, TL, 2, 1e6), m(s, "p2_main_timeloss_per_vehicle_s", 0), m(s, HI, 2, 1e6), m(s, "p2_main_unrecorded_pending_total", 0), "—" if s == "C0" else P2(f"{s}-C0")] for s in ["C0", "N04", "N07", "N11", "N14", "N21"] + OP])
SEN = [("N07_HL", "C0_HL"), ("N07_HH", "C0_HH"), ("N07_T0", "C0_T0")]; ONE = ["N07_X50", "N07_K1H30", "N07_K7N", "N07_K7X13", "N07_LV71"]
rows = []
for t, b in SEN + [(o, "N07") for o in ONE]:
    c = f"{t}-{b}"; rows.append([t, b, m(b, LB), m(t, LB), diff(c, LB), sign(c, LB), J(c, LB), diff(c, TL, 2, 1e6), P2(c)])
table("表4-3　感度分析", ["対象", "比較相手", "比較相手の逃げ遅れ", "対象の逃げ遅れ", "差", "減少／増加／差なし", "避難支援の判定", "損失時間の差（百万秒）", "道路交通の判定"], rows)
table("表5-1の素", ["比較", "避難支援", "道路交通", "分類"], [[c, r["pillar1"], r["pillar2"], r["value_class"]] for c, r in p2.items()])
table("要求（件）", ["条件", "要求", "運んだ人", "乗れなかった要求", "空車の割合", "待ち時間の平均（秒）"], [[s, s2(s, "drt_requests"), s2(s, "drt_transported_people"), s2(s, "drt_not_boarded"), f"{float(sec[s, 'drt_empty_share']['mean']):.2f}", s2(s, "drt_wait_mean_sec", 0)] for s in ["N04", "N07", "N11", "N14", "N21"] + OP + ["N07_HL", "N07_HH", "N07_T0"]])
