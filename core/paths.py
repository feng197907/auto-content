"""全项目唯一的路径基准。

模块迁移到 core/ 与 publishers/ 后，``Path(__file__).parent`` 不再指向项目
根目录；所有数据文件（data/*.json、data/covers 等）必须统一从这里取，
否则会写成 core/data/ 之类的错目录。
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
OUTPUT_DIR = ROOT / "output"
TEMPLATES_DIR = ROOT / "templates"
