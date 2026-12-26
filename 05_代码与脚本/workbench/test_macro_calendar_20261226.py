# -*- coding: utf-8 -*-
"""宏观日程动态日历单测（2026-12-26）：官方解析、窗口过滤、零臆造降级。"""
import json
import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import macro_calendar as mc

PASS = 0


def check(cond, name, info=""):
    global PASS
    if not cond:
        raise AssertionError(f"FAIL {name} {info}")
    PASS += 1
    print(f"  ok  {name}")


FOMC_SAMPLE = '''
<div class="panel panel-default">
  <div class="panel-heading"><h4><a id="45694">2027 FOMC Meetings</a></h4></div>
  <div class="row fomc-meeting">
    <div class="fomc-meeting__month col-xs-5"><strong>January</strong></div>
    <div class="fomc-meeting__date col-xs-4">26-27</div>
  </div>
  <div class="fomc-meeting--shaded row fomc-meeting">
    <div class="fomc-meeting__month col-xs-5"><strong>March</strong></div>
    <div class="fomc-meeting__date col-xs-4">16-17*</div>
  </div>
</div>
'''

FRED_SAMPLE = '''
<table><tbody>
<tr class="odd"><td colspan="2"><span style="font-weight: bold;">Thursday December 31, 2026</span></td></tr>
<tr><td>7:30 am</td><td><a href="/release?rid=180">Unemployment Insurance Weekly Claims Report</a></td></tr>
<tr><td>N/A</td><td><a href="/release?rid=101">FOMC Press Release</a></td></tr>
<tr class="odd"><td colspan="2"><span style="font-weight: bold;">Friday January 1, 2027</span></td></tr>
<tr><td>8:30 am</td><td><a href="/release?rid=180">Unemployment Insurance Weekly Claims Report</a></td></tr>
</tbody></table>
'''


class _Resp:
    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


class _Sess:
    def __init__(self, mapping, fail=False):
        self.mapping = mapping
        self.fail = fail
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        if self.fail:
            raise RuntimeError("network down")
        return _Resp(self.mapping.get(url, ""))


print("[A] FOMC 官方页解析")
fomc = mc.parse_fomc_html(FOMC_SAMPLE)
check(len(fomc) == 2, "A1 解析出 2 次会议", str(fomc))
check(fomc[0]["date"] == "2027-01-27" and not fomc[0]["sep"],
      "A2 日期取决议日(末日)且无 SEP", str(fomc[0]))
check(fomc[1]["date"] == "2027-03-17" and fomc[1]["sep"] and "1/26-27" in fomc[0]["event"],
      "A3 SEP 标记与区间文案正确", str(fomc[1]))

print("[B] FRED 发布日历解析")
fred = mc.parse_fred_calendar_html(FRED_SAMPLE, "180", "初请失业金", "high")
check(len(fred) == 2, "B1 仅保留两条有明确时间的 rid=180 发布", str(fred))
check(fred[0]["date"] == "2026-12-31" and "7:30 am" in fred[0]["time_note"],
      "B2 日期与美中时间正确", str(fred[0]))
check(all(r["rid"] == "180" and r["impact"] == "high" for r in fred), "B3 rid/影响级别透传")

print("[C] 未来窗口过滤与去重")
today = date(2026, 12, 26)
raw = fomc + fred + [
    {"date": "2026-12-09", "event": "过期 FOMC", "impact": "high"},
    {"date": "2026-12-31", "event": "初请失业金", "impact": "high"},  # 重复
    {"date": "2027-02-10", "event": "超出30天窗口", "impact": "high"},
]
win = mc._window(raw, today, 30)
check(all(date.fromisoformat(e["date"]) >= today for e in win), "C1 无过期条目")
check(all(date.fromisoformat(e["date"]) <= date(2027, 1, 25) for e in win), "C2 无超窗条目")
check(len(win) == 2 and mc.validate_events(win, today) == [], "C3 重复去重且自检无告警", str(win))

print("[D] 人工核验条目与零臆造")
cfg = mc.load_config()
check("fred_rid_whitelist" in cfg and "180" in cfg["fred_rid_whitelist"], "D1 白名单外置配置可读")
unverified = mc._load_verified_events({"verified_events": [
    {"date": "2027-01-15", "event": "未核验 CPI"},
    {"date": "2027-01-15", "event": "已核验 CPI", "source_url": "https://example.org", "verified_at": "2026-12-26"},
]})
check(len(unverified) == 1 and unverified[0]["source"] == "manual_verified",
      "D2 缺 verified_at/source_url 条目被忽略")

print("[E] 官方源失败降级")
with tempfile.TemporaryDirectory() as td:
    cache = Path(td) / "cache.json"
    orig_path = mc._CONFIG_PATH
    cfg_fail = dict(cfg)
    cfg_fail["cache_path"] = str(cache)
    mc._CONFIG_PATH = Path(td) / "cfg.yaml"
    import yaml
    mc._CONFIG_PATH.write_text(yaml.safe_dump(cfg_fail, allow_unicode=True), encoding="utf-8")
    try:
        r1 = mc.fetch_macro_calendar(days=30, today=today, session=_Sess({}, fail=True))
        check(r1["status"] == "partial" and r1["hardcoded"] == [],
              "E1 无缓存时不臆造任何日程", str(r1["macro_meta"]["warnings"]))
        cache.write_text(json.dumps({
            "generated_at": "2026-12-26T10:00:00", "window": ["2026-12-26", "2027-01-25"],
            "sources_ok": ["fomc"], "warnings": [], "events": win,
        }, ensure_ascii=False), encoding="utf-8")
        r2 = mc.fetch_macro_calendar(days=30, today=today, session=_Sess({}, fail=True))
        check(r2["status"] == "stale_cache" and len(r2["hardcoded"]) == 2,
              "E2 失败时降级读缓存且过滤未来窗口", str(r2["status"]))
        check(any("缓存" in w for w in r2["macro_meta"]["warnings"]), "E3 缓存降级显式标注")
        sess = _Sess({"https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm": FOMC_SAMPLE,
                      "https://fred.stlouisfed.org/releases/calendar": FRED_SAMPLE})
        r3 = mc.fetch_macro_calendar(days=30, today=today, session=sess, use_cache=False)
        check(r3["status"] == "ok" and len(r3["hardcoded"]) == 2,
              "E4 官方源正常产出未来日程", str(r3["hardcoded"]))
    finally:
        mc._CONFIG_PATH = orig_path

print(f"\nALL PASS {PASS}/{PASS}")
