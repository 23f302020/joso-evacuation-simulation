"""卒業論文の自動点検。草稿（*_本文v02.md）と組んだWordを読むだけで、書き換えない。
項目と出典は ../最終論文の点検表.md 。使い方（このフォルダで）:
    uv run --no-project --with python-docx --with pillow python -X utf8 check_thesis.py 卒業論文_23F302020_vNN.docx"""
import re, sys
from collections import Counter
from docx import Document
from docx.oxml.ns import qn
from docx.shared import Mm
from PIL import Image
import build_thesis_docx as b

names = [b.ABSTRACT] + b.CHAPTERS + b.APPENDICES; bad = 0
def report(code, title, hits, warn=False):
    global bad; bad += bool(hits) and not warn
    print(f"[{'OK' if not hits else '要確認' if warn else 'NG'}] {code} {title}：{len(hits)}件"); [print("     ", h) for h in hits[:40]]

paras, caps, sents, items = [], [], [], []   # (章, 本文段落)
for n in names:
    refs = False; tag = n.split("_本文")[0][:14]; buf = []
    for l in (b.DRAFT / n).read_text(encoding="utf-8").split("\n") + [""]:
        s = l.strip()
        if s.startswith("#"): refs = "文献" in s
        if refs or s.startswith(("#", ">", "|", "![")) or not s:
            if buf: paras.append((tag, "".join(buf))); buf = []
            if s.startswith("|") and not refs: items.append((tag, s))
            continue
        if re.match(r"^(-|\d+\.) ", s): items.append((tag, s)); continue
        buf.append(s)
body = [(t, p) for t, p in paras if not b.CAPTION_RE.match(p) and not b.NOTE_RE.match(p)]
alltext = [(t, p) for t, p in paras + items]
for t, p in body: sents += [(t, s + "．") for s in p.split("．") if s.strip()]
show = lambda t, s: f"{t}：{s[:110]}"
rx = lambda pat, src=alltext: [show(t, "…" + p[max(0, m.start() - 25):m.end() + 25] + "…") for t, p in src for m in re.finditer(pat, p)]

report("A1", "1文が80字を超える", [f"{t}（{len(s)}字）：{s[:90]}" for t, s in sorted(sents, key=lambda x: -len(x[1])) if len(s) > 80], True)
report("A2", "逆接（しかし・ただし・一方）が1段落に3回以上、または「しかし」が2回以上", [show(t, p) for t, p in body if p.count("しかし") > 1 or len(re.findall("しかし|ただし|一方，", p)) > 2], True)
report("A3", "です・ます、話し言葉", rx(r"(です|ます|でした|ました)(．|，)|とても|だから，|なので，|すごく|やっぱり|ちゃんと"))
report("A4", "私は・我々は", rx(r"私は|我々|私たち|筆者は"))
report("A5", "回りくどい言い方", rx(r"の実施を行|を実施を|することを行|することができる|の(分析|計算|調査|比較|検討|確認)を行"), True)
report("A6", "「分からなかった」", rx(r"分からなかった|わからなかった"))
report("A7", "かっこの中に文", rx(r"（[^（）]*．[^（）]*）"), True)
report("A8", "句読点の「、。」、半角の「,」「.」の句読点", rx(r"[、。]|[ぁ-んァ-ヶ一-龠][,.](?!\d)"))
report("A9", "太字・作業用の印・版名・ファイル名", rx(r"\*\*|【|<br>|TODO|［文献|runV2|(?<![A-Za-z_])v[12](?![A-Za-z0-9_])|PAP|Registry|\.(py|csv|json|md)\b"), True)
report("A10", "全角の数字、桁区切りの無い5桁以上", rx(r"[０-９]|(?<![\d,.#A-Za-z_/=\-])\d{5,}(?![\d,.]*[A-Za-z_#/])"), True)
report("A11", "同じものの別の呼び方（DRT、オンデマンド、シード、逃げ遅れ者 など）", rx(r"(?<![A-Za-z])J?DRT(?![A-Za-z])|オンデマンド交通|シード|逃げ遅れ者|渋滞損失|ロスタイム"), True)
report("A12", "数字と単位の間の空き", rx(r"\d (m|km|秒|分|人|台|件|%)(?![a-z])"), True)

text = "\n".join(p for _, p in alltext); capl = [(t, p) for t, p in paras if b.CAPTION_RE.match(p)]
lab = [re.match(r"(図|表)([A-Z\d]+)-(\d+)", p) for _, p in capl]; ids = [m[0] for m in lab]
order = {}; [order.setdefault((m[1], m[2]), []).append(int(m[3])) for m in lab]
report("B1", "図表番号が章ごとの通し番号でない", [f"{k} {v}" for k, v in order.items() if v != list(range(1, len(v) + 1))])
flow = "\n".join(p for n in names for p in [(b.DRAFT / n).read_text(encoding="utf-8")]); first = lambda i: re.search(re.escape(i) + r"(?!\d)", flow).start()
capat = lambda i: re.search("^" + re.escape(i) + "　", flow, re.M).start()
report("B2", "本文で触れる前に置いた図表、触れていない図表", [i for i in ids if first(i) >= capat(i)])
report("B3", "表題の無い図表への参照", sorted({m for m in re.findall(r"(?:図|表)(?:[A-D]|\d)-\d+", text)} - set(ids)))
raw = {n: (b.DRAFT / n).read_text(encoding="utf-8").split("\n") for n in names}; pos = []
for n, L in raw.items():
    L = [l for l in L if l.strip()]
    for i, l in enumerate(L):
        if re.match(r"^表[A-Z\d]+-\d+　", l) and not L[i + 1].startswith("|"): pos.append(f"{l[:20]} の下に表が無い")
        if re.match(r"^図[A-Z\d]+-\d+　", l) and not L[i - 1].startswith("!["): pos.append(f"{l[:20]} の上に図が無い")
        if l.startswith("|") and not L[i - 1].startswith("|") and not re.match(r"^表[A-Z\d]+-\d+　", L[i - 1]): pos.append(f"{n[:8]} 表題の無い表：{l[:40]}")
