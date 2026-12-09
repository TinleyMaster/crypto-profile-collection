"""测试全局隔离：绝不让单元测试打真实行情接口。

2026-12-09 接入 market_price 后，build_portfolios 在 paper 模式下会取公开行情价。
测试若走真实网络，结果依赖外网可达性与当时价格 —— 会变成随机失败。
这里统一关闭，需要测实时价行为的用例自行 monkeypatch。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 必须在 import market_price 之前设置（enabled() 首次读取后缓存在模块级）
os.environ["CT_LIVE_PRICE"] = "0"
