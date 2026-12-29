"""図2-1 対象地域と避難にかかわる地理的条件。既存の公開データと計算の入力だけを使う（計算結果は読まない）。
使い方: 4年次本研究 で  04_プログラム/venv/Scripts/python.exe <このファイル>"""
import csv, io, json, zipfile, re
from pathlib import Path
import geopandas as gpd, matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from shapely.geometry import LineString, Point, Polygon, shape
from shapely.ops import unary_union
R = Path(__file__).resolve().parents[4]; P = R / "04_プログラム"; EPSG = 32654
plt.rcParams.update({"font.family": "BIZ UDGothic", "axes.unicode_minus": False})
city = gpd.read_file(P / "data/admin_boundary/N03-150101_08_GML/N03-20150101_08_GML/N03-15_08_150101.shp")
city = city[city.N03_007 == "08211"].to_crs(EPSG)
cells = gpd.read_file(R / "02_情報調査/氾濫・浸水/jdrt_realtime_20261015/derived/usace_candidate_v3/cells_utm54n.geojson")
domain = gpd.GeoSeries([unary_union(cells.geometry.buffer(0.05))], crs=EPSG)
roads = gpd.read_file(P / "output/network/joso_edges.gpkg").to_crs(EPSG)
t = (P / "output/scenario_cities/kinugawa_river.js").read_text(encoding="utf-8")
river = gpd.GeoSeries([shape(f["geometry"]) for f in json.loads(t[t.index("{"):t.rindex("}") + 1])["features"]], crs=4326).to_crs(EPSG)
z = zipfile.ZipFile(P / "data/flood_kml/D1-No917_joso.zip")
kml = z.read([n for n in z.namelist() if "201509101800" in n][0]).decode("utf-8")
seg = {}
for m in re.finditer(r"<Placemark.*?</Placemark>", kml, re.S):
    s = re.search(r"#LineStyle(\d)", m.group(0)).group(1)
    c = re.findall(r"([\d.]+),([\d.]+)", re.search(r"<coordinates>(.*?)</coord", m.group(0), re.S).group(1))
    seg.setdefault(s, []).append(LineString([(float(a), float(b)) for a, b in c]))
allseg = [l for v in seg.values() for l in v]
# 線の端点どうしに数mのすき間があるため、近い端点の順につないで1つの輪にする
rest = [list(l.coords) for l in allseg]; ring = rest.pop(0); gap = 0
while rest:
    e = Point(ring[-1]); k, rev, dist = min(((i, r, e.distance(Point(c[-1] if r else c[0]))) for i, c in enumerate(rest) for r in (0, 1)), key=lambda q: q[2])
    c = rest.pop(k); ring += c[::-1] if rev else c; gap = max(gap, dist)
print("つないだすき間の最大（約m）", round(gap * 1e5, 1)); assert gap * 1e5 < 30
flood = gpd.GeoSeries([Polygon(ring).buffer(0)], crs=4326).to_crs(EPSG)
print("18時の浸水範囲 km2", round(flood.area.sum() / 1e6, 1), "（国土地理院の記載は約21）")
line = lambda k: gpd.GeoSeries(seg[k], crs=4326).to_crs(EPSG)   # 1=越水 5=破堤
T = P / "output/sumo/regions/08211/experiments/jdrt_corrected_coordinates_static_build02/terminal_positions.csv"
info = {"shelter_2": ("石下小学校", 195), "shelter_3": ("水海道第一高等学校", 519), "shelter_4": ("水海道小学校", 193), "shelter_8": ("豊田小学校", 100)}
sh = [(r["place_id"], float(r["reference_lon"]), float(r["reference_lat"])) for r in csv.DictReader(io.open(T, encoding="utf-8-sig")) if r["place_id"] in info]
sh = gpd.GeoDataFrame({"id": [s[0] for s in sh]}, geometry=[Point(s[1:]) for s in sh], crs=4326).to_crs(EPSG)
X = R.parent / "jdrt_v2_research_data/evidence/A/k3/exit_direction_table_with_edges.csv"
ex = [r for r in csv.DictReader(io.open(X, encoding="utf-8-sig")) if r["eligible_basis"] == "True"]
assert len(ex) == 13 and len(sh) == 4
ex = gpd.GeoSeries([Point(float(r["lon"]), float(r["lat"])) for r in ex], crs=4326).to_crs(EPSG)
hw = roads.highway.astype(str)
main = roads[hw.str.contains("trunk|primary")]; sub = roads[hw.str.contains("secondary|tertiary")]
rv = unary_union(list(river.geometry)); cross = roads[roads.intersects(rv) & ~hw.str.contains("motorway")]
pts = []
for g in cross.geometry:
    p = g.intersection(rv).centroid
    if all(p.distance(q) > 150 for q in pts): pts.append(p)
