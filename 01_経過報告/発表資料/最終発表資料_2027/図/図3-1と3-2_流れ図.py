"""図3-1 対象人口の抽出過程、図3-2 避難行動の処理手順。
使い方: uv run --no-project --with matplotlib python <このファイル>"""
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, Polygon
plt.rcParams.update({"font.family": "BIZ UDGothic"})
OUT = Path(__file__).parent
FS = 8.2
def canvas(w, h, xmax, ymax):
    f, a = plt.subplots(figsize=(w, h)); a.set_xlim(-1, xmax + 1); a.set_ylim(-1.5, ymax); a.axis("off"); return f, a
def box(a, x, y, w, h, t, fc="white", lw=.9):
    a.add_patch(FancyBboxPatch((x - w / 2, y - h / 2), w, h, boxstyle="round,pad=0,rounding_size=.8", fc=fc, ec="black", lw=lw, zorder=2)); a.text(x, y, t, ha="center", va="center", fontsize=FS, zorder=3, linespacing=1.35)
def dia(a, x, y, w, h, t):
    a.add_patch(Polygon([(x - w / 2, y), (x, y + h / 2), (x + w / 2, y), (x, y - h / 2)], fc="#f2f2f2", ec="black", lw=.9, zorder=2)); a.text(x, y, t, ha="center", va="center", fontsize=FS, zorder=3, linespacing=1.3)
def arr(a, *p, t=None, at=None, ha="left"):
    if len(p) > 2: a.plot([q[0] for q in p[:-1]], [q[1] for q in p[:-1]], color="black", lw=.9, zorder=1, solid_joinstyle="miter")
    a.annotate("", p[-1], xytext=p[-2], arrowprops=dict(arrowstyle="-|>", lw=.9, color="black", shrinkA=0, shrinkB=0), zorder=1)
    if t: a.text(*at, t, fontsize=7.4, ha=ha, va="center", zorder=4, bbox=dict(fc="white", ec="none", pad=.6))
# --- 図3-1
f, a = canvas(6.3, 5.6, 100, 90)
box(a, 50, 84, 56, 9, "国勢調査250mメッシュ人口\n（常総市域）"); arr(a, (50, 79.5), (50, 71.5))
box(a, 50, 66.5, 56, 10, "浸水範囲（t7）と交差する区画（市域候補）\n391区画・19,366人")
arr(a, (50, 61.5), (50, 57), (27, 57), (27, 49.5), t="中心点が水理計算域の内", at=(27, 54), ha="center"); arr(a, (50, 57), (77, 57), (77, 49.5), t="中心点が水理計算域の外", at=(77, 54), ha="center")
box(a, 27, 44.5, 46, 10, "動的計算の対象\n151起点・10,647人", fc="#dcebf7", lw=1.5); box(a, 77, 44.5, 40, 10, "別の台帳（抽出の会計のみ）\n240区画・8,719人")
arr(a, (27, 39.5), (27, 33)); box(a, 27, 26, 46, 14, "道路に接続した起点：150起点\n未接続の1起点も分母に残す\n（分母は10,647人のまま）")
arr(a, (27, 19), (27, 13)); box(a, 27, 6.5, 50, 13, "簡易実験の住民区分（私有車3,930台）\nType1 6,402人　Type2 2,648人\nType3 1,126人　Type4 471人")
f.savefig(OUT / "図3-1_対象人口の抽出過程.png", dpi=300, bbox_inches="tight", facecolor="white")
# --- 図3-2
f, a = canvas(6.5, 9.2, 130, 184); G = "#dcebf7"
box(a, 60, 179, 50, 8, "対象者（対象地域の住民）"); arr(a, (60, 175), (60, 169))
dia(a, 60, 160, 62, 18, "出発時刻（K1）が\n12時50分より前か"); arr(a, (29, 160), (12, 160), (12, 9), t="はい", at=(24, 162.5), ha="center")
arr(a, (60, 151), (60, 145), t="いいえ", at=(62, 148)); dia(a, 60, 136, 62, 18, "18時50分までに\n出発時刻が来るか")
arr(a, (91, 136), (125, 136), (125, 9), t="いいえ\n（未出発・避難しない）", at=(108, 141), ha="center")
arr(a, (60, 127), (60, 121), t="はい", at=(62, 124)); dia(a, 60, 114, 34, 14, "移動手段")
arr(a, (43, 114), (32, 114), (32, 105), t="私有車\n（同乗を含む）", at=(32, 118.5), ha="center"); dia(a, 32, 97, 32, 16, "市外へ\n向かう車か\n（K3）")
arr(a, (77, 114), (100, 114), (100, 107), t="デマンド交通を要求\n（Type3・Type4）", at=(100, 119), ha="center")
dia(a, 100, 97, 42, 20, "乗車が\n期限※1より前に\n始まるか")
arr(a, (60, 107), (60, 78), t="徒歩", at=(60, 101), ha="center")
box(a, 32, 74, 22, 8, "車で終点へ"); arr(a, (32, 89), (32, 78), t="いいえ", at=(33.5, 84))
box(a, 60, 74, 24, 9, "徒歩で終点へ\n（1回だけ）"); arr(a, (79, 97), (70, 97), (70, 78), t="いいえ", at=(73.5, 99.5), ha="center")
box(a, 100, 74, 34, 8, "デマンド交通で終点へ"); arr(a, (100, 87), (100, 78), t="はい", at=(102, 84))
box(a, 22, 56, 14, 13, "域外の\n出口へ\n走行"); arr(a, (16, 97), (16, 62.5), t="はい", at=(16, 84), ha="center")
dia(a, 66, 55, 62, 17, "通れる経路があるか\n（閉鎖のたびに再探索）")
a.plot([32, 100], [67, 67], color="black", lw=.9, zorder=1)
for x in (32, 60, 100): a.plot([x, x], [70, 67], color="black", lw=.9, zorder=1)
arr(a, (66, 67), (66, 63.5)); arr(a, (29, 55), (35, 55))
arr(a, (97, 55), (125, 55), t="いいえ（経路なし・\n閉鎖・徒歩の上限）", at=(109, 59.8), ha="center")
arr(a, (66, 46.5), (66, 41), t="はい", at=(68, 44)); dia(a, 66, 34, 26, 14, "着く先")
arr(a, (53, 34), (40, 34), (40, 9), t="域外の出口", at=(45, 36.5), ha="center"); arr(a, (79, 34), (83, 34), t="施設", at=(80.8, 37), ha="center")
dia(a, 99, 34, 32, 16, "施設に\n空きがあるか"); arr(a, (99, 26), (99, 21), (70, 21), (70, 9), t="はい", at=(85, 21), ha="center")
arr(a, (115, 34), (125, 34), t="いいえ※3", at=(117.5, 38), ha="center")
a.plot([107, 107, 22, 22], [30, 15.5, 15.5, 46], color="black", lw=.9, zorder=1); arr(a, (22, 46), (22, 49.5), t="いいえ※2", at=(60, 15.5), ha="center")
for x, w, t in ((12, 22, "開始前\n避難済み"), (40, 22, "域外退出"), (70, 22, "施設受入"), (119, 21, "逃げ遅れ")): box(a, x, 4.5, w, 9, t, fc=G, lw=1.5)
f.savefig(OUT / "図3-2_避難行動の処理手順.png", dpi=300, bbox_inches="tight", facecolor="white")
