"""Independent recomputation from the written rules (sections 1, 2). No import of thesis_analysis."""
import csv, json, math, sys, time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import xml.etree.ElementTree as ET
import pandas as pd

R = Path("C:/Users/Ko_rr/Documents/Codex/研究室/4年次本研究")
RUNS = R / "04_プログラム/output/runV2_received_20261229/runs"
OUT = Path(__file__).resolve().parent
TIMES = [60 * i for i in range(361)]
MODES = ("car", "background", "drt")

def one(run_id):
    t0 = time.time()
    d = RUNS / run_id
    m = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    row = {"run_id": run_id, "setting": m["setting"], "seed": int(m["seed"]), "status": m["status"]}
    notes = []
    # 1. Type4 outcomes
    cls = Counter(); st = Counter(); pids = set()
    with open(d / "person_results.csv", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r["person_id"] in pids: notes.append("dup person " + r["person_id"])
            pids.add(r["person_id"])
            if r["person_type"] != "type4": continue
            s = r["status"]; st[s] += 1
            cls[s if s in ("admitted", "boundary_exit", "evacuated_before_start") else "left_behind"] += 1
    n4 = sum(cls.values())
    row.update(type4_total=n4, admitted=cls["admitted"], boundary_exit=cls["boundary_exit"],
               evacuated_before_start=cls["evacuated_before_start"], left_behind=cls["left_behind"],
               left_behind_rate=cls["left_behind"] / n4,
               left_or_exit=cls["left_behind"] + cls["boundary_exit"],
               left_or_exit_rate=(cls["left_behind"] + cls["boundary_exit"]) / n4,
               type4_statuses=json.dumps(st, sort_keys=True))
    sm = m["summary"].get("type4_outcomes")
    row["manifest_type4_checked"] = sm is not None
    if sm is not None and (any(sm.get(k, 0) != cls[k] for k in ("admitted", "boundary_exit", "evacuated_before_start", "left_behind")) \
       or m["summary"]["type4_denominator"] != n4):
        notes.append("manifest type4_outcomes differ: " + json.dumps(sm))
    # 2. timeLoss
    kind = {}
    with open(d / "vehicle_results.csv", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f): kind[r["vehicle_id"]] = r["kind"]
    tl = {k: [] for k in MODES}; dd = {k: [] for k in MODES}; vap = Counter(); seen = set()
    for _, el in ET.iterparse(d / "tripinfo.xml"):
        if el.tag == "tripinfo":
            i = el.get("id")
            if i in seen: notes.append("dup tripinfo " + i)
            seen.add(i)
            k = kind[i]   # KeyError = stop
            tl[k].append(float(el.get("timeLoss"))); dd[k].append(float(el.get("departDelay")))
            vap[f'{k}|{el.get("vaporized")}|{"unf" if float(el.get("arrival")) < 0 else "arr"}'] += 1
            el.clear()
    main = tl["car"] + tl["background"]
    if min(main) < 0: notes.append("negative timeLoss")
    row.update(timeloss_total=math.fsum(main), n_vehicles=len(main), n_car=len(tl["car"]), n_bg=len(tl["background"]),
               timeloss_per_vehicle=math.fsum(main) / len(main), departdelay_total=math.fsum(dd["car"] + dd["background"]),
               drt_timeloss_total=math.fsum(tl["drt"]), n_drt=len(tl["drt"]), vaporized=json.dumps(vap, sort_keys=True))
    # 3. halting
    agg = []; obs = Counter()
    for c in pd.read_csv(d / "edge_observations.csv.gz", chunksize=150_000,
                         usecols=["time_sec", "mode", "halting_count", "traffic_halting_count", "observation_status"],
                         dtype={"mode": "category", "observation_status": "category", "time_sec": "float64"}):
        if c.traffic_halting_count.isna().any(): notes.append("NaN traffic_halting_count")
        obs.update(c.observation_status.value_counts(dropna=False).to_dict())
        agg.append(c.groupby(["time_sec", "mode"], observed=True)[["traffic_halting_count", "halting_count"]].agg(["sum", "size"]))
    a = pd.concat(agg).groupby(level=[0, 1], observed=True).sum()
    a.columns = ["th", "n", "h", "n2"]
    a = a.reset_index(); a["mode"] = a["mode"].astype(str)
    ts = sorted(a.time_sec.unique())
    if ts != [float(t) for t in TIMES]: notes.append(f"time points {len(ts)}")
    if a.groupby("mode").n.nunique().max() != 1: notes.append("row count per time varies")
    s = a[a["mode"].isin(["car", "background"])].groupby("time_sec")[["th", "h"]].sum()
    left = s[(s.index >= 0) & (s.index <= 21540)]
    if len(left) != 360: notes.append(f"integral points {len(left)}")
    drt = a[(a["mode"] == "drt") & (a.time_sec <= 21540)]
    row.update(halting_integral=float(left.th.sum()) * 60, integral_points=len(left), halting_max=float(s.th.max()),
               halting_count_integral=float(left.h.sum()) * 60, drt_halting_integral=float(drt.th.sum()) * 60,
               modes=",".join(sorted(a["mode"].unique())), rows_per_time=json.dumps(a.groupby("mode").n.first().to_dict()),
               obs_status=json.dumps({str(k): v for k, v in obs.items()}), notes="; ".join(notes[:10]))
    row["sec"] = round(time.time() - t0, 1)
    return row

if __name__ == "__main__":
    ids = sys.argv[1:] or sorted(p.name for p in RUNS.iterdir() if p.is_dir())
    P = OUT / "partial.jsonl"
    rows = [json.loads(l) for l in P.read_text(encoding="utf-8").splitlines()] if P.exists() and not sys.argv[1:] else []
    done = {r["run_id"] for r in rows}
    with ProcessPoolExecutor(5 if len(ids) > 1 else 1) as ex:
        for r in ex.map(one, [i for i in ids if i not in done]):
            rows.append(r); open(OUT / "partial.jsonl", "a", encoding="utf-8").write(json.dumps(r) + "\n"); print(r["run_id"], r["setting"], r["seed"], r["sec"], r["notes"], flush=True)
    if len(ids) < 115:
        print(json.dumps(rows, ensure_ascii=False, indent=1)); sys.exit()
    rows.sort(key=lambda r: r["run_id"])
    assert len(rows) == 115 and len({(r["setting"], r["seed"]) for r in rows}) == 115
    with open(OUT / "my_metrics.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, list(rows[0])); w.writeheader()
        for r in rows: w.writerow({k: repr(v) if isinstance(v, float) else v for k, v in r.items()})
    print("saved", len(rows))
