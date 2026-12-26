# -*- coding: utf-8 -*-
"""宏观日程动态日历：官方源自动滚动，零 LLM、零臆造。

背景（2026-12-26）
------------------
原 macro_market.py::fetch_event_calendar 硬编码 6 条 FOMC/CPI/NFP 日期，
最后一条止于 2026-12-09，已过期且每日触发「宏观日程过期」告警；
该板块既无未来日程，又靠人工季度续期，信息密度为零。

本模块改为从两个官方零 key 源实时解析未来日程：
  1. FOMC 官方会议日历（federalreserve.gov）—— 全年 8 次会议 + SEP 标记
  2. FRED 官方发布日历（fred.stlouisfed.org）—— 按 rid 精确查询高影响发布

约束：
  - 只展示未来 lookahead_days 天日程，过期条目自动过滤
  - BLS 官网 (CPI/NFP) 当前机房出口 403，不臆造日期，显式标注未纳入
  - 抓取失败降级读缓存并标陈旧；无缓存返回 partial + 告警，不编造
  - 仅作波动风险观察素材，不参与任何子分、不构成方向信号
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests
import yaml

LOG = logging.getLogger(__name__)
_BASE = Path(__file__).resolve().parent
_CONFIG_PATH = _BASE / "catalyst" / "macro_calendar.yaml"

_MONTHS = {
    m: i for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June", "July",
         "August", "September", "October", "November", "December"], 1)
}


def load_config() -> dict[str, Any]:
    with _CONFIG_PATH.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def parse_fomc_html(page: str) -> list[dict[str, Any]]:
    """解析 FOMC 官方会议日历页，返回每年所有例会。

    事件日期取会议**最后一天**（政策决议公布日），并在文案中保留完整区间。
    """
    out: list[dict[str, Any]] = []
    for block in re.split(r'<div class="panel panel-default">', page):
        m = re.search(r'<a id="\d+">(\d{4}) FOMC Meetings</a>', block)
        if not m:
            continue
        year = int(m.group(1))
        # 按 fomc-meeting 行起始切分，每段内单独取月份 / 日期，避免跨行错配 SEP 星号
        for row in re.split(r'<div class="[^"]*\bfomc-meeting\b[^"]*"[^>]*>', block)[1:]:
            head = row[:1500]
            mm = re.search(r'fomc-meeting__month[^>]*"><strong>(\w+)</strong>', head)
            dm = re.search(r'fomc-meeting__date[^>]*">\s*([\d\-]+)\s*(\*?)\s*<', head)
            if not mm or not dm or mm.group(1) not in _MONTHS:
                continue
            parts = dm.group(1).split("-")
            try:
                start = date(year, _MONTHS[mm.group(1)], int(parts[0]))
                end = date(year, _MONTHS[mm.group(1)], int(parts[-1]))
            except ValueError:
                continue
            sep = bool(dm.group(2))
            span = f"{start.month}/{start.day}-{end.day}"
            out.append({
                "date": end.isoformat(),
                "event": f"FOMC 议息会议（{span}）" + (" · 含 SEP" if sep else ""),
                "type": "macro",
                "category": "fomc",
                "impact": "high",
                "source": "federalreserve.gov",
                "time_note": "美东时间决议日 14:00 前后",
                "sep": sep,
            })
    return out


def parse_fred_calendar_html(page: str, rid: str, label: str, impact: str) -> list[dict[str, Any]]:
    """解析 FRED 单 rid 发布日历页。

    页面结构：日期行 <span>Weekday Month DD, YYYY</span>，后续行含时间与
    <a href="/release?rid=NNN">Release Name</a>。FRED 标注时间为 US Central Time。
    """
    out: list[dict[str, Any]] = []
    cur: str | None = None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        dm = re.search(r"<span[^>]*>\w+\s+([A-Z][a-z]+)\s+(\d{1,2}),\s+(\d{4})</span>", tr)
        if dm and dm.group(1) in _MONTHS:
            try:
                cur = date(int(dm.group(3)), _MONTHS[dm.group(1)], int(dm.group(2))).isoformat()
            except ValueError:
                cur = None
            continue
        rm = re.search(r'<a href="/release\?rid=(\d+)">([^<]+)</a>', tr)
        if not rm or not cur or rm.group(1) != rid:
            continue
        tm = re.search(r"<td[^>]*>\s*([\d:]+\s*[ap]m|N/A)\s*</td>", tr, re.I)
        time_str = tm.group(1).strip() if tm else ""
        if not time_str or time_str.upper() == "N/A":
            continue  # 无明确发布时间的占位行不纳入
        out.append({
            "date": cur,
            "event": label,
            "type": "macro",
            "category": "fred",
            "impact": impact,
            "source": "fred.stlouisfed.org",
            "rid": rid,
            "fred_name": _html.unescape(rm.group(2)).strip(),
            "time_note": f"{time_str} 美中时间",
        })
    return out


def _load_verified_events(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """仅接受同时具备 source_url 与 verified_at 的人工核验条目。"""
    out = []
    for ev in cfg.get("verified_events") or []:
        if not ev.get("source_url") or not ev.get("verified_at"):
            LOG.warning("macro_calendar: 忽略未核验条目（缺 source_url/verified_at）: %s", ev.get("event"))
            continue
        try:
            date.fromisoformat(str(ev["date"])[:10])
            date.fromisoformat(str(ev["verified_at"])[:10])
        except (ValueError, TypeError, KeyError):
            LOG.warning("macro_calendar: 忽略日期非法条目: %s", ev)
            continue
        item = dict(ev)
        item.update({
            "type": "macro", "category": "verified", "impact": ev.get("impact", "high"),
            "source": "manual_verified", "time_note": "人工对照官方日历核验",
        })
        out.append(item)
    return out


def _window(events: list[dict[str, Any]], start: date, days: int) -> list[dict[str, Any]]:
    end = start + timedelta(days=days)
    kept = []
    for ev in events:
        try:
            d = date.fromisoformat(str(ev["date"])[:10])
        except (ValueError, TypeError):
            continue
        if start <= d <= end:
            kept.append(ev)
    kept.sort(key=lambda x: (str(x["date"]), {"high": 0, "medium": 1, "low": 2}.get(x.get("impact"), 3), x["event"]))
    seen = set()
    dedup = []
    for ev in kept:
        key = (ev["date"], ev["event"])
        if key not in seen:
            seen.add(key)
            dedup.append(ev)
    return dedup


def fetch_macro_calendar(
    *,
    days: int | None = None,
    use_cache: bool = True,
    today: date | None = None,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    """抓取官方宏观日程；失败降级缓存，绝不臆造日期。

    返回 {status, hardcoded, macro_meta, generated_at}。
    `hardcoded` 键名仅为兼容下游既有消费方，内容实为动态核验日程。
    """
    cfg = load_config()
    days = int(days if days is not None else cfg.get("lookahead_days", 30))
    today = today or date.today()
    end = today + timedelta(days=days)
    timeout = float(cfg.get("timeout", 12))
    sess = session or requests

    warnings: list[str] = []
    bls = cfg.get("sources", {}).get("bls", {})
    if bls.get("status") == "blocked":
        warnings.append("BLS 官网(CPI/NFP)当前不可达，未列相关日期，不臆造")

    raw: list[dict[str, Any]] = []
    sources_ok: list[str] = []
    vs, ve = today.isoformat(), end.isoformat()
    fomc_url = cfg.get("sources", {}).get("fomc", {}).get("url", "")
    fred_url = cfg.get("sources", {}).get("fred", {}).get("url", "")

    if fomc_url:
        try:
            r = sess.get(fomc_url, timeout=timeout)
            r.raise_for_status()
            raw.extend(parse_fomc_html(r.text))
            sources_ok.append("fomc")
        except Exception as e:
            warnings.append(f"FOMC 官方日历抓取失败: {type(e).__name__}")
            LOG.warning("macro_calendar FOMC fetch failed: %s", e)

    if fred_url:
        ok_rids = 0
        total_rids = len(cfg.get("fred_rid_whitelist") or {})
        for rid, meta in (cfg.get("fred_rid_whitelist") or {}).items():
            try:
                r = sess.get(fred_url, params={"vs": vs, "ve": ve, "rid": rid, "ptic": 100}, timeout=timeout)
                r.raise_for_status()
                raw.extend(parse_fred_calendar_html(r.text, rid, meta["label"], meta.get("impact", "medium")))
                ok_rids += 1
            except Exception as e:
                warnings.append(f"FRED rid={rid} 抓取失败: {type(e).__name__}")
                LOG.warning("macro_calendar FRED rid=%s failed: %s", rid, e)
        if ok_rids:
            sources_ok.append(f"fred({ok_rids}/{total_rids})")

    raw.extend(_load_verified_events(cfg))
    events = _window(raw, today, days)

    cache_path = _BASE / cfg.get("cache_path", "output/macro_calendar_cache.json")
    payload: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "window": [today.isoformat(), end.isoformat()],
        "sources_ok": sources_ok,
        "warnings": warnings,
        "events": events,
    }
    now_s = datetime.now()
    if events and sources_ok:
        payload["status"] = "ok"
        if use_cache:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as e:
                LOG.warning("macro_calendar cache write failed: %s", e)
        return {"status": "ok", "hardcoded": events, "macro_meta": payload, "generated_at": payload["generated_at"]}

    # 降级：读缓存，但只保留仍在未来窗口内的条目，并标注陈旧
    if use_cache and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_events = _window(cached.get("events") or [], today, days)
            stale_days = (now_s - datetime.fromisoformat(cached["generated_at"])).days if cached.get("generated_at") else None
            stale_warn = f"官方源拉取失败，降级使用缓存（生成于 {cached.get('generated_at')}，陈旧 {stale_days} 天）"
            payload.update({
                "status": "stale_cache",
                "warnings": list(dict.fromkeys(warnings + [stale_warn])),
                "stale_days": stale_days,
                "events": cached_events,
            })
            LOG.warning("macro_calendar degraded: %s", stale_warn)
            return {"status": "stale_cache", "hardcoded": cached_events, "macro_meta": payload, "generated_at": cached.get("generated_at")}
        except (OSError, ValueError, KeyError) as e:
            warnings.append(f"缓存读取失败: {type(e).__name__}")

    warnings.append("官方源与缓存均不可用，未来宏观日程为空（不臆造）")
    payload.update({"status": "partial", "events": [], "warnings": warnings})
    return {"status": "partial", "hardcoded": [], "macro_meta": payload, "generated_at": payload["generated_at"]}


def validate_events(events: list[dict[str, Any]], today: date | None = None) -> list[str]:
    """日历条目自检：日期可解析、无重复、不早于今天。"""
    today = today or date.today()
    warn: list[str] = []
    seen: set[tuple[str, str]] = set()
    for ev in events:
        d = str(ev.get("date") or "")
        name = str(ev.get("event") or "?")
        try:
            dd = date.fromisoformat(d[:10])
        except ValueError:
            warn.append(f"日期不可解析: {name} ({d})")
            continue
        if dd < today:
            warn.append(f"过期日程未过滤: {name} ({d})")
        if dd == today:
            warn.append(f"含当日日程，请对照官方日历复核: {name}")
        key = (d[:10], name)
        if key in seen:
            warn.append(f"重复日程: {name} ({d[:10]})")
        seen.add(key)
    return warn
