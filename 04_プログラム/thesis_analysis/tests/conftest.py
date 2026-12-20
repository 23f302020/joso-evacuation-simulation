import sys
from pathlib import Path

# 04_プログラム を import の起点にする（thesis_analysis をパッケージとして読む）
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
