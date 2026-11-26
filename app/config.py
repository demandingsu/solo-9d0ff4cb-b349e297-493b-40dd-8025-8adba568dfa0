"""应用配置。"""
from __future__ import annotations

import os
from pathlib import Path

# 每边格数上限
MAX_SIDE = 512
# 支持的色版（顺序即固定编号）
COLORS = ("red", "black")
COLOR_LABELS = {"red": "红版", "black": "黑版"}

# SQLite 数据库路径，可用环境变量覆盖（测试用）
DB_PATH = Path(os.environ.get("SCREENSHOP_DB", "/data/screenshop.db"))

# 仅用于并发/交错改稿实测的诊断开关：整稿（非单格增量）重算前额外等待的毫秒数。
# 默认 0，生产与测试均不受影响；需要在真实 HTTP 服务里放大重算窗口时设置。
FULL_RECOMPUTE_DELAY_MS = int(
    os.environ.get("SCREENSHOP_FULL_RECOMPUTE_DELAY_MS", "0")
)
