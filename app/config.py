"""运行配置。

所有金额约定：
- 净值（申购净值 / 期末净值 / 退出净值）一律是「费前、每份、整数分」，
  即整数个 0.01 元/份，例如 100 表示 1.00 元/份，105 表示 1.05 元/份。
- 费额与损益用 fractions.Fraction 精确计算，单位仍为「分」，
  JSON 中以 {"numerator": p, "denominator": q} 表达，避免浮点误差。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# SQLite 数据库路径：容器内由 Docker Compose 注入 /data/ledger.db（命名卷）；
# 本地自测可用 LEDGER_DB 指向临时文件。
DB_PATH: str = os.environ.get("LEDGER_DB", str(PROJECT_ROOT / "data" / "ledger.db"))

# 业绩报酬比例：净值超过高水位部分的 20% = 1/5。
PERFORMANCE_FEE_RATE_NUM = 1
PERFORMANCE_FEE_RATE_DEN = 5

API_TITLE = "分批申赎回测台账（高水位 20% 业绩费）"
API_VERSION = "1.0.0"
