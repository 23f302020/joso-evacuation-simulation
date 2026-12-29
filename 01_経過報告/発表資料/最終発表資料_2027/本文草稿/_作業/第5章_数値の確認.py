"""第5章・第6章・付録に書いた内訳の数値を、試行の出力と集計表から計算し直して印刷する（読取りのみ）。
結果を見た後に加えた記述的な集計であり、判定には使わない。
使い方: 04_プログラム/venv/Scripts/python.exe -I -B -X utf8 <このファイル>"""
import csv, gzip, statistics as st
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
R = Path(__file__).resolve().parents[5]; A = R / "06_研究結果/thesis_analysis/runV2_20261229"; RUNS = R / "04_プログラム/output/runV2_received_20261229/runs"
S = ["23423", "42", "1", "7", "101"]; BASE = ["C0", "N04", "N07", "N11", "N14", "N21", "P07", "Q07", "W07", "PQW07"]
rd = lambda p: list(csv.DictReader(open(p, encoding="utf-8-sig", newline="")))
M = rd(A / "extract/run_metrics.csv"); run = {(r["setting"], r["seed"]): r for r in M}
f = lambda s, k, name: rd(RUNS / run[s, k]["run_id"] / name)
LEFT = lambda s: s not in ("admitted", "boundary_exit", "evacuated_before_start")

def timeouts(key):
    s, k = key; req = f(s, k, "request_results.csv"); T = {r["person_id"] for r in req if r["status"] == "cancelled_timeout"}; per = defaultdict(Counter)
    with gzip.open(RUNS / run[key]["run_id"] / "candidates.csv.gz", "rt", encoding="utf-8-sig", newline="") as g:
        for c in csv.DictReader(g):
            if c["person_id"] in T: per[c["person_id"]][c["reason"]] += 1
    return s, len(req), len(T), Counter(per[p].most_common(1)[0][0] if per[p] else "候補の記録なし" for p in T)

if __name__ == "__main__":
    print("== 5.1(1) 逃げ遅れの内訳（C0, Type4, 平均）"); c = Counter()
    for k in S: c.update(r["status"] for r in f("C0", k, "person_results.csv") if r["person_type"] == "type4")
    print({a: b / 5 for a, b in c.most_common()})
    print("== 5.1(1) 時間切れの主な理由"); tot = defaultdict(lambda: [0, 0, Counter()])
    with ProcessPoolExecutor(3) as ex:
        for s, n, t, why in ex.map(timeouts, [(s, k) for s in ("N07", "N21") for k in S]): tot[s][0] += n; tot[s][1] += t; tot[s][2].update(why)
    for s, v in tot.items(): print(s, "要求", v[0], "時間切れ", v[1], dict(v[2]))
    print("== 5.1(1) 運んだ人と C0 での状態（5 seed の合計）")
    d, lost, full = Counter(), Counter(), Counter()
    for k in S:
        b = {r["person_id"]: r for r in f("C0", k, "person_results.csv")}
        for r in f("N07", k, "person_results.csv"):
            if r["person_type"] != "type4": continue
            q = b[r["person_id"]]; ad = lambda x: x["status"] == "admitted"
            if r["alighted_sec"]:
                d["運んだ"] += 1; d[("C0で受入" if ad(q) else "C0で" + ("逃げ遅れ" if LEFT(q["status"]) else q["status"])) + "→" + r["status"]] += 1
                if not ad(r): full[r["terminal_id"], r["status"]] += 1
            if ad(q) and not ad(r): lost[r["terminal_id"], r["status"], r["mode"]] += 1
    print(dict(d), "\n運んだが受け入れられず", dict(full), "\nC0では受入・N07では受入なし", dict(lost))
    print("== 5.1(2) 満員の避難所に着いた人（全員）")
    for s in ("N07", "W07", "PQW07"):
        q = [r for k in S for r in f(s, k, "request_results.csv") if r["alighted_sec"]]; print(s, "降車", len(q), Counter((r["terminal_id"], r["person_final_status"]) for r in q if r["person_final_status"] != "admitted"))
    print("== 5.1(1) 受付の時間帯別に運べた割合（N07）"); h = defaultdict(Counter)
    for k in S:
        for r in f("N07", k, "request_results.csv"):
            if r["received_sec"]: h[int(float(r["received_sec"]) // 1800)][r["status"] == "served"] += 1
    print([f"{100 * h[i][True] / sum(h[i].values()):.0f}%" for i in sorted(h)])
    print("== 5.3(2) 避難所の空き（N07）"); 
    for t in ("shelter_2", "shelter_3", "shelter_4", "shelter_1", "shelter_5"):
        v = [(int(r["capacity"]), int(r["admitted"]), int(r["initial_occupancy"])) for k in S for r in f("N07", k, "facility_results.csv") if r["terminal_id"] == t]
        if v: print(t, "定員", v[0][0], "空き", [a - b - c_ for a, b, c_ in v])
    print("== 5.2 損失時間と閉塞")
    K = {r["run_id"]: r["flag_gridlock_attention"] in ("1", "True") for r in rd(R / "04_プログラム/output/runV2_received_20261229/records/checks_final115/check_v2_runs.csv")}
    tl = lambda r: float(r["p2_main_timeloss_total_s"]) / 1e6; ba = [r for r in M if r["setting"] in BASE]; g = [tl(r) for r in ba if K[r["run_id"]]]; n = [tl(r) for r in ba if not K[r["run_id"]]]
    print("閉塞あり", len(g), "/", len(ba), sorted(g), "なし 平均", st.mean(n), min(n), max(n), "倍率", min(g) / st.mean(n), max(g) / st.mean(n))
    print("全115: 閉塞", sum(K.values()), {s: sum(K[run[s, k]["run_id"]] for k in S) for s in dict.fromkeys(r["setting"] for r in M) if any(K[run[s, k]["run_id"]] for k in S)})
    m = lambda s: st.mean(tl(run[s, k]) for k in S)
    print("N07比", {s: round(m(s) / m("N07"), 2) for s in ("N07_K7N", "N07_LV71", "N07_K7X13")})
    print("== 5.2 車両数と走行距離")
    for s in ("N04", "N07", "N14", "N21"):
        cnt, dist, emp = [], Counter(), 0.0
        for k in S:
            v = f(s, k, "vehicle_results.csv"); cnt.append(int(float(run[s, k]["p2_main_tripinfo_vehicles"])))
            for r in v:
                x = float(r["observed_distance_m"] or 0); dist["drt" if r["kind"] == "drt" else "main"] += x
                if r["kind"] == "drt": emp += float(r["observed_empty_distance_m"] or 0)
        drtl = st.mean(float(run[s, k]["p2_drt_timeloss_total_s"]) / float(run[s, k]["p2_main_timeloss_total_s"]) for k in S)
        print(s, "私有車＋背景車", cnt, "デマンド交通の走行距離/全体 %.2f%%" % (100 * dist["drt"] / sum(dist.values())), "空車 %.0f%%" % (100 * emp / dist["drt"]), "損失時間の比 %.2f%%" % (100 * drtl))
    print("== 5.5.3 住民全体の避難済みの割合（C0）"); q = Counter(LEFT(r["status"]) for k in S for r in f("C0", k, "person_results.csv")); print(q, 1 - q[True] / sum(q.values()))
