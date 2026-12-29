/* CCKLINE-DEPTH-20261229 · 盘口深度墙 + 清算双轨 + K 线叠加墙位
 * 口径：Canvas 固定浅色 + cckline.online · UTC 水印（与 P2.renderPng 一致）；
 *       三轨分开展示，绝不合并成确定支撑/清算线；失败态沿用 P2 R4 看门狗。
 */
(function () {
  'use strict';
  var API = '/api/depth/overview';
  var _data = null;
  var _loading = false;
  var FONT = '-apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif';
  var BID_COLORS = ['#ef4444', '#f87171', '#dc2626', '#fb7185'];
  var ASK_COLORS = ['#22c55e', '#4ade80', '#16a34a', '#86efac'];

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }
  function fmtUsd(v) {
    if (v == null || !isFinite(Number(v))) return '—';
    v = Number(v);
    if (Math.abs(v) >= 1e9) return '$' + (v / 1e9).toFixed(2) + 'B';
    if (Math.abs(v) >= 1e6) return '$' + (v / 1e6).toFixed(2) + 'M';
    if (Math.abs(v) >= 1e3) return '$' + (v / 1e3).toFixed(1) + 'K';
    return '$' + v.toFixed(0);
  }
  function fmtPx(v) {
    return v == null || !isFinite(Number(v)) ? '—' : Number(v).toLocaleString('en-US', { maximumFractionDigits: 2 });
  }
  function stamp() {
    return window.P2 && P2.utcStamp ? P2.utcStamp() : new Date().toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
  }
  function fmtUtc(iso) {
    if (!iso) return '—';
    return String(iso).replace('T', ' ').slice(0, 16) + ' UTC';
  }
  // PNG 水印用数据时间，禁止用页面加载时间冒充数据更新时间
  function dataStamp(d) { return fmtUtc(d && d.data_as_of); }

  // 与 P2.renderPng 完全一致的浅色底 / 边框 / 水印 / 口径注脚
  function frame(ctx, title, footnote, dataTime) {
    var W = ctx.canvas.width, H = ctx.canvas.height, PAD = 44;
    ctx.fillStyle = '#f8fafc'; ctx.fillRect(0, 0, W, H);
    ctx.strokeStyle = '#cbd5e1'; ctx.lineWidth = 1; ctx.strokeRect(18, 18, W - 36, H - 36);
    ctx.fillStyle = '#0f172a'; ctx.font = '700 17px ' + FONT;
    ctx.fillText(title, PAD, 44);
    var footY = H - 72;
    ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(PAD, footY - 12); ctx.lineTo(W - PAD, footY - 12); ctx.stroke();
    ctx.fillStyle = '#64748b'; ctx.font = '10px ' + FONT;
    var lines = String(footnote || '').split('\n').slice(0, 2);
    lines.forEach(function (ln, i) { ctx.fillText(ln.slice(0, 165), PAD, footY + 4 + i * 14); });
    ctx.fillStyle = '#94a3b8'; ctx.font = '700 12px ' + FONT; ctx.textAlign = 'right';
    ctx.fillText('cckline.online · 数据 ' + (dataTime || '—') + ' · 导出 ' + stamp(), W - PAD, H - 22);
    ctx.textAlign = 'left';
    // y0 抬高到 92，给「中间价」与「买/卖挂单」两行标签留出垂直间距，防左上文字重叠
    return { x0: PAD, y0: 92, x1: W - PAD, y1: footY - 24, W: W, H: H };
  }

  function drawWall(d) {
    var ctx = document.getElementById('depth-wall-canvas').getContext('2d');
    var bandDesc = (d.wall.sources || []).filter(function (s) { return s.ok && s.band_pct != null; })
      .map(function (s) { return s.exchange + ' ' + s.levels + '档/±' + s.band_pct + '%'; }).join(' · ');
    var box = frame(ctx, 'BTCUSDT 盘口深度墙 · 分所挂单 USD（$25 桶 / ±2%）',
      '口径：静态挂单观测，可撤单，非确定支撑/阻力 · 来源：' + d.wall.coverage
      + '\n各所实际带宽 ' + (bandDesc || '—')
      + ' · 档位不同非同口径全深度对比，OKX 已按 0.01BTC/张换算',
      dataStamp(d));
    var buckets = d.wall.buckets || [], mid = d.mid_px || 0;
    if (!buckets.length || !mid) { ctx.fillStyle = '#64748b'; ctx.font = '13px ' + FONT; ctx.fillText('无盘口数据（缺测不写 0）', box.x0, box.y0 + 30); return; }
    var lo = mid * 0.98, hi = mid * 1.02;
    var maxUsd = 1;
    buckets.forEach(function (b) { maxUsd = Math.max(maxUsd, b.bid_total || 0, b.ask_total || 0); });
    var half = (box.x1 - box.x0) / 2 - 18;
    var cx = (box.x0 + box.x1) / 2;
    var scale = half * 0.92 / maxUsd;
    var yOf = function (p) { return box.y0 + (hi - p) / (hi - lo) * (box.y1 - box.y0); };
    var bh = Math.max(3, Math.min(14, (box.y1 - box.y0) / Math.max(12, buckets.length) - 2));

    // 价格刻度
    ctx.font = '11px ' + FONT; ctx.textAlign = 'left';
    for (var k = 0; k <= 4; k++) {
      var p = lo + (hi - lo) * k / 4, y = yOf(p);
      ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(box.x0, y); ctx.lineTo(box.x1, y); ctx.stroke();
      ctx.fillStyle = '#64748b'; ctx.fillText(fmtPx(p), box.x0 + 4, y - 3);
    }
    ctx.strokeStyle = '#94a3b8'; ctx.setLineDash([4, 3]);
    ctx.beginPath(); ctx.moveTo(cx, box.y0); ctx.lineTo(cx, box.y1); ctx.stroke(); ctx.setLineDash([]);
    ctx.fillStyle = '#475569'; ctx.textAlign = 'center';
    ctx.fillText('中间价 ' + fmtPx(mid), cx, box.y0 - 30);

    // 每桶买卖分所堆叠（bid 向左红系，ask 向右绿系）
    buckets.forEach(function (b) {
      var y = yOf(b.price);
      var exB = Object.keys(b.bids || {}), exA = Object.keys(b.asks || {});
      var xB = cx;
      exB.forEach(function (ex, i) {
        var w = (b.bids[ex] || 0) * scale;
        ctx.fillStyle = BID_COLORS[i % BID_COLORS.length];
        ctx.fillRect(xB - w, y - bh / 2, w, bh);
        xB -= w;
      });
      var xA = cx;
      exA.forEach(function (ex, i) {
        var w = (b.asks[ex] || 0) * scale;
        ctx.fillStyle = ASK_COLORS[i % ASK_COLORS.length];
        ctx.fillRect(xA, y - bh / 2, w, bh);
        xA += w;
      });
    });
    ctx.textAlign = 'left';
    ctx.fillStyle = '#ef4444'; ctx.font = '700 12px ' + FONT; ctx.fillText('← 买盘挂单（bid）', box.x0 + 4, box.y0 - 8);
    ctx.fillStyle = '#22c55e'; ctx.textAlign = 'right'; ctx.fillText('卖盘挂单（ask）→', box.x1 - 4, box.y0 - 8);
    ctx.textAlign = 'left';
  }

  function drawPanelBars(ctx, box, x0, x1, title, subtitle, clusters, colorFn) {
    var maxV = 1;
    (clusters || []).forEach(function (c) { maxV = Math.max(maxV, c.notional_usd || 0); });
    ctx.fillStyle = '#0f172a'; ctx.font = '700 13px ' + FONT;
    ctx.fillText(title, x0, box.y0 - 4);
    ctx.fillStyle = '#64748b'; ctx.font = '11px ' + FONT;
    ctx.fillText(subtitle, x0, box.y0 + 12);
    var top = box.y0 + 22, bot = box.y1 - 20, bw = Math.max(3, (x1 - x0) / Math.max(8, clusters.length) * 0.72);
    ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(x0, bot); ctx.lineTo(x1, bot); ctx.stroke();
    (clusters || []).forEach(function (c, i) {
      var h = (c.notional_usd || 0) / maxV * (bot - top - 8);
      var x = x0 + (i + 0.5) * (x1 - x0) / Math.max(1, clusters.length) - bw / 2;
      ctx.fillStyle = colorFn(c);
      ctx.fillRect(x, bot - h, bw, h);
      if (i % Math.max(1, Math.ceil(clusters.length / 5)) === 0) {
        ctx.fillStyle = '#64748b'; ctx.font = '10px ' + FONT; ctx.textAlign = 'center';
        ctx.fillText(fmtPx(c.price), x + bw / 2, bot + 14);
        ctx.textAlign = 'left';
      }
    });
  }

  function drawLiqClusters(d) {
    var ctx = document.getElementById('liq-cluster-canvas').getContext('2d');
    var box = frame(ctx, '清算价位簇 · 仓位推算与已发生强平双轨并列（±' + (d.hl_position.display_band_pct || 15) + '%）',
      '左轨：仓位推算·账户级组合清算等效价（仅HL） · 右轨：已发生强平·事后观测（OKX） · 严禁合并为清算线',
      dataStamp(d));
    var hl = d.hl_position, okx = d.okx_filled;
    var midX = (box.x0 + box.x1) / 2;
    ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(midX - 10, box.y0); ctx.lineTo(midX - 10, box.y1); ctx.stroke();
    drawPanelBars(ctx, box, box.x0 + 4, midX - 22,
      '轨道 A · 仓位推算（Hyperliquid ' + hl.cluster_usd + '$ 簇）',
      '名义覆盖 ' + hl.coverage_pct + '% of HL BTC OI · 窗口外 ' + hl.outside_band + ' 个等效价未绘制',
      hl.clusters, function (c) { return c.side === 'long_liq' ? '#f59e0b' : '#fb923c'; });
    drawPanelBars(ctx, box, midX + 12, box.x1 - 4,
      '轨道 B · 已发生强平（OKX ' + okx.bucket_usd + '$ 簇）',
      '近 24h ' + okx.count_24h + ' 笔 / ' + fmtUsd(okx.notional_usd_24h) + ' · 事后观测，窗口外 ' + okx.outside_band + ' 笔',
      okx.clusters, function (c) { return c.pos_side === 'long' ? '#a855f7' : '#c084fc'; });
  }

  function drawKlineWall(d) {
    var ctx = document.getElementById('kline-wall-canvas').getContext('2d');
    var box = frame(ctx, 'BTCUSDT 1h K 线叠加墙位（近 48h · 静态快照叠加）',
      '红涨绿跌 · 来源：' + d.wall.coverage + ' / Hyperliquid 仓位等效价'
      + '\n仅叠加中间价 ±6% 内墙位与 HL 等效价，完整 ±15% 见簇图 · 非未来支撑或必到价',
      dataStamp(d));
    var kl = d.klines || [], buckets = d.wall.buckets || [], hl = d.hl_position || {};
    if (!kl.length) { ctx.fillStyle = '#64748b'; ctx.font = '13px ' + FONT; ctx.fillText('无 K 线数据', box.x0, box.y0 + 30); return; }
    var minP = Infinity, maxP = -Infinity;
    kl.forEach(function (k) { minP = Math.min(minP, k.l); maxP = Math.max(maxP, k.h); });
    var bands = [];
    buckets.slice().sort(function (a, b) { return b.bid_total - a.bid_total; }).slice(0, 3).forEach(function (b) { bands.push({ p: b.price, type: 'bid', v: b.bid_total }); });
    buckets.slice().sort(function (a, b) { return b.ask_total - a.ask_total; }).slice(0, 3).forEach(function (b) { bands.push({ p: b.price, type: 'ask', v: b.ask_total }); });
    // 只叠加中间价 ±6% 内的 HL 等效价，避免远端 cross 组合等效价压扁 K 线（完整 ±15% 见双轨簇图）
    (hl.clusters || [])
      .filter(function (c) { return Math.abs(c.price - (d.mid_px || 0)) <= (d.mid_px || 0) * 0.06; })
      .sort(function (a, b) { return b.notional_usd - a.notional_usd; })
      .slice(0, 3)
      .forEach(function (c) { bands.push({ p: c.price, type: 'hl', v: c.notional_usd }); });
    bands.forEach(function (b) { minP = Math.min(minP, b.p * 0.998); maxP = Math.max(maxP, b.p * 1.002); });
    var pad = (maxP - minP) * 0.06; minP -= pad; maxP += pad;
    var x0 = box.x0 + 54, x1 = box.x1 - 4, y0 = box.y0 + 8, y1 = box.y1 - 16;
    var yOf = function (p) { return y0 + (maxP - p) / (maxP - minP) * (y1 - y0); };
    var step = (x1 - x0) / kl.length;
    ctx.font = '10px ' + FONT;
    for (var k = 0; k <= 4; k++) {
      var p = minP + (maxP - minP) * k / 4, y = yOf(p);
      ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke();
      ctx.fillStyle = '#64748b'; ctx.textAlign = 'right'; ctx.fillText(fmtPx(p), x0 - 6, y + 3);
    }
    // 水平带叠加（画在 K 线后、文字前，半透明）
    bands.forEach(function (b) {
      var y = yOf(b.p);
      if (y < y0 || y > y1) return;
      ctx.strokeStyle = b.type === 'bid' ? 'rgba(239,68,68,.75)' : (b.type === 'ask' ? 'rgba(34,197,94,.75)' : 'rgba(245,158,11,.85)');
      ctx.setLineDash(b.type === 'hl' ? [3, 3] : [6, 3]); ctx.lineWidth = b.type === 'hl' ? 1.5 : 1;
      ctx.beginPath(); ctx.moveTo(x0, y); ctx.lineTo(x1, y); ctx.stroke(); ctx.setLineDash([]); ctx.lineWidth = 1;
      ctx.fillStyle = ctx.strokeStyle; ctx.textAlign = 'left';
      ctx.fillText((b.type === 'bid' ? '买墙 ' : b.type === 'ask' ? '卖墙 ' : 'HL等效 ') + fmtPx(b.p), x0 + 4, y - 3);
    });
    // K 线蜡烛（中国习惯：涨红跌绿）
    kl.forEach(function (k, i) {
      var x = x0 + i * step + step / 2;
      var up = k.c >= k.o;
      ctx.strokeStyle = ctx.fillStyle = up ? '#ef4444' : '#22c55e';
      ctx.beginPath(); ctx.moveTo(x, yOf(k.h)); ctx.lineTo(x, yOf(k.l)); ctx.stroke();
      var top = yOf(Math.max(k.o, k.c)), bot = yOf(Math.min(k.o, k.c));
      ctx.fillRect(x - Math.max(1.2, step * 0.28), top, Math.max(2.4, step * 0.56), Math.max(1.4, bot - top));
    });
    ctx.textAlign = 'left';
  }

  function render(d) {
    _data = d;
    var P2 = window.P2;
    var put = function (id, m) {
      var el = document.getElementById(id);
      if (!el) return;
      el.innerHTML = P2 && P2.metricBadgeHtml ? P2.metricBadgeHtml(m) : (m ? esc(fmtUsd(m.value)) : '无数据');
    };
    put('metric-wall', d.wall && d.wall.metric);
    put('metric-hl', d.hl_position && d.hl_position.metric);
    put('metric-okx', d.okx_filled && d.okx_filled.metric);
    var status = document.getElementById('depth-overview');
    if (status) status.innerHTML = '<span class="muted">✅ 已加载 · 数据时间：' + esc(fmtUtc(d.data_as_of)) +
      ' · 页面加载：' + esc(stamp()) +
      ' · 统一陈旧阈值：超过 ' + esc(d.stale_threshold_min == null ? '45' : d.stale_threshold_min) + ' 分钟' +
      ' · 缓存 30s · 三轨分开展示，缺所按覆盖率降级，不补 0</span>';
    var disc = document.getElementById('depth-disclaimer');
    if (disc) disc.textContent = d.disclaimer || '';

    drawWall(d); drawLiqClusters(d); drawKlineWall(d);

    var src = (d.wall && d.wall.sources) || [];
    var legend = document.getElementById('wall-sources-legend');
    if (legend) legend.innerHTML = src.map(function (s) {
      return '<span><i style="background:' + (s.ok ? '#3b82f6' : '#ef4444') + '"></i>' +
        esc(s.exchange) + ' · ' + (s.levels == null ? '档位缺失' : s.levels + '档') +
        (s.band_pct != null ? '/±' + s.band_pct + '%' : '') +
        ' · ' + s.buckets + '桶 · ' + esc(fmtUsd(s.usd_total)) + '</span>';
    }).join('') + '<span class="muted">⚠ 各所档位上限/实际带宽不同，总量非同口径全深度对比；OKX 已按 0.01BTC/张换算</span>';
    var tb = document.getElementById('depth-sources-table');
    if (tb) tb.innerHTML = '<thead><tr><th>交易所</th><th>类型</th><th>档位</th><th>实际带宽</th><th>最优买价</th>' +
      '<th>最优卖价</th><th>价差(bps)</th><th>桶数</th><th>挂单USD</th><th>延迟(ms)</th><th>状态</th></tr></thead><tbody>' +
      (src.length ? src.map(function (s) {
        return '<tr><td>' + esc(s.exchange) + '</td><td>' + esc(s.market_type) + '</td><td>' +
          (s.levels == null ? '—' : s.levels) + '</td><td>' +
          (s.band_pct == null ? '—' : '±' + s.band_pct + '%') + '</td><td>' + fmtPx(s.best_bid) + '</td><td>' +
          fmtPx(s.best_ask) + '</td><td>' + (s.spread_bps == null ? '—' : Number(s.spread_bps).toFixed(2)) +
          '</td><td>' + s.buckets + '</td><td>' + esc(fmtUsd(s.usd_total)) + '</td><td>' +
          (s.latency_ms == null ? '—' : s.latency_ms) + '</td><td><span class="pill ' +
          (s.ok ? 'ok' : 'fail') + '">' + (s.ok ? '覆盖' : '降级') + '</span>' +
          (s.error ? ' ' + esc(s.error.slice(0, 60)) : '') + '</td></tr>';
      }).join('') : '<tr><td colspan="11" class="muted">无盘口源（缺测不写 0）</td></tr>') + '</tbody>';

    var oc = document.getElementById('depth-outcome');
    if (oc) {
      oc.innerHTML = d.outcome && d.outcome.total > 0
        ? '观测点 ' + d.outcome.total + ' 个 · 已结算 ' + d.outcome.resolved + ' 个 · 触及后均值：1h ' +
          (d.outcome.avg_ret_1h == null ? '—' : d.outcome.avg_ret_1h + '%') + ' / 4h ' +
          (d.outcome.avg_ret_4h == null ? '—' : d.outcome.avg_ret_4h + '%') + ' / 24h ' +
          (d.outcome.avg_ret_24h == null ? '—' : d.outcome.avg_ret_24h + '%') +
          ' · ' + esc(d.outcome.caliber)
        : '暂无已结算观测（仅统计窗口已走完的记录；缺测不写 0）';
    }
  }

  window.loadDepthOverview = function (force) {
    if (_loading && !force) return;
    _loading = true;
    var ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    var timer = ctrl ? setTimeout(function () { ctrl.abort(); }, 18000) : null;
    return fetch(API + (force ? '?refresh=1' : ''), ctrl ? { signal: ctrl.signal } : {})
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(function (d) {
        if (timer) clearTimeout(timer); _loading = false;
        if (!d || !d.ok) throw new Error((d && d.error) || '无可用数据');
        if (window.P2 && P2.markOk) P2.markOk(API);
        render(d);
      })
      .catch(function (e) {
        if (timer) clearTimeout(timer); _loading = false;
        if (window.P2 && P2.renderSectionFailure) {
          P2.renderSectionFailure(API, (e && e.message) || '网络异常', 'window.loadDepthOverview(true)');
        }
      });
  };

  window.downloadDepthPng = function (which) {
    var ids = { wall: 'depth-wall-canvas', liq: 'liq-cluster-canvas', kline: 'kline-wall-canvas' };
    var el = document.getElementById(ids[which]);
    if (!el || !window.P2 || !P2.downloadPng) return;
    P2.downloadPng(el.toDataURL('image/png'), 'cckline-depth-' + which + '-' + new Date().toISOString().slice(0, 10) + '.png');
  };

  function exportSummaryCard() {
    if (!_data || !window.P2 || !P2.renderPng) return;
    var d = _data, m = function (x) {
      return x ? ['来源：' + x.source, '更新：' + (x.as_of || '—'), '覆盖率：' + x.coverage, '口径：' + x.caliber] : [];
    };
    var url = P2.renderPng({
      title: 'BTC 盘口深度 + 清算双轨 · 口径卡',
      subtitle: '中间价 ' + fmtPx(d.mid_px) + ' · 数据时间 ' + dataStamp(d) +
        ' · 导出 ' + stamp() + ' · 全免费公开 REST 轮询快照',
      blocks: [
        { heading: '① 盘口深度墙（挂单观测）', lines: m(d.wall.metric) },
        { heading: '② HL 仓位推算清算等效价', lines: m(d.hl_position.metric) },
        { heading: '③ OKX 已发生强平（事后观测）', lines: m(d.okx_filled.metric) },
        { heading: '推断标注护栏', lines: [d.disclaimer] }
      ],
      footnote: '三轨分开展示，均非确定支撑、阻力或必到价；缺测不写 0，单所失败按覆盖率降级。'
    });
    P2.downloadPng(url, 'cckline-depth-caliber-' + new Date().toISOString().slice(0, 10) + '.png');
  }

  document.addEventListener('DOMContentLoaded', function () {
    if (window.P2 && P2.installSectionWatchdog) P2.installSectionWatchdog();
    window.loadDepthOverview(false);
    var rb = document.getElementById('btn-refresh');
    if (rb) rb.addEventListener('click', function () { window.loadDepthOverview(true); });
    var eb = document.getElementById('btn-export-card');
    if (eb) eb.addEventListener('click', exportSummaryCard);
    setInterval(function () { window.loadDepthOverview(false); }, 60000);
  });
})();
