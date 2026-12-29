#!/usr/bin/env python3
"""调度入口 · CCKLINE-DEPTH-20261229 免费公开盘口/清算采集。

容器内 /app/scripts/bin/collect_depth_snapshot.py → /app/workbench/depth/collector.py
本地    05_代码与脚本/scripts/bin/... → 05_代码与脚本/workbench/depth/collector.py
"""
from __future__ import annotations

import sys
from pathlib import Path

_BIN = Path(__file__).resolve().parent
_WORKBENCH = _BIN.parent.parent / "workbench"
if str(_WORKBENCH) not in sys.path:
    sys.path.insert(0, str(_WORKBENCH))

from depth.collector import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
