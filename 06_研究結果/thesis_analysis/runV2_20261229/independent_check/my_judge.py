"""Independent judgement from the written rules: sections 1, 2.5-2.7."""
import csv, json, math
from pathlib import Path
R = Path("C:/Users/Ko_rr/Documents/Codex/研究室/4年次本研究"); OUT = Path(__file__).resolve().parent
cfg = json.loads((R / "04_プログラム/thesis_analysis/config_runV2.json").read_text(encoding="utf-8"))
SEEDS = cfg["seeds"]
M = {"left_behind": int, "left_behind_rate": float, "timeloss_total": float, "halting_integral": float, "left_or_exit": int}
D = {(r["setting"], int(r["seed"])): r for r in csv.DictReader(open(OUT / "my_metrics.csv", encoding="utf-8"))}
def verdict(d):
    if len(d) != 5: return "未判定"
    if all(x > 0 for x in d): return "一貫した増加"
    if all(x < 0 for x in d): return "一貫した減少"
    return "判別できない"
P = {"一貫した減少": "改善", "一貫した増加": "悪化", "判別できない": "判別できない", "未判定": "未判定"}
def p2(a, b):
    if "未判定" in (a, b): return "未判定"
    return P[a] if a == b else "判別できない"
CLASS = {("改善","改善"):"両面の改善", ("改善","悪化"):"両立が難しい", ("悪化","改善"):"両立が難しい",
         ("改善","判別できない"):"避難支援だけ", ("判別できない","判別できない"):"判断材料の不足",
         ("悪化","判別できない"):"判断材料の不足", ("判別できない","改善"):"道路交通だけ", ("悪化","悪化"):"判断材料の不足"}
rows = []
for c in cfg["comparisons"]:
    row = {"id": c["id"], "target": c["target"], "base": c["base"]}; v = {}
    for m, t in M.items():
        d = []
        for s in SEEDS:
            x = t(D[c["target"], s][m]) - t(D[c["base"], s][m])
            if m == "timeloss_total": x = round(x, 6)   # inputs have 2 decimals: strip float noise so 0 is exactly 0
            d.append(x); row[f"{m}_d{s}"] = repr(x)
        v[m] = verdict(d); row[m + "_mean"] = repr(math.fsum(d) / 5); row[m + "_verdict"] = v[m]
    a, b = P[v["left_behind"]], p2(v["timeloss_total"], v["halting_integral"])
    row["pillar1"], row["pillar2"] = a, b
    # (判別できない, 悪化) has no row in the section 2.7 table; its bullet ("どちらの柱でも改善が示されなかった") gives 判断材料の不足
    row["value_class"] = "未判定" if "未判定" in (a, b) else CLASS.get((a, b), "判断材料の不足")
    row["class_from_bullet"] = (a, b) == ("判別できない", "悪化")
    rows.append(row)
with open(OUT / "my_judgement.csv", "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, list(rows[0])); w.writeheader(); w.writerows(rows)
print("saved", len(rows))
