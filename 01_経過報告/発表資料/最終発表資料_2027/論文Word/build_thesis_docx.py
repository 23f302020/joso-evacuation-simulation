"""本文草稿（*_本文v02.md）から卒業論文のWordを組む。

書式の正本は ../最終論文の形式定義.md 。この中の数値はそこに合わせる。
使い方（このフォルダで）:
    uv run --no-project --with python-docx --with pillow python build_thesis_docx.py --out 卒業論文_23F302020_v02.docx
出力先に同名のファイルがあれば止まる（上書きしない）。草稿は読むだけで書き換えない。
目次の中身は Word で更新する。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt, RGBColor
from PIL import Image

HERE = Path(__file__).resolve().parent
DRAFT = HERE.parent / "本文草稿"

# 本文に入れる草稿（書けた分だけ）。並びは論文の順。
CHAPTERS = [
    "第1章_序論_本文v02.md",
    "第2章_対象地域と既往研究_本文v02.md",
    "第3章_研究方法_本文v02.md",
    "第4章_結果_本文v02.md",
    "第5章_5.1-5.4_考察_本文v02.md",
    "第5章_5.5_限界と適用範囲_本文v02.md",
    "第6章_結論_本文v02.md",
]
ABSTRACT = "要旨_本文v02.md"
APPENDICES = [
    "付録A_基礎分析と修正履歴_本文v02.md",
    "付録B_入力と計算条件_本文v02.md",
    "付録C_試行記録と集計方法_本文v02.md",
    "付録D_道路交通の詳細_本文v02.md",
]

TITLE = "河川氾濫時の避難支援におけるデマンド交通の導入価値"
SUBTITLE = "― 常総市を対象とした逃げ遅れ人数と交通渋滞の分析 ―"

# 形式定義 §1〜§3
MINCHO, GOTHIC = "ＭＳ 明朝", "ＭＳ ゴシック"
CENTURY, ARIAL = "Century", "Arial"
BODY_PT = 10.5
LINE_PITCH_PT = 19.45  # 本文の高さ 247mm ÷ 36行
TEXT_WIDTH_MM = 165
CHARS_PER_LINE = 40
FIG_DPI, FIG_MAX_WIDTH_MM = 300, 165  # 図は描いた大きさのまま置く（図の中の文字を9pt以上に保つため）
FIG_MAX_HEIGHT_MM = 200
WIDE_TABLE_COLS = 7  # これ以上の列の表は横向きのページに置く

CAPTION_RE = re.compile(r"^(図|表)(?:[A-Z]|\d+)-\d+　")
NOTE_RE = re.compile(r"^(注\d*：|※\d*)")
CITE_RE = re.compile(r"［(\d+)］")
NUMERIC_RE = re.compile(r"^[\d,.\-−–〜~%％±+＋×／/（）()\s約]*$")
RANGE_RE = re.compile(r"[−＋+\d,.]+（[^（）]*\d[^（）]*）")  # 平均（最小〜最大）


# ---------- 文字と段落の書式 ----------

def set_fonts(el, east: str, west: str) -> None:
    """run か style の rPr に和文・欧文の書体を直接入れる（テーマの書体を外す）。"""
    rpr = el.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.insert(0, rfonts)
    for a in list(rfonts.attrib):
        if a.endswith("Theme"):
            del rfonts.attrib[a]
    for a in ("ascii", "hAnsi", "cs"):
        rfonts.set(qn(f"w:{a}"), west)
    rfonts.set(qn("w:eastAsia"), east)


def style_fonts(style, east, west, size, bold=False):
    style.font.size = Pt(size)
    style.font.bold = bold
    style.font.italic = False
    style.font.color.rgb = RGBColor(0, 0, 0)
    set_fonts(style.element, east, west)


def clean_inline(s: str) -> str:
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"\*([^*\n]+)\*", r"\1", s)  # 誌名の斜体の印は外す（形式定義 §2・§7）
    def renumber(m):
        return "".join(f"[{n}]" for n in sorted(CITE_NO.get(int(x), int(x)) for x in CITE_RE.findall(m[0])))
    return re.sub(r"(?:［\d+］)+", renumber, s)


CITE_NO: dict[int, int] = {}  # 草稿の仮番号 → 最初に引いた順の番号


def number_citations(names):
    """文献番号を、論文の並びで最初に引いた順に付け直す（形式定義 §7）。草稿の番号は変えない。"""
    listed = set()
    for name in names:
        text = (DRAFT / name).read_text(encoding="utf-8")
        body = "\n".join(l for l in text.splitlines() if not re.match(r"^-\s*［\d+］", l))
        listed |= {int(n) for n in re.findall(r"^-\s*［(\d+)］", text, flags=re.M)}
        for n in CITE_RE.findall(body):
            CITE_NO.setdefault(int(n), len(CITE_NO) + 1)
    if set(CITE_NO) - listed:
        raise SystemExit(f"文献一覧に無い番号を引いている：{sorted(set(CITE_NO) - listed)}")
    unused = sorted(listed - set(CITE_NO))
    print("本文で引いていない文献（草稿の番号）：", unused or "なし")
    for n in unused:
        CITE_NO[n] = len(CITE_NO) + 1


def add_text(p, text, size=None, bold=False, east=MINCHO, west=CENTURY):
    r = p.add_run(clean_inline(text))
    if size:
        r.font.size = Pt(size)
    r.font.bold = bold
    set_fonts(r._r, east, west)
    return r


def pf(p, align=None, first=None, left=None, before=0, after=0, keep=False):
    f = p.paragraph_format
    if align is not None:
        p.alignment = align
    if first is not None:
        f.first_line_indent = first
    if left is not None:
        f.left_indent = left
    f.space_before = Pt(before)
    f.space_after = Pt(after)
    f.keep_with_next = keep


def no_grid(p):
    """画像や表の中の行を文字の格子に合わせない（行が2倍に伸びるのを防ぐ）。"""
    e = OxmlElement("w:snapToGrid")
    e.set(qn("w:val"), "0")
    p._p.get_or_add_pPr().append(e)


def char(n: float):
    return Pt(BODY_PT * n)


# ---------- 文書の骨組み ----------

def setup_styles(doc):
    st = doc.styles
    style_fonts(st["Normal"], MINCHO, CENTURY, BODY_PT)
    st["Normal"].paragraph_format.space_after = Pt(0)
    st["Normal"].paragraph_format.line_spacing = 1.0
    heads = {
        "Heading 1": (14, LINE_PITCH_PT * 0, LINE_PITCH_PT),
        "Heading 2": (12, LINE_PITCH_PT, 0),
        "Heading 3": (BODY_PT, LINE_PITCH_PT / 2, 0),
        "Heading 4": (BODY_PT, LINE_PITCH_PT / 2, 0),
    }
    for name, (size, before, after) in heads.items():
        s = st[name]
        style_fonts(s, GOTHIC, ARIAL, size, True)
        f = s.paragraph_format
        f.space_before, f.space_after = Pt(before), Pt(after)
        f.keep_with_next = True
        f.first_line_indent = Pt(0)
        f.left_indent = Pt(0)
        f.alignment = WD_ALIGN_PARAGRAPH.LEFT
    st["Heading 1"].paragraph_format.page_break_before = True


def page_setup(section):
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.top_margin = section.bottom_margin = Mm(25)
    section.left_margin, section.right_margin = Mm(25), Mm(20)
    section.header_distance, section.footer_distance = Mm(12), Mm(12)
    set_grid(section)


def set_grid(section):
    """文字の格子。字の間隔は縦向きの40字/行と同じにする（横向きでも字の詰まり方を変えない）。"""
    sp = section._sectPr
    for g in sp.findall(qn("w:docGrid")):
        sp.remove(g)
    grid = OxmlElement("w:docGrid")
    grid.set(qn("w:type"), "linesAndChars")
    grid.set(qn("w:linePitch"), str(round(LINE_PITCH_PT * 20)))
    pitch_pt = TEXT_WIDTH_MM / 25.4 * 72 / CHARS_PER_LINE
    grid.set(qn("w:charSpace"), str(round((pitch_pt - BODY_PT) * 4096)))
    sp.append(grid)


def drop_spacer(doc) -> bool:
    """直前が、表の後にあけた空行なら取り除く。"""
    els = [e for e in doc.element.body if e.tag != qn("w:sectPr")]
    if len(els) < 2 or els[-2].tag != qn("w:tbl") or els[-1].tag != qn("w:p") or "".join(els[-1].itertext()).strip():
        return False
    doc.element.body.remove(els[-1])
    return True


def switch_orientation(doc, landscape: bool):
    """改ページして向きを変える（列の多い表だけを横向きのページに置くため）。ページ番号は続ける。"""
    drop_spacer(doc)
    s = doc.add_section(WD_SECTION.NEW_PAGE)
    # 区切りの段落を1ptにする（表がページいっぱいのとき、空のページができるのを防ぐ）
    q = doc.paragraphs[-1]
    if not q.text:
        q.paragraph_format.line_spacing = Pt(1)
        q.paragraph_format.space_before = q.paragraph_format.space_after = Pt(0)
        no_grid(q)
    if landscape:
        s.orientation = WD_ORIENT.LANDSCAPE
        s.page_width, s.page_height = Mm(297), Mm(210)
        s.left_margin, s.right_margin = Mm(25), Mm(25)
        s.top_margin, s.bottom_margin = Mm(25), Mm(20)
    else:
        s.orientation = WD_ORIENT.PORTRAIT
        page_setup(s)
    set_grid(s)  # ページ番号を続ける処理は main の最後で行う


def field(p, instr: str, placeholder: str):
    def fc(t):
        r = OxmlElement("w:r")
        e = OxmlElement("w:fldChar")
        e.set(qn("w:fldCharType"), t)
        r.append(e)
        p._p.append(r)
    fc("begin")
    r = OxmlElement("w:r")
    it = OxmlElement("w:instrText")
    it.set(qn("xml:space"), "preserve")
    it.text = f" {instr} "
    r.append(it)
    p._p.append(r)
    fc("separate")
    add_text(p, placeholder)
    fc("end")


def page_numbers(section, fmt: str | None):
    section.footer.is_linked_to_previous = False
    p = section.footer.paragraphs[0]
    if fmt is None:
        return
    for old in section._sectPr.findall(qn("w:pgNumType")):  # 前の節から写された設定を消す
        section._sectPr.remove(old)
    pg = OxmlElement("w:pgNumType")
    pg.set(qn("w:fmt"), fmt)
    pg.set(qn("w:start"), "1")
    # pgNumType は sectPr の中で cols/docGrid より前に置く
    sp = section._sectPr
    anchor = sp.find(qn("w:cols"))
    if anchor is not None:
        anchor.addprevious(pg)
    else:
        sp.append(pg)
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    field(p, "PAGE", "1")


def title_page(doc):
    def line(text, size, east=MINCHO, west=CENTURY, bold=False, before=0):
        p = doc.add_paragraph()
        pf(p, WD_ALIGN_PARAGRAPH.CENTER, Pt(0), before=before)
        add_text(p, text, size, bold, east, west)
    line("令和8年度　卒業論文", 12, GOTHIC, ARIAL, before=48)
    cut = TITLE.index("デマンド交通")  # 語の途中で折り返さないよう、ここで改行する
    line(TITLE[:cut], 18, GOTHIC, ARIAL, True, before=96)
    line(TITLE[cut:], 18, GOTHIC, ARIAL, True)
    line(SUBTITLE, 14, GOTHIC, ARIAL, before=12)
    line("＿＿＿＿学部　＿＿＿＿学科", 14, before=150)
    line("眞坂研究室", 14, before=8)
    line("学籍番号　23F302020", 14, before=36)
    line("古賀　玲次", 14, before=8)
    line("指導教員　眞坂　＿＿＿＿", 12, before=60)
    line("＿＿＿＿年＿＿月", 12, before=24)


def abstract_page(doc):
    """要旨（形式定義 §4.2、1ページ）。目次には載せないので、見出しのスタイルは使わない。"""
    p = doc.add_paragraph()
    pf(p, WD_ALIGN_PARAGRAPH.CENTER, Pt(0), after=LINE_PITCH_PT)
    add_text(p, "要旨", 14, True, GOTHIC, ARIAL)
    for s in (DRAFT / ABSTRACT).read_text(encoding="utf-8").split("\n\n"):
        s = s.strip()
        if s and not s.startswith(("#", ">")):
            body_para(doc, s)


def toc_page(doc):
    p = doc.add_paragraph()
    p.paragraph_format.page_break_before = True
    pf(p, WD_ALIGN_PARAGRAPH.CENTER, Pt(0), after=LINE_PITCH_PT)
    add_text(p, "目次", 14, True, GOTHIC, ARIAL)
    p = doc.add_paragraph()
    field(p, 'TOC \\o "1-2" \\h \\z \\u', "（Wordで目次を更新する）")


# ---------- 本文の部品 ----------

def heading(doc, level: int, text: str):
    m = re.match(r"^(\S+?)[ 　]+(.+)$", text.strip())
    if m:
        text = f"{m.group(1)}　{m.group(2)}"
    p = doc.add_paragraph(style=f"Heading {level}")
    add_text(p, text, east=GOTHIC, west=ARIAL)
    return p


def body_para(doc, text):
    p = doc.add_paragraph()
    pf(p, WD_ALIGN_PARAGRAPH.JUSTIFY, char(1))
    add_text(p, text)


def caption(doc, text, is_table):
    p = doc.add_paragraph()
    pf(p, WD_ALIGN_PARAGRAPH.CENTER, Pt(0),
       before=LINE_PITCH_PT / 2 if is_table else 0,
       after=0 if is_table else LINE_PITCH_PT / 2, keep=is_table)
    add_text(p, text)


def note(doc, text):
    """図表の注。表のすぐ下に置き、注の後をあける。注が続くときは間をあけない。"""
    if drop_spacer(doc):  # 注だけが次のページへ行かないよう、表の最後の行とつなぐ
        for c in doc.tables[-1].rows[-1].cells:
            c.paragraphs[0].paragraph_format.keep_with_next = True
    prev = doc.paragraphs[-1]
    if prev._p is doc.element.body[-2] and prev.text.startswith(("注", "※")):
        prev.paragraph_format.space_after = Pt(0)
    p = doc.add_paragraph()
    pf(p, WD_ALIGN_PARAGRAPH.JUSTIFY, Pt(0), before=2, after=10)
    no_grid(p)
    add_text(p, text, 9)


def list_item(doc, text, number=None):
    p = doc.add_paragraph()
    if number:
        pf(p, WD_ALIGN_PARAGRAPH.JUSTIFY, char(-2), char(3))
        add_text(p, f"{number}) {text}")
    else:
        pf(p, WD_ALIGN_PARAGRAPH.JUSTIFY, char(-1), char(2))
        add_text(p, f"・{text}")


def figure(doc, img_path: Path, label: str):
    with Image.open(img_path) as im:
        w, h = im.size
    w_mm = w / FIG_DPI * 25.4
    assert w_mm <= FIG_MAX_WIDTH_MM, f"{label} の幅 {w_mm:.0f}mm が本文幅を超える"
    if w_mm * h / w > FIG_MAX_HEIGHT_MM:
        w_mm = FIG_MAX_HEIGHT_MM * w / h
    p = doc.add_paragraph()
    pf(p, WD_ALIGN_PARAGRAPH.CENTER, Pt(0), before=LINE_PITCH_PT / 2, keep=True)
    no_grid(p)
    p.add_run().add_picture(str(img_path), width=Mm(w_mm))


def table(doc, rows: list[str], width_mm: float = TEXT_WIDTH_MM):
    def split(r):
        return [c.strip() for c in r.strip().strip("|").split("|")]
    head = split(rows[0])
    aligns = [c.startswith(":") and c.endswith(":") for c in split(rows[1])]
    body = [split(r) for r in rows[2:]]
    ncol = len(head)
    size = BODY_PT if ncol <= 3 else 9
    t = doc.add_table(rows=1 + len(body), cols=ncol)
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    tblPr = t._tbl.tblPr
    for old in tblPr.findall(qn("w:tblW")):
        tblPr.remove(old)
    w = OxmlElement("w:tblW")
    w.set(qn("w:w"), str(int(width_mm / 25.4 * 1440)))
    w.set(qn("w:type"), "dxa")
    tblPr.append(w)
    b = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        e = OxmlElement(f"w:{side}")
        e.set(qn("w:val"), "single")
        e.set(qn("w:sz"), "4")  # 0.5pt
        e.set(qn("w:space"), "0")
        e.set(qn("w:color"), "000000")
        b.append(e)
    tblPr.append(b)
    # 列の幅は中身の長さで配分する（短い列を細く、文の入る列を広く）
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tblPr.append(layout)
    def units(x: str) -> float:  # 全角1、半角0.5で数えた幅
        return sum(0.5 if ord(ch) < 0x2000 else 1 for ch in x)

    def longest_token(x: str) -> float:  # 途中で折り返したくない語の幅
        if re.fullmatch(r"[\d.]+(／[\d.]+)+", clean_inline(x)):  # 「83.3／83.4」のような組は割らない
            return units(clean_inline(x)) * 1.2
        toks = [t for t in re.split(r"[（(・／/，、 ）)]", clean_inline(x)) if t]
        return max((sum(1.05 if ch.isascii() and ch.isupper() else 0.72 if ord(ch) < 0x2000 else 1 for ch in t) for t in toks), default=0)

    char_tw = size * 20 * 1.1  # 1字の幅（twip）。字間の分を少し足す
    pad_tw = 230               # セルの左右の余白
    total_tw = int(width_mm / 25.4 * 1440)
    mins, weights = [], []
    for j in range(ncol):
        col = [clean_inline(r[j]) if j < len(r) else "" for r in body] or [""]
        need = max([min(longest_token(c), 9) for c in col] + [min(longest_token(head[j]), 6), 2])
        ranges = [units(c[c.index("（"):]) * 1.3 for c in col if RANGE_RE.fullmatch(c)]  # 範囲は1行に収める
        need = max([need] + ranges)
        mins.append(int(need * char_tw + pad_tw))
        lens = [units(c) for c in col]
        weights.append(min(0.6 * sum(lens) / len(lens) + 0.4 * max(lens), 45))
    if sum(mins) > total_tw:  # 入りきらないときは、条件名の列（1列目）を残して、ほかを同じ割合で縮める
        first = min(mins[0], total_tw // 3)
        others = sum(mins[1:]) or 1
        mins = [first] + [int(m * (total_tw - first) / others) for m in mins[1:]]
    rest = max(total_tw - sum(mins), 0)
    wsum = sum(weights) or 1
    twips = [int(m + rest * w / wsum) for m, w in zip(mins, weights)]
    grid = t._tbl.tblGrid
    for gc, tw in zip(grid.findall(qn("w:gridCol")), twips):
        gc.set(qn("w:w"), str(tw))
    # 小さい表はページをまたがない。大きい表は、見出し行だけ、または最後の1行だけが離れないようにする
    small = len(body) <= 12 and all(units(clean_inline(c)) <= 24 for r in body for c in r)
    for i, cells in enumerate([head] + body):
        row = t.rows[i]
        keep = i < len(body) and (small or i <= 1 or i == len(body) - 1)
        trPr = row._tr.get_or_add_trPr()
        trPr.append(OxmlElement("w:cantSplit"))
        if i == 0:
            trPr.append(OxmlElement("w:tblHeader"))
        for j in range(ncol):
            text = cells[j] if j < len(cells) else ""
            c = row.cells[j]
            c.width = Mm(twips[j] / 1440 * 25.4)
            p = c.paragraphs[0]
            plain = clean_inline(text)
            center = i == 0 or (j < len(aligns) and aligns[j]) or bool(
                plain and (plain == "—" or NUMERIC_RE.match(plain)))
            pf(p, WD_ALIGN_PARAGRAPH.CENTER if center else WD_ALIGN_PARAGRAPH.LEFT, Pt(0), keep=keep)
            no_grid(p)
            if i and RANGE_RE.fullmatch(plain) and units(plain) * size * 20 * 1.35 + pad_tw > twips[j]:
                text = plain.replace("（", "\n（")  # 平均と範囲の間で折り返す
            add_text(p, text, size, bold=(i == 0))
            if i == 0:
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:color"), "auto")
                shd.set(qn("w:fill"), "E7E6E6")
                c._tc.get_or_add_tcPr().append(shd)
    doc.add_paragraph()  # 表の後に1行あける


# ---------- 草稿を流す ----------

def render_md(doc, lines: list[str], base: Path, refs: list, shift: int = 0):
    """草稿の行を本文として流す。shift は見出しの段を下げる数（第5章用）。"""
    i, buf, in_refs, wide = 0, [], False, False

    def next_table_cols() -> int:
        j = i
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j].strip().startswith("|"):
            return len(lines[j].strip().strip("|").split("|"))
        return 0

    def end_wide():
        """横向きのページを閉じて縦向きに戻す（表の注までは横向きのページに残す）。"""
        nonlocal wide
        if wide:
            switch_orientation(doc, False)
            wide = False

    def flush():
        nonlocal buf, wide
        if buf:
            text = "".join(s.strip() for s in buf)
            if CAPTION_RE.match(text):
                is_table = text.startswith("表")
                end_wide()
                if is_table and next_table_cols() >= WIDE_TABLE_COLS:
                    switch_orientation(doc, True)
                    wide = True
                caption(doc, text, is_table)
            elif NOTE_RE.match(text):
                note(doc, text)
            else:
                end_wide()
                body_para(doc, text)
            buf = []

    while i < len(lines):
        s = lines[i].strip()
        if in_refs:  # 第2章末の文献一覧は参考文献へ回す
            m = re.match(r"^-\s*［(\d+)］(.*)$", s)
            if m:
                refs.append((int(m.group(1)), m.group(2).strip()))
            i += 1
            continue
        if not s or s.startswith(">") or s == "---":
            flush(); i += 1; continue
        if s.startswith("#"):
            flush()
            level = len(s) - len(s.lstrip("#"))
            text = s.lstrip("#").strip()
            if text.startswith("文献"):
                in_refs = True; i += 1; continue
            nxt = "".join(l for l in lines[i + 1:i + 4])
            if "本実験の終了後に記述する" in nxt:  # まだ書いていない節は入れない
                i += 1
                while i < len(lines) and not lines[i].startswith("#"):
                    i += 1
                continue
            end_wide()
            heading(doc, min(level + shift, 4), text)
            i += 1; continue
        m = re.match(r"^!\[(.*?)\]\((.*?)\)", s)
        if m:
            flush(); end_wide()
            figure(doc, (base / m.group(2)).resolve(), m.group(1).split("　")[0])
            i += 1; continue
        if s.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i]); i += 1
            table(doc, rows, 247 if wide else TEXT_WIDTH_MM)
            continue
        m = re.match(r"^- (.*)$", s)
        if m:
            flush(); end_wide(); list_item(doc, m.group(1)); i += 1; continue
        m = re.match(r"^(\d+)\. (.*)$", s)
        if m:
            flush(); end_wide(); list_item(doc, m.group(2), m.group(1)); i += 1; continue
        buf.append(s)
        i += 1
    flush()
    end_wide()


def references(doc, refs):
    p = doc.add_paragraph(style="Heading 1")
    add_text(p, "参考文献", east=GOTHIC, west=ARIAL)
    for n, text in sorted((CITE_NO[n], t) for n, t in refs):
        p = doc.add_paragraph()
        pf(p, WD_ALIGN_PARAGRAPH.LEFT, char(-2), char(2))
        add_text(p, f"[{n}] {text}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    out = a.out if a.out.is_absolute() else HERE / a.out
    if out.exists():
        print(f"止めた：{out.name} は既にある（上書きしない）", file=sys.stderr)
        return 1

    number_citations(CHAPTERS + APPENDICES)
    doc = Document()
    setup_styles(doc)
    s0 = doc.sections[0]
    page_setup(s0)
    page_numbers(s0, None)
    title_page(doc)

    s1 = doc.add_section(WD_SECTION.NEW_PAGE)
    page_setup(s1)
    page_numbers(s1, "lowerRoman")
    abstract_page(doc)
    toc_page(doc)

    s2 = doc.add_section(WD_SECTION.NEW_PAGE)
    page_setup(s2)
    page_numbers(s2, "decimal")

    refs: list[tuple[int, str]] = []
    for name in CHAPTERS:
        path = DRAFT / name
        lines = path.read_text(encoding="utf-8").splitlines()
        if name.startswith("第5章_5.5"):
            # 5.5 は別ファイル。章の見出しは5.1〜5.4の草稿にあるので、節の見出しだけを立てて一段下げる
            heading(doc, 2, "5.5　分析の限界と結論を当てはめる範囲")
            lines = [l for l in lines if not l.startswith("# ")]
            render_md(doc, lines, path.parent, refs, shift=1)
        else:
            render_md(doc, lines, path.parent, refs)
    references(doc, refs)
    for name in APPENDICES:
        path = DRAFT / name
        render_md(doc, path.read_text(encoding="utf-8").splitlines(), path.parent, refs)

    # 本文の最初の章は節区切りで改ページ済みなので、重ねて改ページしない
    for p in doc.paragraphs:
        if p.style.name == "Heading 1":
            p.paragraph_format.page_break_before = False
            break

    # 本文の4つ目以降の節（横向きの表のページとその後）はページ番号を続ける
    for sec in doc.sections[3:]:
        sp = sec._sectPr
        olds = sp.findall(qn("w:pgNumType"))
        for old in olds:
            sp.remove(old)
        pg = OxmlElement("w:pgNumType")
        pg.set(qn("w:fmt"), "decimal")
        anchor = sp.find(qn("w:cols"))
        if anchor is not None:
            anchor.addprevious(pg)
        else:
            sp.append(pg)

    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(out)
    print(f"作成：{out.name}  文献{len(refs)}件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
