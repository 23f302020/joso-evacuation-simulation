"""run ディレクトリを読み取り専用で扱うための小さな道具。

- 読込みは常に 'rb'（バイナリ読取り）で開く。書込みモードの open はこのパッケージから run に向けない。
- 出力先が run ディレクトリ（またはその親の runs フォルダ）の中なら止める。
"""
from __future__ import annotations

import gzip
import io
import json
from pathlib import Path


def open_text(path: Path):
    """読み取り専用でテキストとして開く（.gz は展開して読む）。"""
    path = Path(path)
    raw = open(path, 'rb')  # 読取りのみ
    if path.suffix == '.gz':
        return io.TextIOWrapper(gzip.GzipFile(fileobj=raw, mode='rb'), encoding='utf-8', newline='')
    return io.TextIOWrapper(raw, encoding='utf-8', newline='')


def read_json(path: Path):
    with open_text(path) as stream:
        return json.load(stream)


def ensure_outside(out_dir: Path, run_dirs) -> Path:
    """出力先が、どの run ディレクトリとその親（runs フォルダ）の中にも無いことを確かめる。"""
    out = Path(out_dir).resolve()
    for run in run_dirs:
        run = Path(run).resolve()
        for guarded in (run, run.parent):
            if out == guarded or guarded in out.parents:
                raise ValueError(f'出力先が run の中（またはその runs フォルダの中）です: {out} / {guarded}')
    return out
