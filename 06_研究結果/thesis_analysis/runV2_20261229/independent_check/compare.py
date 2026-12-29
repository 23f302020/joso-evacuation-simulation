import csv, math
from collections import Counter
from pathlib import Path
O=Path("C:/Users/Ko_rr/Documents/Codex/研究室/4年次本研究/06_研究結果/thesis_analysis/runV2_20261229"); H=Path(__file__).resolve().parent
rd=lambda p:list(csv.DictReader(open(p,encoding="utf-8-sig",newline="")))
def ok(a,b): return math.isclose(a,b,rel_tol=1e-9,abs_tol=1e-6)
mine={r["run_id"]:r for r in rd(H/"my_metrics.csv")}; th={r["run_id"]:r for r in rd(O/"extract/run_metrics.csv")}
print("runs",len(mine),len(th),"ids equal",set(mine)==set(th))
MAP={"setting":"setting","seed":"seed","type4_total":"type4_denominator","admitted":"type4_admitted_count","boundary_exit":"type4_boundary_exit_count",
"evacuated_before_start":"type4_evacuated_before_start_count","left_behind":"type4_left_behind_count","left_behind_rate":"type4_left_behind_rate",
"left_or_exit":"type4_left_behind_or_exit_count","left_or_exit_rate":"type4_left_behind_or_exit_rate","timeloss_total":"p2_main_timeloss_total_s",
"n_vehicles":"p2_main_tripinfo_vehicles","timeloss_per_vehicle":"p2_main_timeloss_per_vehicle_s","halting_integral":"p2_main_traffic_halting_integral_veh_s",
"departdelay_total":"p2_main_departdelay_total_s","halting_max":"p2_main_traffic_halting_max","drt_timeloss_total":"p2_drt_timeloss_total_s","n_drt":"p2_drt_tripinfo_vehicles",
"drt_halting_integral":"p2_drt_traffic_halting_integral_veh_s","halting_count_integral":"p2_main_ref_halting_count_integral_veh_s"}
for a,b in MAP.items():
    bad=[];mx=0
    for i in mine:
        x,y=mine[i][a],th[i][b]
        if a=="setting": e=x==y
        else:
            e=ok(float(x),float(y)); mx=max(mx,abs(float(x)-float(y)))
        if not e: bad.append((i,mine[i]["setting"],x,y))
    print(f"{a:24s} mismatch {len(bad)} maxabs {mx:.3g}",bad[:10])
print("my notes non-empty:",[ (i,r["notes"]) for i,r in mine.items() if r["notes"]], "integral pts",Counter(r["integral_points"] for r in mine.values()),"obs",Counter(r["obs_status"].split('"')[1]+str(r["obs_status"].count(":")) for r in mine.values()))
print("manifest checked",Counter(r["manifest_type4_checked"] for r in mine.values()),"theirs",Counter(r["type4_manifest_crosscheck"] for r in th.values()))
print("type4 statuses:",Counter(k for r in mine.values() for k in eval(r["type4_statuses"])))
cj={(r["comparison"],r["metric"]):r for r in rd(O/"judge/comparison_judgement.csv")}; pj={r["comparison"]:r for r in rd(O/"judge/pillar2_judgement.csv")}
sd={(r["comparison"],r["metric"],r["seed"]):r for r in rd(O/"judge/seed_differences.csv")}; mj={r["id"]:r for r in rd(H/"my_judgement.csv")}
print("comparisons",len(mj),len(pj),set(mj)==set(pj)); print("their labels",Counter(r["judgement"] for r in cj.values()))
norm=lambda s:"増加" if "増加" in s else "減少" if "減少" in s else s
n=Counter()
for i,r in mj.items():
    for a in ("left_behind","left_behind_rate","timeloss_total","halting_integral","left_or_exit"):
        b=MAP[a]
        for s in ("23423","42","1","7","101"):
            n["seed diff"]+=1; x,y=float(r[f"{a}_d{s}"]),float(sd[i,b,s]["difference"])
            if not ok(x,y): n["BAD"]+=1; print("SEEDDIFF",i,a,s,x,y)
        c=cj[i,b]; n["mean"]+=1; n["verdict"]+=1
        if not ok(float(r[a+"_mean"]),float(c["mean_difference"])): n["BAD"]+=1; print("MEAN",i,a,r[a+"_mean"],c["mean_difference"])
        if norm(r[a+"_verdict"])!=norm(c["judgement"]): n["BAD"]+=1; print("VERDICT",i,a,r[a+"_verdict"],c["judgement"])
    for k in ("pillar1","pillar2","value_class"):
        n[k]+=1
        if r[k]!=pj[i][k]: n["BAD"]+=1; print(k,i,r[k],pj[i][k])
print(dict(n)); print("combos",Counter((r["pillar1"],r["pillar2"],r["value_class"]) for r in mj.values())); print("bullet-only rows:",[i for i,r in mj.items() if r["class_from_bullet"]=="True"])
print("exact-zero diffs:",[(i,a) for i,r in mj.items() for a in ("left_behind","timeloss_total","halting_integral") if any(float(r[f"{a}_d{s}"])==0 for s in ("23423","42","1","7","101"))])
