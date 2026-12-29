#!/usr/bin/env python3
"""调度入口 · CCKLINE-DEPTH-20261229 墙位/清算簇触及后价格反应结算。"""
from __future__ import annotations

import sys
from pathlib import Path

_BIN = Path(__file__).resolve().parent
for _cand in (_BIN.parent.parent / "workbench", _BIN.parent.parent, Path("/app")):
    if (_cand / "depth" / "__init__.py").is_file():
        _WORKBENCH = _cand
        break
else:
    _WORKBENCH = _BIN.parent.parent / "workbench"
if str(_WORKBENCH) not in sys.path:
    sys.path.insert(0, str(_WORKBENCH))

from depth.outcome import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
