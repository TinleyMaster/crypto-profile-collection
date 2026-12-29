/* CCKLINE-P2-20261229 公共前端组件（B2 类别标注 / B3 数字标注 / B4 骨架失败态 / C2 出图）
 * 无第三方依赖；所有对外数字与对象统一经此处转义与标注，防止 [object Object] 外泄。
 */
window.P2 = (function () {
    'use strict';

    (function injectStyles () {
        if (document.getElementById('p2-common-style')) return;
        const css = [
            '.p2-class-badge{display:inline-block;margin-left:5px;padding:1px 6px;border-radius:4px;font-size:10px;line-height:1.5;',
            'background:#3b2a14;color:#fbbf24;border:1px solid #78532a;white-space:nowrap;vertical-align:middle}',
            '.p2-class-badge.cls-crypto_native{background:#143124;color:#6ee7b7;border-color:#256653}',
            '.p2-class-badge.cls-stablecoin{background:#14312c;color:#34d399;border-color:#256653}',
            '.p2-class-badge.cls-tokenized_equity,.p2-class-badge.cls-tradfi_derivative,.p2-class-badge.cls-non_crypto',
            '{background:#3a1c24;color:#fda4af;border-color:#7f3445}',
            '.p2-isolated-zone{flex:1 1 100%;margin:8px 0;padding:8px 10px;border:1px dashed #5b4630;border-radius:6px;',
            'background:rgba(120,83,42,.12);font-size:11px;color:#c7b299;line-height:1.7}',
            '.p2-isolated-asset{display:inline-block;margin:2px 6px 2px 0;padding:2px 6px;border-radius:4px;',
            'background:#241d18;border:1px solid #4a3a2a;color:#e6c9a8}',
            '.p2-metric{display:inline-flex;flex-direction:column;gap:2px;line-height:1.35}',
            '.p2-metric>b{font-size:20px;color:#e6e8eb}',
            '.p2-metric.stale>b{color:#fbbf24}',
            '.p2-metric .p2-meta{font-size:10px;color:#8a92a0}',
            '.p2-metric .p2-stale{font-style:normal;color:#fbbf24}',
            '.p2-nodata>b{color:#9ca3af;font-size:15px}',
            '.p2-skeleton{padding:6px 0}',
            '.p2-skel-row{display:flex;gap:10px;margin:8px 0}',
            '.p2-skel-bar{display:block;height:12px;border-radius:4px;background:linear-gradient(90deg,#232936,#313a4b,#232936);',
            'background-size:200% 100%;animation:p2skel 1.3s linear infinite}',
            '@keyframes p2skel{0%{background-position:200% 0}100%{background-position:-200% 0}}',
            '.p2-failure{padding:12px 14px;border:1px solid #7f1d1d;background:rgba(127,29,29,.18);',
            'border-radius:8px;margin:8px 0;font-size:12px;color:#fca5a5}',
            '.p2-fail-title{font-weight:700;margin-bottom:4px;color:#fecaca}',
            '.p2-fail-meta{opacity:.9;margin-bottom:8px}',
            '.p2-retry{padding:5px 12px;border-radius:5px;border:1px solid #ef4444;background:#7f1d1d;',
            'color:#fff;cursor:pointer;font-size:12px}',
            '.p2-caliber-bar{margin:10px 0 14px;font-size:11px;color:#8a92a0}',
            '.p2-caliber-bar summary{cursor:pointer;padding:5px 10px;border:1px solid #2a3446;border-radius:6px;',
            'background:#141922;color:#aab4c4}',
            '.p2-caliber-bar ul{margin:6px 0 0;padding:8px 12px 8px 26px;border:1px solid #232a36;border-radius:6px;',
            'background:#12151b;line-height:1.7}',
            '.p2-caliber-bar li{margin:3px 0}',
            '.p2-expired{padding:16px 18px;border:1px solid #b45309;border-radius:8px;background:rgba(180,83,9,.12);',
            'color:#fcd34d;font-size:13px;line-height:1.7}',
            '.p2-expired-title{font-weight:700;font-size:15px;margin-bottom:6px}',
            '.p2-visit-brief{margin-bottom:16px;padding:16px 18px}',
            '.p2-brief-headline{font-size:16px;font-weight:650;color:#e6e8eb;line-height:1.6;margin:8px 0 12px}',
            '.p2-brief-metrics{display:flex;flex-wrap:wrap;gap:14px;align-items:flex-start}',
            '.p2-brief-metrics>.p2-metric{flex:1 1 160px;min-width:0;padding:8px 10px;background:#12151b;',
            'border:1px solid #232a36;border-radius:8px}',
            '.p2-brief-meta{font-size:11px;color:#8a92a0;margin-top:10px;line-height:1.6}',
            '.p2-share-bar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:8px 0 14px}',
            '.p2-share-btn{padding:5px 11px;border-radius:6px;border:1px solid #334155;background:#151b26;',
            'color:#cbd5e1;font-size:12px;cursor:pointer}',
            '.p2-share-btn:hover{border-color:#3b82f6;color:#dbeafe}',
            '@media(max-width:600px){.p2-brief-metrics>.p2-metric{flex:1 1 100%}.p2-visit-brief{padding:12px}}'
        ].join('');
        const st = document.createElement('style');
        st.id = 'p2-common-style';
        st.textContent = css;
        (document.head || document.documentElement).appendChild(st);
    })();

    const STALE_HOURS = 48;
    const CLASS_CN = {
        crypto_native: '原生加密',
        stablecoin: '稳定币',
        tokenized_equity: '代币化股票',
        tradfi_derivative: 'TradFi 衍生品',
        non_crypto: '非加密标的'
    };

    function esc(s) {
        if (s === null || s === undefined) return '';
        if (typeof s === 'object') {
            if (Array.isArray(s)) return s.map(esc).filter(Boolean).join(' · ');
            // 绝不输出 "[object Object]"：提取可读字段，否则返回「无数据」
            for (const k of ['symbol', 'canonical_symbol', 'name', 'canonical_name', 'asset_name', 'title', 'label']) {
                if (typeof s[k] === 'string' && s[k].trim()) return String(s[k]);
            }
            return '无数据';
        }
        return String(s).replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
        })[c]);
    }

    function isCryptoNative(item) {
        if (!item || typeof item !== 'object') return true;
        return !item.asset_class || item.asset_class === 'crypto_native';
    }

    function classLabel(cls) {
        return CLASS_CN[cls] || cls || '未标注';
    }

    function assetClassBadge(item, showNative) {
        const cls = (item && item.asset_class) || 'crypto_native';
        if (isCryptoNative(item) && !showNative) return '';
        return '<span class="p2-class-badge cls-' + esc(cls) + '" title="资产类别与决策闸门（ASSET_CLASS_SQL）同源'
            + (isCryptoNative(item) ? '' : '；非原生加密不参与加密交易决策') + '">'
            + esc(classLabel(cls)) + '</span>';
    }

    /** 关联代币统一渲染：所有关联代币带类别徽章，非原生加密进独立隔离区（与 B2 闸门同源）。 */
    function renderRelatedAssets(assets, opts) {
        opts = opts || {};
        const arr = Array.isArray(assets) ? assets : [];
        const norm = x => typeof x === 'string'
            ? { symbol: x, asset_class: 'crypto_native' }
            : (x && typeof x === 'object' ? x : {});
        const items = arr.map(norm).filter(x => x.symbol || x.canonical_symbol);
        const max = opts.max || 8;
        const tagCls = opts.tagClass || '';
        const native = items.filter(isCryptoNative);
        const other = items.filter(x => !isCryptoNative(x));
        const symOf = x => esc(x.symbol || x.canonical_symbol || '');
        const nativeHtml = native.slice(0, max).map(x =>
            '<span class="' + esc(tagCls) + '"' + (x.impact_strength ? ' data-strength="' + esc(x.impact_strength) + '"' : '') + '>'
            + symOf(x) + assetClassBadge(x, opts.showNativeBadge !== false) + '</span>'
        ).join('') + (native.length > max ? '<span class="' + esc(tagCls) + '">+' + (native.length - max) + '</span>' : '');
        const otherHtml = other.slice(0, max).map(x =>
            '<span class="p2-isolated-asset">' + symOf(x)
            + (x.asset_name || x.canonical_name ? ' ' + esc(x.asset_name || x.canonical_name) : '')
            + assetClassBadge(x, true) + '</span>'
        ).join('') + (other.length > max ? '<span class="p2-isolated-asset">+' + (other.length - max) + '</span>' : '');
        const isolatedHtml = otherHtml
            ? '<div class="p2-isolated-zone" title="非原生加密标的与加密资产隔离展示，不参与加密交易决策">'
              + '<b>关联非加密标的（隔离展示）：</b>' + otherHtml + '</div>'
            : '';
        return {
            native: native, other: other,
            nativeHtml: nativeHtml, isolatedHtml: isolatedHtml,
            html: nativeHtml + isolatedHtml
        };
    }

    function fmtNumber(v, unit) {
        if (v === null || v === undefined || v === '') return null;
        const n = Number(v);
        if (!Number.isFinite(n)) return null;
        if (unit === '%') return n.toFixed(2) + '%';
        const abs = Math.abs(n);
        if (unit === 'USD' || abs >= 1e8) {
            if (abs >= 1e12) return '$' + (n / 1e12).toFixed(2) + 'T';
            if (abs >= 1e9) return '$' + (n / 1e9).toFixed(2) + 'B';
            if (abs >= 1e6) return '$' + (n / 1e6).toFixed(2) + 'M';
            return '$' + n.toLocaleString('en-US', { maximumFractionDigits: 2 });
        }
        if (abs >= 1e4) return n.toLocaleString('en-US', { maximumFractionDigits: 0 });
        return Number(n.toPrecision(6)).toString();
    }

    function shortSource(src) {
        if (!src) return '来源未标注';
        const s = String(src);
        return s.length > 34 ? s.slice(0, 34) + '…' : s;
    }

    /** 缺测安全：NaN / undefined / null / 'N/A' 一律显示「无数据」，绝不输出 NaN% 或 undefined 字面。 */
    function safeText(v, fallback) {
        if (v === null || v === undefined || v === '') return fallback || '无数据';
        const s = String(v).trim();
        if (!s || /^(?:nan|undefined|null|n\/a|none|\[object object\])$/i.test(s)) return fallback || '无数据';
        return s;
    }

    function safePct(v, fallback) {
        if (v === null || v === undefined || v === '') return fallback || '无数据';
        const n = Number(v);
        if (!Number.isFinite(n)) return fallback || '无数据';
        return (n * 100).toFixed(0) + '%';
    }

    /** 出图筛选行：把 API URL 转成可读中文筛选标签，不暴露原始 /api/... 路径与查询串。 */
    function prettyFilter(url, labels) {
        const q = String(url || '').split('?')[1];
        if (!q) return '当前筛选';
        const dict = Object.assign({
            view: { net_inflow: '净流入', inflow: '流入', net_outflow: '净流出', outflow: '流出' },
            sort: { amount: '按金额', mcap: '按占市值', vol: '按占成交额' },
            hours: { '0': '全历史' },
            scope: {}, tier: {}, status: {}, chain: {}, exchange: {}, days: {}, limit: {}
        }, labels || {});
        const keyCn = {
            view: '视图', sort: '排序', hours: '窗口', chain: '链', exchange: '交易所',
            days: '天数', tier: '层级', status: '状态', scope: '范围', limit: '条数'
        };
        const parts = [];
        new URLSearchParams(q).forEach((v, k) => {
            if (!keyCn[k] || !v) return;
            let val = dict[k] && dict[k][v] ? dict[k][v] : v;
            if (k === 'hours' && /^\d+$/.test(v) && v !== '0') val = v + 'h';
            parts.push(keyCn[k] + '：' + val);
        });
        return parts.length ? parts.join(' · ') : '当前筛选';
    }

    function shortTime(iso) {
        if (!iso) return '时间未知';
        const s = String(iso);
        if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return s;
        const d = new Date(s);
        if (isNaN(d.getTime())) return s.slice(0, 16);
        const pad = n => String(n).padStart(2, '0');
        return d.getUTCFullYear() + '-' + pad(d.getUTCMonth() + 1) + '-' + pad(d.getUTCDate())
            + ' ' + pad(d.getUTCHours()) + ':' + pad(d.getUTCMinutes()) + ' UTC';
    }

    function metricBadgeHtml(m, opts) {
        opts = opts || {};
        if (!m || m.value === null || m.value === undefined || m.value === '') {
            return '<span class="p2-metric p2-nodata"' + (opts.compact ? ' data-compact="1"' : '') + '>'
                + '<b>无数据</b>' + (opts.compact ? '' : '<span class="p2-meta">缺测不写 0</span>') + '</span>';
        }
        const val = fmtNumber(m.value, m.unit || opts.unit);
        if (val === null) {
            return '<span class="p2-metric p2-nodata"><b>无数据</b></span>';
        }
        // 分钟级轨道（如盘口深度）提供真实阈值与年龄，禁止套用 48h 通用文案
        const staleText = m.stale
            ? (m.stale_threshold_min != null
                ? ' <em class="p2-stale">⚠ 超过 ' + m.stale_threshold_min + ' 分钟陈旧'
                  + (m.age_min != null ? '（数据年龄 ' + m.age_min + ' 分钟）' : '') + '</em>'
                : ' <em class="p2-stale">⚠ 超过 ' + STALE_HOURS + 'h 陈旧</em>')
            : '';
        const title = ['来源：' + (m.source || '未标注'), '数据时间：' + shortTime(m.as_of),
            '覆盖率：' + (m.coverage || '未标注'), '口径：' + (m.caliber || '未标注')].join('\n');
        const meta = opts.compact
            ? ''
            : '<span class="p2-meta">' + esc(shortSource(m.source)) + ' · ' + esc(shortTime(m.as_of))
              + (m.coverage ? ' · ' + esc(m.coverage) : '') + staleText + '</span>';
        return '<span class="p2-metric' + (m.stale ? ' stale' : '') + '" title="' + esc(title) + '">'
            + '<b>' + esc(val) + '</b>' + meta + '</span>';
    }

    function skeleton(rows, label) {
        let html = '<div class="p2-skeleton" aria-busy="true" aria-label="' + esc(label || '加载中') + '">';
        for (let i = 0; i < (rows || 3); i++) {
            html += '<div class="p2-skel-row"><span class="p2-skel-bar" style="width:' + (30 + (i * 17) % 45) + '%"></span>'
                + '<span class="p2-skel-bar" style="width:' + (18 + (i * 11) % 25) + '%"></span></div>';
        }
        html += '</div>';
        return html;
    }

    function failureBlock(name, lastOk, retryExpr) {
        return '<div class="p2-failure" role="alert">'
            + '<div class="p2-fail-title">⚠ ' + esc(name) + ' 加载失败</div>'
            + '<div class="p2-fail-meta">最后成功时间：' + esc(lastOk ? shortTime(lastOk) : '本会话暂无成功记录')
            + ' · 当前显示为空或保留上次成功值，未以 0 冒充</div>'
            + '<button type="button" class="p2-retry" onclick="' + esc(retryExpr || 'location.reload()') + '">重试</button>'
            + '</div>';
    }

    // B4：URL → 板块容器映射，失败时局部渲染骨架/失败态，不等待滚动到附近才反馈
    const SECTION_MAP = [
        ['/api/overview-brief', 'p2-visit-brief', '首屏一句话概况'],
        ['/api/market/overview', 'overview-grid', '大盘概览'],
        ['/api/dashboard', 'overview-summary', '资料库概况'],
        ['/api/catalyst/overview', 'cat-portal-list', '催化剂概览'],
        ['/api/catalyst/performance', 'cat-portal-list', '催化剂概览'],
        ['/api/catalyst/signals', 'cat-portal-list', '催化剂概览'],
        ['/api/catalysts', 'top-catalyst-list', '最新催化剂事件'],
        ['/api/onchain-alert/ranking', 'rank', '链上异动榜单'],
        ['/api/daily-diff', 'daily-diff-content', '每日变化榜'],
        ['/api/sector-heatmap', 'sector-heatmap-content', '板块热力图'],
        ['/api/market/hot', 'hot-tokens-content', '热门代币'],
        ['/api/watchlist', 'watchlist-content', '解锁追踪'],
        ['/api/market/backtest', 'backtest-container', '证伪面板'],
        ['/api/depth/overview', 'depth-overview', '盘口深度与清算图']
    ];
    const _lastOk = {};

    function sectionFor(url) {
        const u = String(url || '').split('?')[0];
        for (const row of SECTION_MAP) {
            if (u.indexOf(row[0]) !== -1) return row;
        }
        return null;
    }

    function markOk(url) {
        const u = String(url || '').split('?')[0];
        _lastOk[u] = new Date().toISOString();
    }

    function lastOk(url) {
        const u = String(url || '').split('?')[0];
        return _lastOk[u] || null;
    }

    function renderSkeletonFor(url) {
        const hit = sectionFor(url);
        if (!hit) return;
        const el = document.getElementById(hit[1]);
        if (!el) return;
        if (!el.innerHTML.trim() || el.innerHTML.indexOf('加载中') !== -1 || el.querySelector('.p2-failure')) {
            el.innerHTML = skeleton(3, hit[2] + '加载中');
        }
        resetSectionWatch(hit[1]);
    }

    function renderSectionFailure(url, reason, retryExpr) {
        const hit = sectionFor(url);
        if (!hit) return;
        const el = document.getElementById(hit[1]);
        if (!el) return;
        const txt = el.textContent || '';
        // 已有真实内容时保留最后成功数据，仅在内容区旁附失败提示；纯加载中/骨架则整体替换
        if (txt.indexOf('加载中') !== -1 || el.querySelector('.p2-skeleton')) {
            el.innerHTML = failureBlock(hit[2], lastOk(url), retryExpr);
        } else if (!el.querySelector('.p2-failure')) {
            el.insertAdjacentHTML('afterbegin', failureBlock(hit[2], lastOk(url), retryExpr));
        }
    }

    // ── P2R-R4：板块级超时看门狗（与是否滚动/是否发出 fetch 无关） ──
    // 旧版仅靠 IntersectionObserver 触发加载：未进入窄观察带时占位「加载中…」永不发请求，
    // 全局 fetch guard 无从接管。此看门狗按容器维度计时，超时必出失败态 + 最后成功时间 + 重试。
    const SECTION_WATCH = [
        ['p2-visit-brief', '/api/overview-brief', '首屏一句话概况', 'loadOverviewBrief(true)'],
        ['overview-summary', '/api/market/overview', '大盘概览摘要', 'window.__retrySection("/api/market/overview")'],
        ['overview-grid', '/api/market/overview', '大盘概览', 'window.__retrySection("/api/market/overview")'],
        ['catalyst-list', '/api/market/overview', '首页催化剂事件', 'window.__retrySection("/api/market/overview")'],
        ['top-catalyst-list', '/api/catalysts', '最新催化剂事件', 'window.__retrySection("/api/catalysts")'],
        ['cat-portal-list', '/api/catalyst/overview', '催化剂概览', 'window.__retrySection("/api/catalyst/overview")'],
        ['backtest-container', '/api/market/backtest', '交易假设证伪面板', 'window.__retrySection("/api/market/backtest")'],
        ['daily-diff-content', '/api/daily-diff', '每日变化榜', 'window.__retrySection("/api/daily-diff")'],
        ['watchlist-content', '/api/watchlist', '解锁追踪', 'window.__retrySection("/api/watchlist")'],
        ['rank', '/api/onchain-alert/ranking', '链上异动榜单', 'location.reload()'],
        ['depth-overview', '/api/depth/overview', '盘口深度与清算图', 'window.loadDepthOverview && window.loadDepthOverview(true)']
    ];
    const WATCH_TIMEOUT_MS = 20000;
    const _watchStart = {};

    function installSectionWatchdog () {
        if (window.__p2WatchdogInstalled) return;
        window.__p2WatchdogInstalled = true;
        setInterval(function () {
            const now = Date.now();
            SECTION_WATCH.forEach(function (row) {
                const id = row[0], url = row[1], name = row[2], retryExpr = row[3];
                const el = document.getElementById(id);
                if (!el) return;
                if (_lastOk[url]) { delete _watchStart[id]; return; }
                const txt = el.textContent || '';
                if (txt.indexOf('加载中') === -1) { delete _watchStart[id]; return; }
                if (!_watchStart[id]) { _watchStart[id] = now; return; }
                if (now - _watchStart[id] < WATCH_TIMEOUT_MS) return;
                if (!el.querySelector('.p2-failure')) {
                    el.innerHTML = failureBlock(name, lastOk(url), retryExpr);
                }
            });
        }, 2000);
    }

    function resetSectionWatch (id) {
        delete _watchStart[id];
    }

    // ── C2：展示快照与浅色水印 PNG 出图（无外部依赖，固定浅色） ──
    async function saveSnapshot(scope, payload, sourceUrls, caliberNote, asOf) {
        const res = await fetch('/api/snapshot', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                scope: scope, payload: payload,
                source_urls: sourceUrls || [], caliber_note: caliberNote || '', as_of: asOf || null
            })
        });
        const json = await res.json().catch(() => ({}));
        if (!res.ok || !json.ok) throw new Error(json.error || ('HTTP ' + res.status));
        return json;
    }

    async function loadSnapshot(snapId, scope) {
        const url = '/api/snapshot/' + encodeURIComponent(snapId) + (scope ? '?scope=' + encodeURIComponent(scope) : '');
        const res = await fetch(url);
        const json = await res.json().catch(() => ({}));
        if (res.status === 410 || res.status === 404 || json.expired) {
            return { ok: false, expired: true, message: json.message || '快照链接已过期，不会显示当前数值。' };
        }
        if (!res.ok || !json.ok) return { ok: false, expired: false, message: json.error || '快照读取失败' };
        return json;
    }

    function expiredNoticeHtml(message) {
        return '<div class="p2-expired" role="alert">'
            + '<div class="p2-expired-title">🔗 此刻链接已失效</div>'
            + '<div>' + esc(message || '展示快照过期或不存在，不会显示当前数值。') + '</div>'
            + '<a href="' + esc(location.pathname) + '" style="display:inline-block;margin-top:10px;color:#2563eb">查看实时页面 →</a>'
            + '</div>';
    }

    function utcStamp(d) {
        d = d || new Date();
        const p = n => String(n).padStart(2, '0');
        return d.getUTCFullYear() + '-' + p(d.getUTCMonth() + 1) + '-' + p(d.getUTCDate())
            + ' ' + p(d.getUTCHours()) + ':' + p(d.getUTCMinutes()) + ' UTC';
    }

    function wrapText(ctx, text, x, y, maxWidth, lineHeight, maxLines) {
        const chars = Array.from(String(text == null ? '' : text));
        let line = '', lines = 0;
        for (let i = 0; i < chars.length; i++) {
            const test = line + chars[i];
            if (ctx.measureText(test).width > maxWidth && line) {
                ctx.fillText(line, x, y);
                y += lineHeight;
                lines++;
                if (maxLines && lines >= maxLines) return y;
                line = chars[i];
            } else line = test;
        }
        if (line) { ctx.fillText(line, x, y); y += lineHeight; }
        return y;
    }

    /** 固定浅色 Canvas 数据卡 PNG；blocks 为可选内容块（由勾选控制）。 */
    function renderPng(opts) {
        const W = 1160, PAD = 44;
        const blocks = (opts.blocks || []).filter(b => b && b.enabled !== false);
        const font = '-apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif';
        const probe = document.createElement('canvas').getContext('2d');
        probe.font = '14px ' + font;
        let H = 190;
        blocks.forEach(b => {
            H += 54;
            (b.lines || []).forEach(l => { H += Math.min(3, Math.max(1, Math.ceil(probe.measureText(String(l)).width / (W - 2 * PAD - 20)))) * 24 + 8; });
        });
        H += 92;
        const canvas = document.createElement('canvas');
        canvas.width = W; canvas.height = Math.max(360, Math.min(3600, H));
        const ctx = canvas.getContext('2d');
        ctx.fillStyle = '#f8fafc'; ctx.fillRect(0, 0, W, canvas.height);
        ctx.strokeStyle = '#cbd5e1'; ctx.lineWidth = 1;
        ctx.strokeRect(18, 18, W - 36, canvas.height - 36);

        let y = 62;
        ctx.fillStyle = '#0f172a'; ctx.font = '700 28px ' + font;
        ctx.fillText(String(opts.title || 'cckline.online 数据卡'), PAD, y);
        y += 30;
        ctx.fillStyle = '#475569'; ctx.font = '13px ' + font;
        y = wrapText(ctx, opts.subtitle || '', PAD, y, W - 2 * PAD, 20, 2);
        y += 10;
        ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(PAD, y); ctx.lineTo(W - PAD, y); ctx.stroke();
        y += 28;

        blocks.forEach(b => {
            ctx.fillStyle = '#0f172a'; ctx.font = '700 16px ' + font;
            ctx.fillText(String(b.heading || ''), PAD, y); y += 24;
            ctx.font = '14px ' + font;
            (b.lines || []).forEach(line => {
                ctx.fillStyle = '#334155';
                y = wrapText(ctx, line, PAD, y, W - 2 * PAD - 10, 22, 3) + 6;
            });
            y += 14;
        });

        // 口径注脚 + 站点水印 + 生成时间
        const footY = canvas.height - 66;
        ctx.strokeStyle = '#e2e8f0'; ctx.beginPath(); ctx.moveTo(PAD, footY - 12); ctx.lineTo(W - PAD, footY - 12); ctx.stroke();
        ctx.fillStyle = '#64748b'; ctx.font = '12px ' + font;
        wrapText(ctx, opts.footnote || '', PAD, footY + 8, W - 2 * PAD - 240, 17, 3);
        const stamp = 'cckline.online · ' + utcStamp();
        ctx.fillStyle = '#94a3b8'; ctx.font = '700 13px ' + font;
        ctx.textAlign = 'right'; ctx.fillText(stamp, W - PAD, canvas.height - 30);
        ctx.textAlign = 'left';
        return canvas.toDataURL('image/png');
    }

    function downloadPng(dataUrl, filename) {
        const a = document.createElement('a');
        a.href = dataUrl;
        a.download = filename || ('cckline-' + new Date().toISOString().slice(0, 10) + '.png');
        document.body.appendChild(a); a.click(); a.remove();
    }

    // ── C4：AI 编号引用护栏前端渲染（程序填数，失效引用标注丢弃） ──
    function renderAiText(text, refTable) {
        const invalid = [];
        const stripped = String(text == null ? '' : text).replace(/\[#(R\d{1,3})\]/g, (_, id) => {
            const key = '#' + id;
            const r = (refTable || {})[key];
            if (!r || r.value == null || !r.source) { invalid.push(key); return ''; }
            return r.formatted != null ? r.formatted : fmtNumber(r.value, r.unit);
        });
        const rest = stripped.replace(/\[#(R\d{1,3})\]/g, '');
        const unbacked = /\$\s?\d[\d,.]*|\d+(?:\.\d+)?\s?%|20\d{2}-\d{2}-\d{2}/.test(rest);
        if (invalid.length || unbacked) {
            const why = [invalid.length ? '引用失效已丢弃（' + [...new Set(invalid)].join(', ') + '）' : '',
                unbacked ? 'AI 自报数字未绑定编号，已丢弃' : ''].filter(Boolean).join('；');
            return { ok: false, text: '', dropReason: why, disclaimer: 'AI 可能看错，不是买卖建议' };
        }
        return { ok: true, text: stripped, dropReason: null, disclaimer: 'AI 可能看错，不是买卖建议' };
    }

    async function copyText(text) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
            return true;
        }
        const ta = document.createElement('textarea');
        ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select();
        const ok = document.execCommand('copy'); ta.remove();
        return ok;
    }

    return {
        STALE_HOURS: STALE_HOURS,
        CLASS_CN: CLASS_CN,
        esc: esc,
        isCryptoNative: isCryptoNative,
        classLabel: classLabel,
        assetClassBadge: assetClassBadge,
        renderRelatedAssets: renderRelatedAssets,
        fmtNumber: fmtNumber,
        shortSource: shortSource,
        shortTime: shortTime,
        metricBadgeHtml: metricBadgeHtml,
        skeleton: skeleton,
        failureBlock: failureBlock,
        SECTION_MAP: SECTION_MAP,
        markOk: markOk,
        lastOk: lastOk,
        sectionFor: sectionFor,
        renderSkeletonFor: renderSkeletonFor,
        renderSectionFailure: renderSectionFailure,
        installSectionWatchdog: installSectionWatchdog,
        resetSectionWatch: resetSectionWatch,
        SECTION_WATCH: SECTION_WATCH,
        safeText: safeText,
        safePct: safePct,
        prettyFilter: prettyFilter,
        saveSnapshot: saveSnapshot,
        loadSnapshot: loadSnapshot,
        expiredNoticeHtml: expiredNoticeHtml,
        utcStamp: utcStamp,
        renderPng: renderPng,
        downloadPng: downloadPng,
        renderAiText: renderAiText,
        copyText: copyText
    };
})();