print("鬼怒川を渡る道路の橋", len(pts))
x0, y0, x1, y1 = city.total_bounds
fig, ax = plt.subplots(figsize=(6.3, 8.5))
city.plot(ax=ax, fc="#fafafa", ec="none", zorder=0)
domain.plot(ax=ax, fc="#e3e3e3", ec="none", zorder=1)
flood.plot(ax=ax, fc="#9ecae1", ec="none", alpha=.75, zorder=2)
sub.plot(ax=ax, color="#b0b0b0", lw=.35, zorder=3); main.plot(ax=ax, color="#555555", lw=.9, zorder=4)
river.plot(ax=ax, color="#2171b5", lw=2.6, zorder=5)
domain.boundary.plot(ax=ax, color="black", lw=1.1, zorder=6)
city.boundary.plot(ax=ax, color="#444444", lw=1.1, ls="-.", zorder=6)
b = line("5").union_all().centroid; o = line("1").union_all().centroid
ax.scatter([b.x], [b.y], marker="X", s=130, fc="#d7191c", ec="black", lw=.8, zorder=11); ax.scatter([o.x], [o.y], marker="D", s=62, fc="#ff9900", ec="black", lw=.8, zorder=11)
ax.scatter([p.x for p in pts], [p.y for p in pts], marker="s", s=17, fc="white", ec="black", lw=.9, zorder=9)
ax.scatter(ex.x, ex.y, marker="^", s=42, fc="#1a9641", ec="black", lw=.6, zorder=9)
ax.scatter(sh.geometry.x, sh.geometry.y, marker="*", s=190, fc="#ffe600", ec="black", lw=.8, zorder=10)
bb = dict(boxstyle="round,pad=.2", fc="white", ec="#888888", lw=.5, alpha=.94)
def note(txt, xy, d, **k): ax.annotate(txt, xy, xytext=d, textcoords="offset points", fontsize=9, bbox=bb, zorder=12, arrowprops=dict(arrowstyle="-", lw=.6), **k)
off = {"shelter_2": (-112, 16), "shelter_8": (48, 34), "shelter_3": (48, -34), "shelter_4": (58, -72)}
for i, g in zip(sh.id, sh.geometry): note(f"{info[i][0]}\n（定員{info[i][1]}人）", (g.x, g.y), off[i])
note("決壊（三坂町）\n12時50分頃", (b.x, b.y), (-98, -8)); note("溢水（若宮戸）\n6時頃", (o.x, o.y), (-92, 8))
ax.set_xlim(x0 - 600, x1 + 2600); ax.set_ylim(y0 - 500, domain.total_bounds[3] + 400); ax.set_aspect("equal"); ax.set_xticks([]); ax.set_yticks([])
sx, sy = x1 - 500, y0 + 100
ax.plot([sx, sx + 2000], [sy, sy], color="black", lw=2.5); ax.text(sx + 1000, sy + 130, "2 km", ha="center", fontsize=9)
ax.annotate("北", (x1 + 2000, y1 + 1200), xytext=(x1 + 2000, y1 - 250), ha="center", fontsize=9, arrowprops=dict(arrowstyle="-|>", lw=1.3, color="black"))
h = [Line2D([], [], color="#444444", lw=1.1, ls="-.", label="常総市の行政界（2015年）"), Patch(fc="#e3e3e3", ec="black", label="対象地域（水理計算域）"),
     Patch(fc="#9ecae1", label="推定浸水範囲（9月10日18時）"), Line2D([], [], color="#2171b5", lw=2.6, label="鬼怒川"),
     Line2D([], [], marker="X", ls="", ms=9, mfc="#d7191c", mec="black", label="決壊箇所"), Line2D([], [], marker="D", ls="", ms=6.5, mfc="#ff9900", mec="black", label="溢水箇所"),
     Line2D([], [], marker="*", ls="", ms=12, mfc="#ffe600", mec="black", label="対象地域内の避難所（4か所）"), Line2D([], [], marker="^", ls="", ms=6.5, mfc="#1a9641", mec="black", label="行き先にできる域外の出口（13か所）"),
     Line2D([], [], marker="s", ls="", ms=4.5, mfc="white", mec="black", label="鬼怒川を渡る橋"), Line2D([], [], color="#555555", lw=1, label="主要な道路")]
ax.legend(handles=h, loc="upper center", bbox_to_anchor=(.5, -.01), ncol=2, fontsize=9, frameon=False, columnspacing=1.0, handletextpad=.5)
fig.savefig(Path(__file__).with_suffix(".png"), dpi=300, bbox_inches="tight", facecolor="white")