report("B4", "題の位置（表は上、図は下）", pos)
report("B5", "無い節への参照", sorted({s for s in re.findall(r"(?<![\d.])(\d\.\d|[A-D]\.\d)節", text)} - set(re.findall(r"^#+ (\d\.\d|[A-D]\.\d)", flow, re.M)) - {"5.5"}))
r9 = []; figs = re.findall(r"!\[(.*?)\]\((.*?)\)", flow)
for a, f in figs:
    q = (b.DRAFT / f).resolve()
    if not q.exists(): r9.append(f"{f} が無い"); continue
    im = Image.open(q); w, h = (x / b.FIG_DPI * 25.4 for x in im.size)
    if w > b.FIG_MAX_WIDTH_MM or h > b.FIG_MAX_HEIGHT_MM: r9.append(f"{a} {w:.0f}×{h:.0f}mm")
small = [f"{p.name}：{m}pt" for p in sorted((b.DRAFT.parent / "図").glob("*.py")) for m in re.findall(r"(?:fontsize=|font\.size\": |FS = )([\d.]+)", p.read_text(encoding="utf-8")) if float(m) < 9]
report("B7", "9ptより小さい図の文字", small)
report("B6", "図の画像が無い、本文幅か高さの上限を超える（300dpiで置く）", r9)

b.number_citations(b.CHAPTERS + b.APPENDICES)
d = Document(sys.argv[1]); full = [p.text for p in d.paragraphs]; k = max(i for i, x in enumerate(full) if x == "参考文献")
pre = "\n".join(full[:k]) + "\n".join(c.text for t in d.tables for r in t.rows for c in r.cells)
seen = list(dict.fromkeys(int(x) for x in re.findall(r"\[(\d+)\]", "\n".join(full[:k])))); lst = [x for x in full[k + 1:] if re.match(r"^\[\d+\]", x)]
report("C1", "文献番号が引用順でない（段落の中だけで見る。表で初めて引く番号は飛ぶ）", [str(seen)] if seen != sorted(seen) else [], True)
report("C2", "文献一覧の番号が1からの連番でない", [] if [int(re.match(r"\[(\d+)", x)[1]) for x in lst] == list(range(1, len(lst) + 1)) else ["連番でない"])
report("C3", "URLがあるのに閲覧日が無い（DOIを除く）", [x[:120] for x in lst if "http" in x and "doi.org" not in x and not re.search("閲覧|取得|アクセス", x)], True)
report("C4", "発行年の無い文献", [x[:120] for x in lst if not re.search(r"(19|20)\d\d|平成|令和", x)], True)
fonts = Counter(f.get(qn("w:eastAsia")) for f in d.element.body.iter(qn("w:rFonts"))) + Counter(f.get(qn("w:ascii")) for f in d.element.body.iter(qn("w:rFonts")))
report("D1", "決めた4書体以外", [f"{k} {v}" for k, v in fonts.items() if k and k not in (b.MINCHO, b.GOTHIC, b.CENTURY, b.ARIAL)])
report("D2", "下線・斜体・黒以外の文字", [r.text for p in d.paragraphs for r in p.runs if r.italic or r.underline or (r.font.color and r.font.color.rgb and str(r.font.color.rgb) != "000000")])
small = Counter(r.font.size.pt for t in d.tables for row in t.rows for c in row.cells for p in c.paragraphs for r in p.runs if r.font.size); report("D3", "9ptより小さい表の文字", [str(x) for x in small if x < 9])
wid = []
for i, t in enumerate(d.tables):
    w = sum(int(g.get(qn("w:w"))) for g in t._tbl.tblGrid.findall(qn("w:gridCol"))) / 1440 * 25.4
    if w > (247.5 if len(t.columns) >= b.WIDE_TABLE_COLS else 165.5): wid.append(f"表{i + 1} {w:.0f}mm")
report("D4", "本文幅からはみ出す表", wid)
report("D5", "見出し行を次のページでくり返さない表", [str(i + 1) for i, t in enumerate(d.tables) if t.rows[0]._tr.find(".//" + qn("w:tblHeader")) is None])
report("D6", "用紙がA4でない", [str(i) for i, s in enumerate(d.sections) if {round(s.page_width.mm), round(s.page_height.mm)} != {210, 297}])
report("D7", "空欄（＿＿）", [x for x in full if "＿＿" in x], True); report("D8", "謝辞が無い", [] if any(x.startswith("謝辞") for x in full) else ["謝辞が無い"], True)
print("文", len(sents), "段落", len(body), "表", len(d.tables), "図", len(figs), "文献", len(lst), "／NG", bad)
