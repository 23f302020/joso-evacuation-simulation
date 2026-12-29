"""目次のページ番号と本文の見出しの位置を、Wordから出したPDFで照らし合わせる（点検表 D4）。
使い方: uv run --no-project --with pypdfium2 python -X utf8 check_toc.py <PDF>"""
import re, sys
import pypdfium2 as P
d = P.PdfDocument(sys.argv[1]); n = lambda s: re.sub(r"\s", "", s); T = [d[i].get_textpage().get_text_range() for i in range(len(d))]
k = next(i for i, t in enumerate(T) if n(t).lstrip("ivx0123456789").startswith("目次")); rows = []
body = next(i for i in range(k + 1, len(T)) if re.match(r"第1章", n(T[i]).lstrip("0123456789")) and "..." not in T[i] and "…" not in T[i])
for t in T[k:body]:
    for l in t.split("\r\n"):
        m = re.match(r"^(.*?)[\s.…．·]*?(\d+)$", l.strip())
        if m and len(m[1]) > 2: rows.append((n(m[1]).strip(".…．·"), int(m[2])))
bad = [(h, p) for h, p in rows if h not in n(T[body + p - 1])]
print("目次の行", len(rows), "／本文の開始", body + 1, "枚目／合わない行", len(bad), bad)
