"""运行配置。

数据库路径可用环境变量 ``DB_PATH`` 覆盖；Docker Compose 中指向卷挂载
``/data/quality.db``，本地自测默认使用仓库内 ``data/quality.db``。
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

API_PREFIX = "/api/v1"

# 每张工单最多 12 条日志记录（返工 / 复检合格 / 放行）。
MAX_EVENTS_PER_ORDER = 12

# 每单整批换报最多 6 条经核实的事件先后关系。
MAX_SUPPLEMENT_RELATIONS = 6

MONTH_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


def default_db_path() -> str:
    return os.environ.get("DB_PATH", str(DATA_DIR / "quality.db"))
