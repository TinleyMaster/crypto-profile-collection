        // ── 全局 API 超时 / 单次重试 / 失败态（CCKLINE-P2-10）──
        // 首访 53s 多版块仍「加载中」且无失败反馈；此处对同源 /api/ GET 统一加
        // 25s 超时 + 1 次重试 + 顶部可关闭失败横幅，避免静默挂起（POST 不重试，防重复副作用）
        (function installApiFetchGuard () {
            const _nativeFetch = window.fetch.bind(window);
            const TIMEOUT_MS = 25000;
            let _banner = null;
            let _bannerTimer = null;

            function showApiFailure (url, reason) {
                if (window.P2 && typeof P2.renderSectionFailure === 'function') {
                    P2.renderSectionFailure(url, reason, 'window.__retrySection("' + String(url).split('?')[0] + '")');
                }
                if (!document.body) return;
                if (!_banner || !document.body.contains(_banner)) {
                    _banner = document.createElement('div');
                    _banner.id = 'api-failure-banner';
                    _banner.style.cssText = 'position:fixed;top:8px;right:12px;z-index:10000;max-width:420px;' +
                        'padding:10px 14px;border-radius:8px;background:#7f1d1d;color:#fee2e2;' +
                        'border:1px solid #ef4444;font:13px/1.5 system-ui,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.4)';
                    document.body.appendChild(_banner);
                }
                const shortUrl = String(url || '').split('?')[0];
                _banner.innerHTML = '⚠️ 数据加载失败：' + (reason || '网络异常') +
                    '<br><span style="opacity:.8;font-size:12px">' + escapeHtml(shortUrl) + '</span>' +
                    ' · <a href="javascript:location.reload()" style="color:#fff;text-decoration:underline">重试</a>' +
                    ' <a href="javascript:void(0)" onclick="this.closest(\'#api-failure-banner\').remove()" ' +
                    'style="color:#fff;text-decoration:underline;margin-left:8px">关闭</a>';
                clearTimeout(_bannerTimer);
                _bannerTimer = setTimeout(function () { if (_banner && _banner.parentNode) _banner.remove(); }, 12000);
            }

            window.fetch = function (input, init) {
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (url.indexOf('/api/') === -1) return _nativeFetch(input, init);
                const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
                const allowRetry = method === 'GET';

                function attempt (n) {
                    const ctrl = new AbortController();
                    const timer = setTimeout(function () { ctrl.abort(); }, TIMEOUT_MS);
                    const opts = Object.assign({}, init || {}, { signal: ctrl.signal });
                    return _nativeFetch(input, opts).then(function (res) {
                        clearTimeout(timer);
                        if (res.ok && window.P2 && typeof P2.markOk === 'function') P2.markOk(url);
                        if (!res.ok && allowRetry && n < 1 && res.status >= 500) return attempt(n + 1);
                        // CCKLINE-P1R-B1：403 = 运维区未授权，属预期门禁，静默交由各模块自身处理
                        if (res.status === 403) return res;
                        if (!res.ok) showApiFailure(url, 'HTTP ' + res.status);
                        return res;
                    }, function (err) {
                        clearTimeout(timer);
                        if (allowRetry && n < 1) return attempt(n + 1);
                        showApiFailure(url, err && err.name === 'AbortError' ? '请求超时（25s）' : '网络异常');
                        throw err;
                    });
                }
                return attempt(0);
            };
        })();

        let selectedTaskId = null;
        let logPanelCollapsed = true;  // P2-11：空日志抽屉默认收起，不占移动视口
        let lastLogCount = 0;
        let taskFilter = 'all';

        // ── 运维鉴权（CCKLINE-P1-2）：token 只存本次浏览器会话 ──
        let _opsToken = (function () {
            try { return sessionStorage.getItem('ops_token') || ''; } catch (e) { return ''; }
        })();
        function opsHeaders (extra) {
            return Object.assign({ 'X-Ops-Token': _opsToken }, extra || {});
        }
        let _opsPrivateStarted = false;
        function opsGateShow (msg) {
            const gate = document.getElementById('ops-auth-gate');
            const body = document.getElementById('ops-private-body');
            const el = document.getElementById('ops-auth-msg');
            if (gate) gate.style.display = '';
            if (body) body.style.display = 'none';
            // CCKLINE-P1R-B1：未授权时同步隐藏两侧运维私有栏（保留原响应式 display 规则）
            const layout = document.getElementById('main-layout');
            if (layout) layout.classList.remove('ops-unlocked');
            if (el && msg != null) el.textContent = msg;
        }
        function opsGateUnlock () {
            const gate = document.getElementById('ops-auth-gate');
            const body = document.getElementById('ops-private-body');
            if (gate) gate.style.display = 'none';
            if (body) body.style.display = '';
            // CCKLINE-P1R-B1：调度日志与地址验证队列仅在 token 解锁后显示并轮询
            const layout = document.getElementById('main-layout');
            if (layout) layout.classList.add('ops-unlocked');
            if (!_opsPrivateStarted && _opsToken) {
                _opsPrivateStarted = true;
                if (typeof initSchedulerFeed === 'function') initSchedulerFeed();
                if (typeof initWalletSidebar === 'function') initWalletSidebar();
            }
        }
        async function unlockOps () {
            const input = document.getElementById('ops-token-input');
            const msg = document.getElementById('ops-auth-msg');
            const token = (input && input.value || '').trim();
            if (!token) { if (msg) msg.textContent = '请输入 token'; return; }
            try {
                const res = await fetch('/api/task_defs', { headers: { 'X-Ops-Token': token } });
                const data = await res.json();
                if (!res.ok || !data.ok) {
                    if (msg) msg.textContent = data.error || '鉴权失败';
                    return;
                }
                _opsToken = token;
                try { sessionStorage.setItem('ops_token', token); } catch (e) {}
                if (input) input.value = '';
                opsGateUnlock();
                loadTaskDefs();
                loadTasks();
                loadTaskProgress();
            } catch (e) {
                if (msg) msg.textContent = '鉴权请求失败: ' + e.message;
            }
        }

        // ── P2-2 下钻展开/收起 ──
        function toggleDrill (id) {
            const panel = document.getElementById(id);
            const arrow = document.getElementById('arrow-' + id);
            if (!panel) return;
            if (panel.classList.contains('open')) {
                panel.classList.remove('open');
                if (arrow) arrow.classList.remove('open');
            } else {
                panel.classList.add('open');
                if (arrow) arrow.classList.add('open');
            }
        }

        // ── 仪表盘 ──
        async function loadDashboard () {
            try {
                const res = await fetch('/api/dashboard');
                const data = await res.json();
                if (!data.ok) throw new Error(data.error);
                const d = data.data;

                const statAssets = document.getElementById('stat-assets');
                if (statAssets) statAssets.textContent = d.total_assets?.toLocaleString() || '-';
                const srcDist = d.source_distribution || {};
                const statSources = document.getElementById('stat-sources');
                if (statSources) statSources.textContent =
                    `CMC: ${srcDist.cmc || 0} · CG: ${srcDist.cg || 0} · DL: ${srcDist.dl || 0}`;

                const statEntries = document.getElementById('stat-entries');
                if (statEntries) statEntries.textContent = d.total_entries?.toLocaleString() || '-';
                const et = d.entry_types || {};
                const statEntryTypes = document.getElementById('stat-entry-types');
                if (statEntryTypes) statEntryTypes.innerHTML =
                    `<table class="entry-types">
                ${Object.entries(et).slice(0, 4).map(([k, v]) =>
                        `<tr><td>${k}</td><td>${v.toLocaleString()}</td></tr>`
                    ).join('')}
             </table>`;

                const cp = d.crawl_progress || {};
                let totalCrawl = 0, doneCrawl = 0;
                Object.values(cp).forEach(v => { totalCrawl += v.total; doneCrawl += v.crawled; });
                const pct = totalCrawl > 0 ? (doneCrawl / totalCrawl * 100).toFixed(1) : 0;
                const statCrawlPct = document.getElementById('stat-crawl-pct');
                if (statCrawlPct) statCrawlPct.textContent = pct + '%';
                const statCrawlBar = document.getElementById('stat-crawl-bar');
                if (statCrawlBar) statCrawlBar.style.width = pct + '%';
                const statCrawlDetail = document.getElementById('stat-crawl-detail');
                if (statCrawlDetail) statCrawlDetail.textContent = Object.entries(cp).map(([k, v]) =>
                    `${k}: ${v.crawled.toLocaleString()}/${v.total.toLocaleString()}`
                ).join(' · ');

                const ds = d.doc_source_stats || {};
                const statDocs = document.getElementById('stat-docs');
                if (statDocs) statDocs.textContent = ds.total?.toLocaleString() || '-';
                const statDocsDetail = document.getElementById('stat-docs-detail');
                if (statDocsDetail) statDocsDetail.textContent =
                    `CMC: ${(ds.cmc || 0).toLocaleString()} · CG: ${(ds.cg || 0).toLocaleString()} · DL: ${(ds.dl || 0).toLocaleString()}`;

                const refreshTime = document.getElementById('refresh-time');
                if (refreshTime) refreshTime.textContent =
                    ' · 刷新于 ' + new Date().toLocaleTimeString('zh-CN');
            } catch (e) {
                console.error('dashboard error:', e);
            }
        }

        // ── 通用工具：fetch 超时封装 ──
        // 所有 API 请求统一走这里，避免慢请求卡死页面
        const FETCH_TIMEOUT_MS = 15000; // 默认 15 秒超时

        // 同 URL(method + url) 并发请求去重：避免初始化/懒加载/导航点击重叠时打出重复请求
        const _inflightJSON = new Map();

        async function fetchJSON (url, options) {
            const method = (options && options.method || 'GET').toUpperCase();
            const key = method + ' ' + url;
            if (_inflightJSON.has(key)) return _inflightJSON.get(key);

            const promise = (async function () {
                const timeout = (options && options.timeout) || FETCH_TIMEOUT_MS;
                const controller = new AbortController();
                const timer = setTimeout(function () { controller.abort(); }, timeout);

                try {
                    const fetchOpts = Object.assign({}, options || {}, { signal: controller.signal });
                    const res = await fetch(url, fetchOpts);
                    clearTimeout(timer);

                    if (!res.ok) {
                        throw new Error('HTTP ' + res.status);
                    }
                    return await res.json();
                } catch (e) {
                    clearTimeout(timer);
                    if (e.name === 'AbortError') {
                        throw new Error('请求超时（' + (timeout / 1000) + '秒），请稍后重试');
                    }
                    throw e;
                }
            })();

            _inflightJSON.set(key, promise);
            try {
                return await promise;
            } finally {
                _inflightJSON.delete(key);
            }
        }

        // ── 顶部催化剂事件 ──
        const CAT_CN = {
            regulation: '政策监管',
            listing: '上线交易',
            delisting: '退市下架',
            tech_upgrade: '技术升级',
            partnership: '合作生态',
            funding: '融资动态',
            market_update: '市场动态',
            burn: '销毁',
            other: '其他',
        };

        let _topCatCacheTime = 0;
        let _topCatCache = null;

        async function loadTopCatalysts (force) {
            try {
                const list = document.getElementById('top-catalyst-list');
                const countEl = document.getElementById('top-cat-count');
                if (!list) return;

                // 缓存命中（3分钟内）且非强制刷新，直接用缓存
                const now = Date.now();
                if (!force && _topCatCache && now - _topCatCacheTime < 3 * 60 * 1000) {
                    renderTopCatalysts(_topCatCache);
                    return;
                }

                const url = '/api/catalysts?limit=12&window_days=14' + (force ? '&_t=' + now : '');
                const data = await fetchJSON(url);
                if (!data.ok) throw new Error(data.error);

                _topCatCache = data.data;
                _topCatCacheTime = now;
                renderTopCatalysts(data.data);
            } catch (e) {
                console.error('top catalysts error:', e);
                const list = document.getElementById('top-catalyst-list');
                if (list) {
                    list.innerHTML = '<div class="top-cat-empty">加载失败：' + escapeHtml(e.message || '未知错误') + '</div>';
                }
            }
        }

        function renderTopCatalysts (d) {
            const list = document.getElementById('top-catalyst-list');
            const countEl = document.getElementById('top-cat-count');
            if (!list) return;

            const events = d.events || [];
            const total = d.total || 0;
            const windowDays = d.window_days || 14;

            if (countEl) {
                countEl.textContent = total + ' 条 · 近' + windowDays + '天';
            }

            if (!events.length) {
                list.innerHTML = '<div class="top-cat-empty">近期暂无催化剂事件</div>';
                return;
            }

            list.innerHTML = events.map(function (ev) {
                const dirIcon = ev.direction === 'bullish' ? '🟢' : (ev.direction === 'bearish' ? '🔴' : '⚪');
                const strengthCls = 'cat-strength-' + (ev.strength || 'weak');
                const strengthLabel = ev.strength === 'strong' ? '强' : (ev.strength === 'medium' ? '中' : '弱');
                const catCn = CAT_CN[ev.category] || ev.category || '其他';

                // 日期：取 published_at 的 MM-DD
                let dateShort = '';
                if (ev.published_at) {
                    const d = new Date(ev.published_at);
                    if (!isNaN(d.getTime())) {
                        const m = String(d.getMonth() + 1).padStart(2, '0');
                        const day = String(d.getDate()).padStart(2, '0');
                        dateShort = m + '-' + day;
                    }
                }
                if (!dateShort && ev.event_date) {
                    dateShort = String(ev.event_date).slice(5);
                }

                // P2R-R2：所有关联代币统一经 P2 渲染类别徽章，非原生加密隔离展示（与 B2 闸门同源）
                const assets = ev.related_assets || [];
                const assetTags = window.P2
                    ? P2.renderRelatedAssets(assets, { max: 5, tagClass: 'top-cat-asset', showNativeBadge: true }).html
                    : assets.slice(0, 5).map(a => '<span class="top-cat-asset">' + escapeHtml(a.symbol || '') + '</span>').join('');

                // 标题（优先中文，兜底英文；带链接）
                const displayTitle = ev.title_cn || ev.title || '';
                const titleHtml = ev.source_url
                    ? '<a class="top-cat-title" href="' + escapeHtml(ev.source_url) + '" target="_blank" title="' + escapeHtml(ev.title) + '">' + escapeHtml(displayTitle) + ' ↗</a>'
                    : '<span class="top-cat-title" title="' + escapeHtml(ev.title) + '">' + escapeHtml(displayTitle) + '</span>';

                return `
                    <div class="top-cat-card ${strengthCls}">
                        <div class="top-cat-head">
                            <span class="top-cat-date">${dateShort}</span>
                            <span class="top-cat-dir">${dirIcon}</span>
                            <span class="top-cat-tag">${strengthLabel}</span>
                            <span class="top-cat-cat">${catCn}</span>
                        </div>
                        ${titleHtml}
                        <div class="top-cat-assets">
                            ${assetTags}
                        </div>
                    </div>
                `;
            }).join('');
        }

        // ── 任务定义 ──
        async function loadTaskDefs () {
            if (!_opsToken) { opsGateShow(); return; }
            const res = await fetch('/api/task_defs', { headers: opsHeaders() });
            const data = await res.json();
            if (res.status === 403 || data.code === 'OPS_AUTH_REQUIRED') {
                _opsToken = '';
                try { sessionStorage.removeItem('ops_token'); } catch (e) {}
                opsGateShow('授权已失效，请重新输入 OPS_API_TOKEN');
                return;
            }
            if (!data.ok) return;
            opsGateUnlock();
            const grid = document.getElementById('task-def-grid');
            grid.innerHTML = Object.entries(data.defs).map(([key, t]) => `
        <div class="task-card">
            <span class="cat">${t.category}</span>
            <div class="title">${escapeHtml(t.name)}</div>
            <div class="desc">${escapeHtml(t.description)}</div>
            <button type="button" onclick="startTask('${key}')">▶ 启动任务</button>
        </div>
    `).join('');
        }

        // ── 任务列表 ──
        async function loadTasks () {
            if (!_opsToken) return;
            try {
                const res = await fetch('/api/tasks?limit=50', { headers: opsHeaders() });
                const data = await res.json();
                if (res.status === 403 || data.code === 'OPS_AUTH_REQUIRED') {
                    _opsToken = '';
                    try { sessionStorage.removeItem('ops_token'); } catch (e) {}
                    opsGateShow('授权已失效，请重新输入 OPS_API_TOKEN');
                    return;
                }
                if (!data.ok) return;
                const filtered = filterTasks(data.tasks);
                renderTaskList(filtered);
                // 如果有选中的任务，刷新日志
                if (selectedTaskId) {
                    loadTaskLog(selectedTaskId);
                }
            } catch (e) {
                console.error('loadTasks error:', e);
            }
        }

        function setTaskFilter (f) {
            taskFilter = f;
            document.querySelectorAll('.filter-btn').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.filter === f);
            });
            loadTasks();
        }

        function filterTasks (tasks) {
            if (taskFilter === 'all') return tasks;
            if (taskFilter === 'scheduler') return tasks.filter(t => t.name && t.name.startsWith('[调度]'));
            if (taskFilter === 'manual') return tasks.filter(t => !t.name || !t.name.startsWith('[调度]'));
            if (taskFilter === 'failed') return tasks.filter(t => t.status === 'failed');
            return tasks;
        }

        function renderTaskList (tasks) {
            const list = document.getElementById('task-list');
            if (tasks.length === 0) {
                list.innerHTML = '<div class="task-row"><div class="info"><span style="color:#6b7280">暂无任务，从上方启动一个吧</span></div></div>';
                return;
            }
            list.innerHTML = tasks.map(t => {
                const elapsed = t.elapsed_sec ? formatTime(t.elapsed_sec) : '';
                const statsStr = t.stats && t.status === 'running' ? formatStats(t.stats) : '';
                const isActive = selectedTaskId === t.task_id ? 'active' : '';
                return `
        <div class="task-row ${isActive}" onclick="selectTask('${t.task_id}')">
            <div class="info">
                <div class="name">${escapeHtml(t.name)}</div>
                <div class="meta">
                    ID: ${t.task_id} · ${elapsed}
                    ${statsStr ? ' · ' + statsStr : ''}
                    ${t.error ? ' · <span style="color:#f87171">' + escapeHtml(t.error) + '</span>' : ''}
                </div>
            </div>
            <span class="status ${t.status}">${statusText(t.status)}</span>
            <div class="actions" onclick="event.stopPropagation()">
                ${t.status === 'running' || t.status === 'pending' ?
                        `<button type="button" class="stop" onclick="stopTask('${t.task_id}')">停止</button>` : ''}
            </div>
        </div>`;
            }).join('');
        }

        function selectTask (taskId) {
            selectedTaskId = taskId;
            lastLogCount = 0;
            loadTasks();
            loadTaskLog(taskId);
            // 展开日志面板
            if (logPanelCollapsed) toggleLogPanel();
        }

        function formatStats (stats) {
            const parts = [];
            if (stats.progress_pct) parts.push(stats.progress_pct);
            if (stats.ok !== undefined && stats.fail !== undefined)
                parts.push(`OK:${stats.ok} / FAIL:${stats.fail}`);
            if (stats.discovered !== undefined) parts.push(`+${stats.discovered} 链接`);
            if (stats.candidates) parts.push(`共 ${stats.candidates}`);
            if (stats.downloaded !== undefined) parts.push(`下载:${stats.downloaded}`);
            if (stats.failed !== undefined && stats.downloaded === undefined) {
                // 仅完成统计时显示
            }
            return parts.join(' · ');
        }

        function statusText (s) {
            return {
                running: '运行中', pending: '等待中', done: '已完成',
                failed: '失败', stopped: '已停止'
            }[s] || s;
        }

        function formatTime (sec) {
            sec = Math.floor(sec);
            const h = Math.floor(sec / 3600);
            const m = Math.floor((sec % 3600) / 60);
            const s = sec % 60;
            if (h > 0) return `${h}h ${m}m ${s}s`;
            if (m > 0) return `${m}m ${s}s`;
            return `${s}s`;
        }

        const _htmlEscapeMap = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
        // 对象/数组安全转可读文本（审计 2026-12-28 P2-13）：
        // 避免信号卡出现 [object Object]×6，同时不直出内部 JSON 键名
        function toDisplayText (v) {
            if (v == null) return '';
            if (Array.isArray(v)) return v.map(toDisplayText).filter(Boolean).join('、');
            if (typeof v === 'object') {
                for (var k of ['text', 'label', 'name', 'title', 'summary', 'comment', 'desc', 'value']) {
                    if (v[k] != null && typeof v[k] !== 'object') return String(v[k]);
                }
                return Object.values(v).map(toDisplayText).filter(Boolean).join(' · ');
            }
            return String(v);
        }

        function escapeHtml (s) {
            if (s == null) return '';
            return toDisplayText(s).replace(/[&<>"']/g, c => _htmlEscapeMap[c]);
        }

        function formatFileSize (bytes) {
            if (!bytes || bytes <= 0) return '';
            if (bytes < 1024) return bytes + ' B';
            if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
            return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
        }

        // ── PDF 查看器 ──
        function openPdfViewer (url, title) {
            const modal = document.getElementById('pdf-viewer-modal');
            const iframe = document.getElementById('pdf-viewer-iframe');
            const titleEl = document.getElementById('pdf-viewer-title');
            titleEl.textContent = title || 'PDF 预览';
            iframe.src = url;
            modal.classList.add('visible');
        }

        function closePdfViewer () {
            const modal = document.getElementById('pdf-viewer-modal');
            const iframe = document.getElementById('pdf-viewer-iframe');
            modal.classList.remove('visible');
            iframe.src = '';
        }

        function shortAddr (addr) {
            if (!addr) return '';
            const s = String(addr);
            if (s.length <= 12) return s;
            return s.slice(0, 8) + '...' + s.slice(-4);
        }

        function copyContract (el) {
            const addr = el.getAttribute('data-addr');
            if (!addr) return;
            const show = () => {
                const old = el.textContent;
                el.textContent = '已复制';
                el.classList.add('copied');
                setTimeout(() => {
                    el.textContent = old;
                    el.classList.remove('copied');
                }, 1200);
            };
            const fallback = () => {
                const ta = document.createElement('textarea');
                ta.value = addr;
                ta.style.position = 'fixed';
                ta.style.left = '-9999px';
                document.body.appendChild(ta);
                ta.select();
                try { document.execCommand('copy'); } catch (e) { }
                document.body.removeChild(ta);
                show();
            };
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(addr).then(show).catch(fallback);
            } else {
                fallback();
            }
        }

        function onchainBar (pct, color) {
            const v = (pct == null || isNaN(pct)) ? 0 : Math.max(0, Math.min(100, Number(pct)));
            return '<span style="display:inline-block;width:130px;height:6px;background:#2a3040;border-radius:3px;vertical-align:middle;margin:0 6px;overflow:hidden">' +
                '<span style="display:block;height:100%;width:' + v + '%;background:' + color + ';border-radius:3px"></span></span>';
        }

        function onchainMetricRow (label, pct, color) {
            const v = (pct == null || isNaN(pct)) ? null : Number(pct);
            return '<div style="margin:2px 0">' +
                '<span style="display:inline-block;width:52px;color:#8a92a0">' + label + '</span>' +
                onchainBar(v, color) +
                '<span style="font-size:12px;color:#e6e8eb">' + (v != null ? v + '%' : '?') + '</span></div>';
        }

        // ── 搜索逻辑 ──
        let searchTimer = null;
        let searchActiveIdx = -1;
        let searchResults = [];
        let searchSeq = 0;          // 请求序号守卫：丢弃过期响应，避免中间态覆盖末次结果
        let selectedAssetId = null;

        const searchInput = document.getElementById('search-input');
        const searchDropdown = document.getElementById('search-dropdown');
        const searchClear = document.getElementById('search-clear');
        const materialsPanel = document.getElementById('materials-panel');

        const SEARCH_MIN_CHARS = 3;   // pg_trgm 对 <3 字符无法生成 trigram → 必然全表扫描，故不发起查询
        searchInput.addEventListener('input', () => {
            const q = searchInput.value.trim();
            searchClear.classList.toggle('visible', q.length > 0);
            if (q.length < 1) {
                closeDropdown();
                return;
            }
            if (q.length < SEARCH_MIN_CHARS) {
                clearTimeout(searchTimer);
                searchResults = [];
                searchActiveIdx = -1;
                searchDropdown.classList.add('open');
                searchDropdown.innerHTML = '<div class="empty">请至少输入 ' + SEARCH_MIN_CHARS + ' 个字符</div>';
                return;
            }
            clearTimeout(searchTimer);
            searchTimer = setTimeout(() => doSearch(q), 250);
        });

        searchInput.addEventListener('keydown', (e) => {
            const items = searchDropdown.querySelectorAll('.item');
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                searchActiveIdx = Math.min(searchActiveIdx + 1, items.length - 1);
                updateActiveItem(items);
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                searchActiveIdx = Math.max(searchActiveIdx - 1, -1);
                updateActiveItem(items);
            } else if (e.key === 'Enter') {
                e.preventDefault();
                if (searchActiveIdx >= 0 && searchActiveIdx < searchResults.length) {
                    selectAsset(searchResults[searchActiveIdx]);
                }
            } else if (e.key === 'Escape') {
                closeDropdown();
            }
        });

        document.addEventListener('click', (e) => {
            if (!e.target.closest('.search-input-wrap')) {
                closeDropdown();
            }
        });

        async function doSearch (q) {
            const seq = ++searchSeq;
            searchDropdown.classList.add('open');
            // 有旧结果时不闪空白：避免逐字输入期间下拉长时间空白（复现报告 P0-2）
            if (searchResults.length === 0) {
                searchDropdown.innerHTML = '<div class="loading">搜索中...</div>';
            }
            try {
                const res = await fetch(`/api/assets/search?q=${encodeURIComponent(q)}`);
                const data = await res.json();
                if (seq !== searchSeq) return;   // 过期响应直接丢弃
                if (!data.ok) throw new Error(data.error);
                searchResults = data.assets;
                searchActiveIdx = -1;
                renderDropdown();
            } catch (e) {
                if (seq !== searchSeq) return;
                searchDropdown.innerHTML = '<div class="empty">搜索失败</div>';
                searchResults = [];
            }
        }

        function renderDropdown () {
            if (searchResults.length === 0) {
                searchDropdown.innerHTML = '<div class="empty">未找到匹配的币种</div>';
                return;
            }
            searchDropdown.innerHTML = searchResults.map((a, i) => `
                <div class="item" data-idx="${i}" onclick="selectAsset(searchResults[${i}])">
                    <div>
                        <span class="sym">${escapeHtml(a.symbol)}</span>
                        <span class="name">${escapeHtml(a.name)}</span>
                        ${a.chain ? `<span class="chain">${escapeHtml(a.chain)}${a.contract ? ' · ' + escapeHtml(shortAddr(a.contract)) : ''}</span>` : ''}
                    </div>
                    <div style="display:flex;gap:4px;align-items:center;flex-shrink:0">
                        ${a.market_tier_label ? `<span class="type-badge" style="background:#1e3a5f;color:#60a5fa">${escapeHtml(a.market_tier_label)}</span>` : ''}
                        ${a.sector_label ? `<span class="type-badge" style="background:#3f2d1e;color:#fbbf24">${escapeHtml(a.sector_label)}</span>` : ''}
                        <span class="type-badge">${escapeHtml(a.type)}</span>
                    </div>
                </div>
            `).join('');
        }

        function updateActiveItem (items) {
            items.forEach((el, i) => {
                el.classList.toggle('active', i === searchActiveIdx);
                if (i === searchActiveIdx) el.scrollIntoView({ block: 'nearest' });
            });
        }

        function selectAsset (asset) {
            searchInput.value = asset.symbol;
            closeDropdown();
            selectedAssetId = asset.asset_id;
            searchClear.classList.add('visible');
            loadMaterials(asset.asset_id);
        }

        function closeDropdown () {
            searchDropdown.classList.remove('open');
            searchActiveIdx = -1;
        }

        function clearSearch () {
            searchInput.value = '';
            selectedAssetId = null;
            searchClear.classList.remove('visible');
            closeDropdown();
            closeMaterials();
            searchInput.focus();
        }

        // ── 资料展示 ──

        async function changeEntryType (select) {
            const entryId = select.dataset.entryId;
            const entryType = select.value;
            if (!entryId || !entryType) return;
            try {
                const res = await fetch(`/api/entries/${entryId}/entry-type`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ entry_type: entryType }),
                });
                const data = await res.json();
                if (!data.ok) {
                    alert('修改失败: ' + (data.error || '未知错误'));
                    loadMaterials(selectedAssetId);
                    return;
                }
                loadMaterials(selectedAssetId);
            } catch (e) {
                alert('请求失败: ' + e.message);
                loadMaterials(selectedAssetId);
            }
        }

        async function loadMaterials (assetId) {
            materialsPanel.classList.add('visible');
            document.getElementById('mat-content').innerHTML = '<div class="no-data">加载中...</div>';
            try {
                const res = await fetch(`/api/assets/${assetId}/materials`);
                const data = await res.json();
                if (!data.ok) throw new Error(data.error);
                renderMaterials(data.data);
            } catch (e) {
                document.getElementById('mat-content').innerHTML = '<div class="no-data">加载失败: ' + escapeHtml(e.message) + '</div>';
            }
        }

        // ── 文档入口分页（默认 25 条，点击加载更多显示全部） ──
        const DOC_ENTRY_PAGE_SIZE = 25;
        const ENTRY_TYPE_OPTIONS = {
            official_website: '官网', docs: '文档', docs_portal: '文档门户',
            whitepaper_page: '白皮书页', github: 'GitHub', medium: 'Medium',
            announcement: '公告', twitter: 'Twitter', telegram: 'Telegram',
            reddit: 'Reddit', facebook: 'Facebook', explorer: '区块浏览器',
            social: '社交媒体', other: '其他'
        };
        let currentDocEntries = [];
        let currentDocShowAll = false;

        function docEntryItemHtml (e) {
            const opts = Object.entries(ENTRY_TYPE_OPTIONS).map(([v, lbl]) =>
                `<option value="${v}" ${v === e.entry_type ? 'selected' : ''}>${lbl}</option>`
            ).join('');
            return `
            <div class="material-item">
                <select class="entry-type-select" data-entry-id="${e.entry_id}" onchange="changeEntryType(this)" title="修改链接类型">
                    ${opts}
                </select>
                <a class="url-text" href="${escapeHtml(e.url)}" target="_blank" rel="noopener">${escapeHtml(e.url)}</a>
                <span class="meta">${escapeHtml(e.source || '')} ${e.is_primary ? '· 主' : ''} ${e.deep_crawled ? '· 已爬' : ''}</span>
            </div>`;
        }

        function renderDocEntriesGroup () {
            const entries = currentDocEntries;
            let html = '<div class="material-group"><h3>📎 文档入口 (doc_source_entry)</h3>';
            if (entries.length === 0) {
                html += '<div class="no-data">暂无文档入口</div>';
            } else {
                const visible = currentDocShowAll ? entries : entries.slice(0, DOC_ENTRY_PAGE_SIZE);
                html += '<div class="material-list">' + visible.map(docEntryItemHtml).join('') + '</div>';
                if (!currentDocShowAll && entries.length > DOC_ENTRY_PAGE_SIZE) {
                    const remaining = entries.length - DOC_ENTRY_PAGE_SIZE;
                    html += '<div class="hot-load-more-wrap"><button type="button" class="hot-load-more" onclick="loadMoreDocEntries()">加载更多（剩余 ' + remaining + ' 条）</button></div>';
                }
            }
            html += '</div>';
            document.getElementById('mat-doc-entries').innerHTML = html;
        }

        function loadMoreDocEntries () {
            currentDocShowAll = true;
            renderDocEntriesGroup();
        }

        function renderMaterials (d) {
            document.getElementById('mat-symbol').textContent = d.symbol;
            document.getElementById('mat-name').textContent = d.name;
            document.getElementById('mat-type').textContent = d.type;

            const st = d.stats || {};
            document.getElementById('mat-stats').innerHTML = `
                <div class="stat-chip">文档入口: <strong>${st.total_entries || 0}</strong></div>
            `;

            let html = '';

            // 文档入口（独立容器，便于分页刷新）
            html += '<div id="mat-doc-entries"></div>';

            // 文档文件（PDF 等）
            const docAssets = d.doc_assets || [];
            if (docAssets.length > 0) {
                html += '<div class="material-group"><h3>📄 文档文件 (doc_asset)</h3>';
                html += '<div class="material-list">';
                for (const doc of docAssets) {
                    const typeLabel = {
                        whitepaper: '白皮书',
                        tokenomics: '代币经济学',
                        audit: '审计报告',
                        docs: '技术文档',
                        other: '其他'
                    }[doc.doc_type] || doc.doc_type;
                    const sizeText = doc.file_size_bytes
                        ? formatFileSize(doc.file_size_bytes)
                        : '';
                    const hasLocal = !!doc.local_url;
                    const viewBtn = hasLocal && doc.mime_type === 'application/pdf'
                        ? `<button type="button" class="view-pdf-btn" onclick="openPdfViewer('${doc.local_url}', '${escapeHtml(doc.file_name || 'whitepaper.pdf')}')">📖 在线预览</button>`
                        : '';
                    const downloadBtn = hasLocal
                        ? `<a class="doc-link" href="${doc.local_url}" download="${escapeHtml(doc.file_name || 'file.pdf')}" target="_blank">⬇ 下载</a>`
                        : `<a class="doc-link disabled" title="暂无本地文件">⬇ 下载</a>`;
                    const sourceLink = doc.source_url
                        ? `<a class="doc-link" href="${doc.source_url}" target="_blank" rel="noopener">🔗 源地址</a>`
                        : '';
                    html += `
                        <div class="doc-asset-item">
                            <div class="doc-asset-info">
                                <span class="doc-type-tag tag-${doc.doc_type}">${typeLabel}</span>
                                <span class="doc-asset-name" title="${escapeHtml(doc.file_name || '')}">${escapeHtml(doc.file_name || '未命名')}</span>
                                ${sizeText ? `<span class="doc-asset-size">${sizeText}</span>` : ''}
                            </div>
                            <div class="doc-asset-actions">
                                ${viewBtn}
                                ${downloadBtn}
                                ${sourceLink}
                            </div>
                        </div>
                    `;
                }
                html += '</div></div>';
            }

            document.getElementById('mat-content').innerHTML = html;
            currentDocEntries = d.doc_source_entries || [];
            currentDocShowAll = false;
            renderDocEntriesGroup();
            materialsPanel.scrollIntoView({ behavior: 'smooth', block: 'start' });

            // 加载投研分析
            loadResearch(d.asset_id);
        }

        // ── 投研分析 ──
        let currentResearchAssetId = null;

        async function loadResearch (assetId) {
            currentResearchAssetId = assetId;
            document.getElementById('research-section').style.display = 'block';

            // 5 个接口并行加载，总耗时 = 最慢的那个
            const urls = {
                tokenomics: `/api/assets/${assetId}/tokenomics`,
                whitepaper: `/api/assets/${assetId}/whitepaper-summary`,
                unlocks: `/api/unlocks/${assetId}`,
                onchain: `/api/onchain/holder/${assetId}`,
                social: `/api/social/${assetId}`,
            };

            const promises = Object.entries(urls).map(function ([key, url]) {
                return fetchJSON(url, { timeout: 10000 })
                    .then(function (data) { return { key: key, ok: true, data: data }; })
                    .catch(function (e) { return { key: key, ok: false, error: e }; });
            });

            // 谁先回来谁先渲染，不用等全部完成
            promises.forEach(function (p) {
                p.then(function (res) {
                    // 切币了就不渲染旧数据
                    if (currentResearchAssetId !== assetId) return;

                    switch (res.key) {
                        case 'tokenomics':
                            if (res.ok && res.data.ok && res.data.data) {
                                renderTokenomics(res.data.data, res.data.meta);
                            } else {
                                setTokenomicsMissing();
                            }
                            break;
                        case 'whitepaper':
                            if (res.ok && res.data.ok && res.data.data && res.data.data.length > 0) {
                                renderWhitepaperSummary(res.data.data);
                            } else {
                                setWhitepaperMissing();
                            }
                            break;
                        case 'unlocks':
                            if (res.ok && res.data.ok && res.data.has_unlock_data && res.data.data) {
                                renderUnlocks(res.data.data);
                            } else {
                                setUnlocksMissing(res.data && res.data.message ? res.data.message : '');
                            }
                            break;
                        case 'onchain':
                            if (res.ok && res.data.ok && res.data.by_chain && Object.keys(res.data.by_chain || {}).length > 0) {
                                renderOnchainSnapshot(res.data);
                            } else {
                                setOnchainMissing();
                            }
                            break;
                        case 'social':
                            if (res.ok && res.data.ok && res.data.data) {
                                renderSocial(res.data.data);
                            } else {
                                setSocialMissing();
                            }
                            break;
                    }
                });
            });
        }

        function setTokenomicsMissing () {
            document.getElementById('tkm-indicator').className = 'status-indicator missing';
            document.getElementById('tkm-status').textContent = '暂无数据';
            document.getElementById('tkm-status').className = 'status-text missing';
            document.getElementById('tkm-run-btn').disabled = false;
            document.getElementById('tkm-detail').style.display = 'none';
        }

        // ── 白皮书摘要 ──
        function setWhitepaperMissing () {
            document.getElementById('wp-indicator').className = 'status-indicator missing';
            document.getElementById('wp-status').textContent = '暂无摘要';
            document.getElementById('wp-status').className = 'status-text missing';
            document.getElementById('wp-run-btn').disabled = false;
            document.getElementById('wp-detail').style.display = 'none';
        }

        function renderWhitepaperSummary (summaries) {
            const indicator = document.getElementById('wp-indicator');
            const statusEl = document.getElementById('wp-status');
            const detailEl = document.getElementById('wp-detail');
            const runBtn = document.getElementById('wp-run-btn');

            indicator.className = 'status-indicator ok';
            statusEl.textContent = `已提取 ${summaries.length} 份`;
            statusEl.className = 'status-text';
            runBtn.disabled = false;
            runBtn.textContent = '重新提取';

            let html = '';
            for (const s of summaries) {
                const conf = s.confidence != null ? (s.confidence * 100).toFixed(0) + '%' : 'N/A';
                const viewBtn = s.local_url
                    ? `<button type="button" class="view-pdf-btn" onclick="openPdfViewer('${s.local_url}', '${escapeHtml(s.file_name || 'whitepaper.pdf')}')">📖 查看PDF</button>`
                    : '';

                html += `<div class="wp-summary-card">`;
                html += `<div class="wp-summary-header">`;
                html += `<span class="wp-one-liner">${escapeHtml(s.one_liner || '')}</span>`;
                html += `<span class="wp-confidence">置信度: ${conf}</span>`;
                html += `</div>`;

                if (s.summary_short) {
                    html += `<div class="wp-section"><div class="wp-section-title">简介</div><div class="wp-section-content">${escapeHtml(s.summary_short)}</div></div>`;
                }

                // 问题与方案
                if (s.problem_statement || s.solution) {
                    html += `<div class="wp-two-col">`;
                    if (s.problem_statement) {
                        html += `<div class="wp-col"><div class="wp-col-title">🔴 问题</div><div class="wp-col-content">${escapeHtml(s.problem_statement)}</div></div>`;
                    }
                    if (s.solution) {
                        html += `<div class="wp-col"><div class="wp-col-title">🟢 方案</div><div class="wp-col-content">${escapeHtml(s.solution)}</div></div>`;
                    }
                    html += `</div>`;
                }

                if (s.core_mechanism) {
                    html += `<div class="wp-section"><div class="wp-section-title">⚙️ 核心机制</div><div class="wp-section-content">${escapeHtml(s.core_mechanism)}</div></div>`;
                }

                if (s.key_innovations && s.key_innovations.length > 0) {
                    html += `<div class="wp-section"><div class="wp-section-title">💡 关键创新</div><div class="wp-tags">`;
                    for (const inv of s.key_innovations) {
                        html += `<span class="wp-tag">${escapeHtml(inv)}</span>`;
                    }
                    html += `</div></div>`;
                }

                if (s.token_utility) {
                    html += `<div class="wp-section"><div class="wp-section-title">🪙 代币用途</div><div class="wp-section-content">${escapeHtml(s.token_utility)}</div></div>`;
                }

                if (s.team_info) {
                    html += `<div class="wp-section"><div class="wp-section-title">👥 团队</div><div class="wp-section-content">${escapeHtml(s.team_info)}</div></div>`;
                }

                if (s.risks && s.risks.length > 0) {
                    html += `<div class="wp-section"><div class="wp-section-title">⚠️ 风险</div><ul class="wp-list">`;
                    for (const r of s.risks) {
                        html += `<li>${escapeHtml(r)}</li>`;
                    }
                    html += `</ul></div>`;
                }

                html += `<div class="wp-actions">${viewBtn}</div>`;
                html += `</div>`;
            }

            detailEl.innerHTML = html;
            detailEl.style.display = 'block';
        }

        async function runWhitepaperExtract () {
            const assetId = currentResearchAssetId;
            if (!assetId) return;

            const btn = document.getElementById('wp-run-btn');
            btn.disabled = true;
            btn.textContent = '提取中...';
            document.getElementById('wp-status').textContent = '正在提取...';
            document.getElementById('wp-indicator').className = 'status-indicator pending';

            try {
                const res = await fetch(`/api/whitepaper/extract/${assetId}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ force: 0 })
                });
                const data = await res.json();
                if (data.ok && data.pending) {
                    // 轮询任务状态，进入终态后重新加载摘要（复用通用 waitForTask）
                    await waitForTask(data.task_id, 600000);
                    const d = await (await fetch(`/api/assets/${assetId}/whitepaper-summary`)).json();
                    if (d.ok && d.data && d.data.length > 0) {
                        renderWhitepaperSummary(d.data);
                    } else {
                        setWhitepaperMissing();
                    }
                }
            } catch (e) {
                document.getElementById('wp-status').textContent = '提取失败: ' + e.message;
            } finally {
                btn.disabled = false;
                btn.textContent = '提取白皮书摘要';
            }
        }

        function setOnchainStatus (cls, text) {
            document.getElementById('onchain-indicator').className = 'status-indicator ' + cls;
            document.getElementById('onchain-status').textContent = text;
            document.getElementById('onchain-status').className = 'status-text ' + (cls === 'missing' ? 'missing' : '');
        }

        function setOnchainMissing () {
            document.getElementById('onchain-indicator').className = 'status-indicator missing';
            document.getElementById('onchain-status').textContent = '暂无链上数据，点击按钮拉取';
            document.getElementById('onchain-status').className = 'status-text missing';
            document.getElementById('onchain-run-btn').textContent = '拉取链上数据';
            document.getElementById('onchain-run-btn').disabled = false;
            document.getElementById('onchain-detail').style.display = 'none';
        }

        function setSocialMissing () {
            document.getElementById('soc-indicator').className = 'status-indicator missing';
            document.getElementById('soc-status').textContent = '暂无社交热度数据，点击按钮拉取';
            document.getElementById('soc-status').className = 'status-text missing';
            document.getElementById('soc-run-btn').textContent = '拉取社交热度';
            document.getElementById('soc-run-btn').disabled = false;
            document.getElementById('soc-detail').style.display = 'none';
            document.getElementById('soc-force-link').style.display = 'none';
            document.getElementById('soc-error').style.display = 'none';
        }

        function renderSocial (d) {
            function fmtNum (v) {
                if (v == null) return '?';
                const n = Number(v);
                if (isNaN(n)) return String(v);
                if (Math.abs(n) >= 1e9) return (n / 1e9).toFixed(2) + 'B';
                if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(2) + 'M';
                if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(1) + 'K';
                return n.toLocaleString();
            }

            const indicator = document.getElementById('soc-indicator');
            const statusEl = document.getElementById('soc-status');
            const btn = document.getElementById('soc-run-btn');
            const detail = document.getElementById('soc-detail');
            const forceLink = document.getElementById('soc-force-link');
            const errEl = document.getElementById('soc-error');

            const score = d.score;
            const conf = d.confidence || '';
            const confColor = conf.startsWith('high') ? '#059669' : conf.startsWith('medium') ? '#d97706' : '#dc2626';
            const cacheLabel = d.from_cache ? '（缓存 ' + (d.fetched_at || '').slice(0, 16) + '）' : '';
            const noteSuffix = d.note ? ' [' + d.note + ']' : '';

            indicator.className = 'status-indicator success';
            statusEl.textContent = '综合热度 ' + (score != null ? score : '?') + ' / 100 — ' + (conf || '?') + cacheLabel + noteSuffix;
            statusEl.className = 'status-text';
            btn.textContent = '重新拉取';
            btn.disabled = false;
            btn.classList.remove('running');
            forceLink.style.display = 'inline';
            errEl.style.display = 'none';

            let html = '<div style="font-size:12px;line-height:1.6;margin-top:8px">';

            if (score != null) {
                html += '<div style="font-size:20px;font-weight:700;color:#111827">' + score +
                    '<span style="font-size:12px;color:#6b7280"> / 100</span>' +
                    ' <span style="font-size:12px;color:' + confColor + '">' + escapeHtml(conf) + '</span></div>';
            }

            const sd = d.score_detail || {};
            const dims = [['社区规模', sd.community], ['舆情情绪', sd.sentiment], ['趋势新闻', sd.trend], ['市场热度', sd.market]];
            for (const [name, val] of dims) {
                const v = val != null ? val : '缺失';
                const barW = val != null ? Math.round(val) : 0;
                html += '<div style="margin:2px 0">' + name + ': ' + v;
                if (val != null) {
                    html += ' <span style="display:inline-block;width:100px;height:6px;background:#e5e7eb;border-radius:3px;vertical-align:middle">' +
                        '<span style="display:inline-block;width:' + barW + 'px;height:6px;background:#7c3aed;border-radius:3px"></span></span>';
                }
                html += '</div>';
            }

            const cm = d.community || {};
            if (Object.keys(cm).length) {
                html += '<br><strong>── 社区规模 ──</strong><br>';
                if (cm.twitter_followers != null) html += 'Twitter: ' + fmtNum(cm.twitter_followers) + '<br>';
                if (cm.reddit_subscribers != null) html += 'Reddit: ' + fmtNum(cm.reddit_subscribers) + '<br>';
                if (cm.telegram_channel_user_count != null) html += 'Telegram: ' + fmtNum(cm.telegram_channel_user_count) + '<br>';
                if (cm.github_stars != null) html += 'GitHub Stars: ' + fmtNum(cm.github_stars) + '<br>';
            }

            const st = d.sentiment || {};
            if (st && Object.keys(st).length) {
                html += '<br><strong>── 实时舆情 ──</strong><br>';
                if (st.sentiment) html += '情绪: ' + escapeHtml(st.sentiment) + '<br>';
                if (st.sentiment_score != null) html += '情绪分: ' + st.sentiment_score + '<br>';
                if (st.bullish_ratio != null || st.bearish_ratio != null) {
                    html += '看涨/看跌: ' + (st.bullish_ratio != null ? st.bullish_ratio + '%' : '?') + ' / ' +
                        (st.bearish_ratio != null ? st.bearish_ratio + '%' : '?') + '<br>';
                }
                if (st.key_topics && st.key_topics.length) html += '热点主题: ' + st.key_topics.map(t => escapeHtml(t)).join('、') + '<br>';
                if (st.summary) html += '摘要: ' + escapeHtml(st.summary) + '<br>';
            }

            const tr = d.trend || {};
            const updates = tr.updates || [];
            const news = tr.news || [];
            if (tr.trending_rank != null || updates.length || news.length) {
                html += '<br><strong>── 趋势新闻 ──</strong><br>';
                if (tr.trending_rank != null) html += '全球热搜榜: 第 ' + tr.trending_rank + ' 名<br>';
                if (updates.length) {
                    html += '项目动态 (' + updates.length + '):<br>';
                    updates.slice(0, 5).forEach(u => {
                        html += '&nbsp;&nbsp;• ' + escapeHtml((u.text || '').slice(0, 80)) + '<br>';
                    });
                }
                if (news.length) {
                    html += '相关新闻 (' + news.length + '):<br>';
                    news.slice(0, 5).forEach(n => {
                        html += '&nbsp;&nbsp;• ' + escapeHtml((n.title || '').slice(0, 80)) + '<br>';
                    });
                }
            }

            const mk = d.market || {};
            if (Object.keys(mk).length) {
                html += '<br><strong>── 市场热度 ──</strong><br>';
                if (mk.price_usd != null) html += '价格: $' + Number(mk.price_usd).toLocaleString() + '<br>';
                if (mk.market_cap_usd != null) html += '市值: $' + fmtNum(mk.market_cap_usd) + '<br>';
                if (mk.total_volume_usd != null) html += '24h成交: $' + fmtNum(mk.total_volume_usd) + '<br>';
                if (mk.price_change_24h != null) html += '24h涨跌: ' + (mk.price_change_24h > 0 ? '+' : '') + mk.price_change_24h + '%<br>';
                if (mk.market_cap_rank != null) html += '市值排名: #' + mk.market_cap_rank + '<br>';
            }

            const m = d.methodology;
            if (m && Object.keys(m).length) {
                html += '<br><details><summary style="cursor:pointer;color:#6b7280;font-size:11px">📋 测算依据</summary>';
                html += '<div style="font-size:11px;color:#6b7280;margin-top:4px;padding:4px 8px;background:#f9fafb;border-radius:4px;max-height:300px;overflow:auto">';
                if (m.confidence) html += '<strong>置信度:</strong> ' + escapeHtml(m.confidence) + '<br>';
                if (m.data_sources && m.data_sources.length) html += '<strong>数据来源:</strong> ' + m.data_sources.map(s => escapeHtml(s)).join(', ') + '<br>';
                if (m.calculation_steps && m.calculation_steps.length) {
                    html += '<br><strong>计算过程:</strong><br>';
                    m.calculation_steps.forEach(s => { html += '&nbsp;&nbsp;' + escapeHtml(s) + '<br>'; });
                }
                html += '</div></details>';
            }

            html += '</div>';
            detail.innerHTML = html;
            detail.style.display = 'block';
        }

        async function querySocialHeat (forceRefresh) {
            if (!selectedAssetId) return;
            const btn = document.getElementById('soc-run-btn');
            const forceLink = document.getElementById('soc-force-link');
            const errEl = document.getElementById('soc-error');
            const origText = btn.textContent;

            btn.textContent = forceRefresh ? '⏳ 强制刷新中...' : '⏳ 拉取中...';
            btn.disabled = true;
            errEl.style.display = 'none';
            try {
                await runSocialTask(
                    '/api/social/query/' + selectedAssetId,
                    { force: forceRefresh ? 1 : 0 },
                    '拉取超时（4分钟），请稍后重试'
                );
            } catch (e) {
                errEl.textContent = '拉取失败: ' + e.message;
                errEl.style.display = 'block';
                document.getElementById('soc-status').textContent = '拉取失败: ' + e.message.slice(0, 60);
                document.getElementById('soc-status').className = 'status-text missing';
                btn.textContent = origText;
                forceLink.style.display = 'inline';
            }
            setTimeout(() => { btn.classList.remove('running'); btn.disabled = false; }, 3000);
        }

        async function runSocialTask (startUrl, body, timeoutMsg) {
            const startRes = await fetch(startUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const startData = await startRes.json();
            if (!startData.ok) throw new Error(startData.error || '启动失败');

            selectedTaskId = startData.task_id;
            loadTaskLog(startData.task_id);
            if (logPanelCollapsed) toggleLogPanel();
            loadTasks();
            await waitForTask(startData.task_id, 240000);

            const resultRes = await fetch('/api/tasks/' + startData.task_id + '/result');
            const resultData = await resultRes.json();
            if (resultData.pending) throw new Error(timeoutMsg);

            const result = resultData.result;
            if (resultData.ok && result && result.ok) {
                renderSocial(result.data);
                return;
            }
            throw new Error((result && result.error) || resultData.error || '未知错误');
        }

        function renderOnchainSnapshot (d) {
            const indicator = document.getElementById('onchain-indicator');
            const statusEl = document.getElementById('onchain-status');
            const btn = document.getElementById('onchain-run-btn');
            const detail = document.getElementById('onchain-detail');

            const byChain = d.by_chain || {};
            const chains = Object.keys(byChain);
            if (chains.length === 0) {
                setOnchainMissing();
                return;
            }

            let html = '<div style="font-size:12px;line-height:1.6;margin-top:8px">';
            html += '<strong>── 持仓集中度（快照）──</strong><br>';
            for (const chain of chains) {
                const snap = byChain[chain][0] || {};
                html += '<div style="margin:6px 0;padding:6px 8px;background:#1e222a;border-radius:6px">';
                html += '<strong>[' + escapeHtml(chain.toUpperCase()) + ']</strong>';
                if (snap.total_holders != null) html += ' <span style="color:#8a92a0">持币地址 ' + Number(snap.total_holders).toLocaleString() + '</span>';
                html += '<br>';
                html += onchainMetricRow('Top10', snap.top10_concentration, '#dc2626');
                html += onchainMetricRow('Top50', snap.top50_concentration, '#f59e0b');
                html += onchainMetricRow('Top100', snap.top100_concentration, '#3b82f6');
                if (snap.exchange_wallet_pct != null) html += '<span style="color:#8a92a0">交易所占比</span> ' + snap.exchange_wallet_pct + '%<br>';
                if (snap.holder_change_7d != null) html += '<span style="color:#8a92a0">7日地址变化</span> ' + (snap.holder_change_7d > 0 ? '+' : '') + snap.holder_change_7d + '<br>';
                if (snap.fetched_at) html += '<span style="color:#6b7280;font-size:11px">快照时间 ' + escapeHtml(snap.fetched_at.slice(0, 16)) + '</span>';
                html += '</div>';
            }
            html += '</div>';

            detail.innerHTML = html;
            detail.style.display = 'block';
            indicator.className = 'status-indicator success';
            statusEl.textContent = '已加载快照 (' + (d.symbol || '') + ')';
            statusEl.className = 'status-text';
            btn.textContent = '重新拉取链上数据';
            btn.disabled = false;
        }

        function setUnlocksMissing (message) {
            document.getElementById('ulk-indicator').className = 'status-indicator missing';
            document.getElementById('ulk-status').textContent = message || '暂无数据';
            document.getElementById('ulk-status').className = 'status-text missing';
            document.getElementById('ulk-run-btn').textContent = '拉取代币解锁数据';
            document.getElementById('ulk-run-btn').disabled = false;
            document.getElementById('ulk-detail').style.display = 'none';
            document.getElementById('ulk-force-link').style.display = 'none';
            document.getElementById('ulk-error').style.display = 'none';
        }

        function renderUnlocks (d) {
            const indicator = document.getElementById('ulk-indicator');
            const statusEl = document.getElementById('ulk-status');
            const btn = document.getElementById('ulk-run-btn');
            const detail = document.getElementById('ulk-detail');
            const forceLink = document.getElementById('ulk-force-link');
            const errEl = document.getElementById('ulk-error');

            indicator.className = 'status-indicator success';
            const ov = d.overview || {};
            const events = d.unlock_events || [];

            const sourceLabel = d.source_name || '缓存';
            const cacheLabel = '（' + (d.updated_at || '').slice(0, 16) + '）';
            const noteSuffix = d.note ? ' [' + d.note + ']' : '';
            statusEl.textContent = '已拉取 (' + events.length + ' 条解锁事件) — ' + sourceLabel + cacheLabel + noteSuffix;
            statusEl.className = 'status-text';
            btn.textContent = '重新拉取';
            btn.disabled = false;
            btn.classList.remove('running');
            forceLink.style.display = 'inline';
            errEl.style.display = 'none';

            let html = '<div style="font-size:12px;line-height:1.6;margin-top:8px">';

            // 抛压风险徽章（解锁 × 持仓集中度 × 流动性交叉评分）
            if (d.pressure && d.pressure.pressure_score != null) {
                const p = d.pressure;
                const riskMap = {
                    high: { bg: '#2a1517', border: '#dc2626', color: '#fca5a5', label: '高风险' },
                    medium: { bg: '#2a1f12', border: '#d97706', color: '#fbbf24', label: '中风险' },
                    low: { bg: '#12271f', border: '#059669', color: '#6ee7b7', label: '低风险' }
                };
                const rk = riskMap[p.risk_level] || riskMap.low;
                html += '<div style="margin:4px 0 8px;padding:6px 10px;border-radius:6px;font-size:12px;background:' + rk.bg + ';border:1px solid ' + rk.border + '">';
                html += '<strong style="color:' + rk.color + '">⚡ 抛压风险: ' + rk.label + ' (' + p.pressure_score + '分)</strong>';
                const parts = [];
                if (p.unlock_pct_30d != null) parts.push('未来30天解锁 ' + p.unlock_pct_30d + '%');
                if (p.unlock_pct_7d != null) parts.push('7天 ' + p.unlock_pct_7d + '%');
                if (p.next_unlock_date) parts.push('下次解锁 ' + escapeHtml(p.next_unlock_date));
                if (p.top10_concentration != null) parts.push('Top10集中 ' + p.top10_concentration + '%');
                if (parts.length) html += '<br><span style="color:#8a92a0">' + parts.join(' · ') + '</span>';
                html += '</div>';
            }

            // 审计 P0-3：流通比例只展示**裁决后的唯一口径**（CMC circulating / 总供应量），
            // 并带快照时间；源站自报的 released_pct / float_pct 与之冲突时不再并列展示，
            // 只在脚注里说明「弃用了哪些值、为什么」——原先三处数字打架且都无时间戳。
            const adj = d.supply_adjudication;
            if (adj && adj.circulating_pct != null) {
                html += '<strong>流通比例:</strong> ' + adj.circulating_pct + '%';
                if (adj.snapshot_time) {
                    html += ' <span style="color:#8a92a0;font-size:11px">（快照 ' +
                        escapeHtml(String(adj.snapshot_time).slice(0, 16)) + '）</span>';
                }
                html += '<br>';
            } else if (ov.released_pct != null) {
                html += '<strong>释放进度:</strong> ' + ov.released_pct + '%';
                if (ov.released_amount_str) html += ' (' + ov.released_amount_str + ' / ' + ov.total_amount_str + ')';
                html += '<br>';
            }
            if (ov.market_cap_str) html += '<strong>市值:</strong> ' + ov.market_cap_str + '<br>';
            if (ov.fdv_str) html += '<strong>FDV:</strong> ' + ov.fdv_str + '<br>';
            if (adj && adj.rejected_sources && adj.rejected_sources.length) {
                html += '<span style="color:#8a92a0;font-size:11px">ⓘ 已弃用源站自报口径：' +
                    escapeHtml(adj.rejected_sources.join('、')) + '（与「流通量 < 最大供应量」冲突）</span><br>';
            }

            if (ov.next_unlock_date) {
                html += '<strong>下一次解锁:</strong><br>';
                html += '&nbsp;&nbsp;日期: ' + ov.next_unlock_date + '<br>';
                if (ov.next_unlock_value_str) {
                    html += '&nbsp;&nbsp;价值: ' + escapeHtml(ov.next_unlock_value_str);
                    // 审计 P0-2：源站 Value 列低估数百倍，此处已是重算值 —— 标明口径
                    if (ov.next_unlock_value_basis) {
                        html += ' <span style="color:#8a92a0;font-size:11px">（' + escapeHtml(ov.next_unlock_value_basis) + '）</span>';
                    }
                    html += '<br>';
                }
                if (ov.next_unlock_pct != null) html += '&nbsp;&nbsp;占比: ' + ov.next_unlock_pct + '%<br>';
                if (ov.next_unlock_when) html += '&nbsp;&nbsp;时间: ' + ov.next_unlock_when + '<br>';
            }

            if (events.length > 0) {
                html += '<br><strong>近期解锁事件:</strong><br>';
                const futureEv = events.filter(e => e.is_upcoming).slice(0, 3);
                const pastEv = events.filter(e => !e.is_upcoming).slice(0, 3);
                for (const e of [...futureEv, ...pastEv]) {
                    const icon = e.is_upcoming ? '🔜' : '✅';
                    html += icon + ' ' + e.date + ' ' + (e.value_str || e.amount_str || '') + ' (' + (e.pct || '?') + '%)<br>';
                }
            }

            if (d.methodology && Object.keys(d.methodology).length > 0) {
                html += '<br><details><summary style="cursor:pointer;color:#6b7280;font-size:11px">📋 测算依据</summary>';
                html += '<div style="font-size:11px;color:#6b7280;margin-top:4px;padding:4px 8px;background:#f9fafb;border-radius:4px;max-height:300px;overflow:auto">';
                const m = d.methodology;
                if (m.confidence) {
                    const confColor = m.confidence.startsWith('high') ? '#059669' : m.confidence.startsWith('medium') ? '#d97706' : '#dc2626';
                    html += '<strong>置信度:</strong> <span style="color:' + confColor + '">' + m.confidence + '</span><br>';
                }
                if (m.data_sources && m.data_sources.length > 0) {
                    html += '<strong>数据来源:</strong> ' + m.data_sources.join(', ') + '<br>';
                }
                if (m.key_assumptions) {
                    html += '<br><strong>关键假设:</strong><br>';
                    const ka = m.key_assumptions;
                    if (ka.tge_date) html += '&nbsp;&nbsp;TGE: ' + ka.tge_date + '<br>';
                    if (ka.release_curve) html += '&nbsp;&nbsp;释放曲线: ' + ka.release_curve + '<br>';
                    if (ka.cliff_vesting_rules && typeof ka.cliff_vesting_rules === 'object') {
                        html += '&nbsp;&nbsp;解锁规则:<br>';
                        for (const [group, rule] of Object.entries(ka.cliff_vesting_rules)) {
                            html += '&nbsp;&nbsp;&nbsp;&nbsp;' + group + ': ' + rule + '<br>';
                        }
                    }
                }
                if (m.calculation_steps && m.calculation_steps.length > 0) {
                    html += '<br><strong>计算过程:</strong><br>';
                    for (const step of m.calculation_steps) {
                        html += '&nbsp;&nbsp;' + step + '<br>';
                    }
                }
                if (d.input_snapshot) {
                    html += '<br><strong>输入数据:</strong><br>';
                    const inp = d.input_snapshot;
                    // 价格/市值/FDV：只有数值才显示，字符串错误信息标红
                    const isNum = v => typeof v === 'number' && !isNaN(v);
                    if (isNum(inp.price_usd)) html += '&nbsp;&nbsp;价格: $' + inp.price_usd + '<br>';
                    else if (typeof inp.price_usd === 'string') html += '&nbsp;&nbsp;价格: <span style="color:#dc2626">' + escapeHtml(inp.price_usd) + '</span><br>';
                    if (isNum(inp.market_cap_usd)) html += '&nbsp;&nbsp;市值: $' + inp.market_cap_usd + '<br>';
                    else if (typeof inp.market_cap_usd === 'string') html += '&nbsp;&nbsp;市值: <span style="color:#dc2626">' + escapeHtml(inp.market_cap_usd) + '</span><br>';
                    if (isNum(inp.fdv_usd)) html += '&nbsp;&nbsp;FDV: $' + inp.fdv_usd + '<br>';
                    else if (typeof inp.fdv_usd === 'string') html += '&nbsp;&nbsp;FDV: <span style="color:#dc2626">' + escapeHtml(inp.fdv_usd) + '</span><br>';
                    if (isNum(inp.total_supply)) html += '&nbsp;&nbsp;总供应: ' + inp.total_supply + '<br>';
                    if (isNum(inp.max_supply)) html += '&nbsp;&nbsp;最大供应: ' + inp.max_supply + '<br>';
                    if (isNum(inp.circulating_supply)) html += '&nbsp;&nbsp;流通供应: ' + inp.circulating_supply + '<br>';
                    if (isNum(inp.confidence)) html += '&nbsp;&nbsp;数据置信度: ' + inp.confidence + '<br>';
                    // allocation 是对象/数组，格式化显示，避免 [object Object] 破坏排版
                    if (inp.allocation && typeof inp.allocation === 'object') {
                        html += '&nbsp;&nbsp;分配: <br>';
                        const alloc = inp.allocation;
                        if (Array.isArray(alloc)) {
                            alloc.forEach(a => {
                                const name = a.name || a.group || a.category || '未命名';
                                const pct = a.pct != null ? a.pct + '%' : (a.percentage != null ? a.percentage + '%' : '');
                                const amount = a.amount || a.tokens || '';
                                html += '&nbsp;&nbsp;&nbsp;&nbsp;• ' + escapeHtml(name) + (pct ? ': ' + pct : '') + (amount ? ' (' + escapeHtml(String(amount)) + ')' : '') + '<br>';
                            });
                        } else {
                            for (const [k, v] of Object.entries(alloc)) {
                                html += '&nbsp;&nbsp;&nbsp;&nbsp;• ' + escapeHtml(k) + ': ' + escapeHtml(typeof v === 'object' ? JSON.stringify(v) : String(v)) + '<br>';
                            }
                        }
                    }
                }
                html += '</div></details>';
            }

            html += '</div>';

            // 加入追踪按钮：自动带入下一个 upcoming 解锁事件
            const nextUpcoming = events.filter(e => e.is_upcoming)[0];
            const targetDate = nextUpcoming ? nextUpcoming.date : '';
            const targetPct = nextUpcoming ? (parseFloat(nextUpcoming.pct) || null) : null;
            const dateStr = parseUnlockDate(targetDate);
            html += '<button type="button" class="run-btn" style="margin-top:8px;font-size:12px" ' +
                'onclick="addToWatchlist(' + selectedAssetId + ', \'' + escapeHtml(dateStr) + '\', ' + (targetPct ?? 'null') + ')">' +
                '🔔 加入解锁追踪</button>';

            detail.innerHTML = html;
            detail.style.display = 'block';
        }

        function renderTokenomicsTables (tables) {
            if (!tables || tables.length === 0) return '';
            let h = '';
            tables.forEach((table) => {
                h += '<table style="width:100%;border-collapse:collapse;margin:6px 0;font-size:11px">';
                table.forEach((row, ri) => {
                    const tag = ri === 0 ? 'th' : 'td';
                    h += '<tr>';
                    row.forEach(cell => {
                        h += '<' + tag + ' style="border:1px solid #2a2f3a;padding:3px 6px;text-align:left;color:#e6e8eb">' + escapeHtml(cell) + '</' + tag + '>';
                    });
                    h += '</tr>';
                });
                h += '</table>';
            });
            return h;
        }

        // 基本面字段中文名（与 db_stats._FUND_TOKENOMICS_FIELDS 同清单，工单 SSOT-001）
        const TKM_FUND_LABELS = {
            total_supply: '总供应量', circulating_supply: '流通供应量', max_supply: '最大供应量',
            buy_tax_pct: '买入税', sell_tax_pct: '卖出税', tax_info: '税率说明',
            lp_locked: '流动性锁定', contract_renounced: '合约权限放弃', lp_lock_info: 'LP 锁定说明',
            allocation: '代币分配', emission_schedule: '释放计划', inflation_info: '通胀机制',
            burn_info: '销毁机制', governance_info: '治理', utility_info: '代币用途',
            github: 'GitHub 活跃度', defillama_tvl: '协议 TVL'
        };

        function renderTokenomics (t, meta) {
            const indicator = document.getElementById('tkm-indicator');
            const status = document.getElementById('tkm-status');
            const btn = document.getElementById('tkm-run-btn');
            const detail = document.getElementById('tkm-detail');

            indicator.className = 'status-indicator ok';
            status.textContent = '已提取';
            status.className = 'status-text ok';
            btn.textContent = '重新提取';
            btn.disabled = false;
            btn.classList.remove('running');

            // 置信度标签
            let confClass = 'tkm-conf-high';
            let confText = `置信度: ${((t.confidence || 0) * 100).toFixed(0)}%`;
            if (t.confidence < 0.7) { confClass = 'tkm-conf-low'; }
            else if (t.confidence < 0.85) { confClass = 'tkm-conf-mid'; }

            let html = '<div class="tkm-detail"><table>';

            if (t.total_supply) {
                html += `<tr><td>总量</td><td>${Number(t.total_supply).toLocaleString()}</td></tr>`;
            }
            if (t.circulating_supply) {
                html += `<tr><td>流通量</td><td>${Number(t.circulating_supply).toLocaleString()}</td></tr>`;
            }
            if (t.max_supply) {
                html += `<tr><td>最大供应</td><td>${Number(t.max_supply).toLocaleString()}</td></tr>`;
            }
            if (t.buy_tax_pct !== null || t.sell_tax_pct !== null) {
                const tax = [];
                if (t.buy_tax_pct !== null) tax.push(`买入 ${t.buy_tax_pct}%`);
                if (t.sell_tax_pct !== null) tax.push(`卖出 ${t.sell_tax_pct}%`);
                html += `<tr><td>税率</td><td>${tax.join(' / ')}</td></tr>`;
            }
            if (t.tax_info) {
                html += `<tr><td>税率说明</td><td>${escapeHtml(t.tax_info)}</td></tr>`;
            }
            if (t.contract_renounced !== null) {
                html += `<tr><td>合约放弃</td><td>${t.contract_renounced ? '✅ 是' : '❌ 否'}</td></tr>`;
            }
            if (t.lp_locked !== null) {
                html += `<tr><td>LP锁定</td><td>${t.lp_locked ? '✅ 是' : '❌ 否'}</td></tr>`;
            }
            if (t.lp_lock_info) {
                html += `<tr><td>LP说明</td><td>${escapeHtml(t.lp_lock_info)}</td></tr>`;
            }
            if (t.burn_info) {
                html += `<tr><td>销毁</td><td>${escapeHtml(t.burn_info)}</td></tr>`;
            }
            if (t.emission_schedule) {
                html += `<tr><td>释放计划</td><td>${escapeHtml(t.emission_schedule)}</td></tr>`;
            }
            if (t.governance_info) {
                html += `<tr><td>治理</td><td>${escapeHtml(t.governance_info)}</td></tr>`;
            }
            if (t.utility_info) {
                html += `<tr><td>用途</td><td>${escapeHtml(t.utility_info)}</td></tr>`;
            }
            if (t.inflation_info) {
                html += `<tr><td>通胀机制</td><td>${escapeHtml(t.inflation_info)}</td></tr>`;
            }
            html += '</table>';

            // 分配饼图
            if (t.allocation && t.allocation.length > 0) {
                html += '<div class="tkm-allocation"><strong style="font-size:11px;color:#6b7280">分配比例</strong>';
                const colors = ['#3b82f6', '#8b5cf6', '#ec4899', '#f59e0b', '#10b981', '#ef4444', '#6366f1', '#14b8a6'];
                t.allocation.forEach((a, i) => {
                    const pct = Number(a.pct || 0);
                    html += `<div style="margin:4px 0;display:flex;align-items:center;gap:8px;font-size:11px">
                        <span style="width:80px;color:#9ca3af">${escapeHtml(a.category)}</span>
                        <span style="flex:1"><div class="tkm-alloc-bar"><div class="fill" style="width:${pct}%;background:${colors[i % colors.length]}"></div></div></span>
                        <span style="width:40px;text-align:right;color:#e6e8eb">${pct}%</span>
                    </div>`;
                });
                html += '</div>';
            }

            // 协议收入（revenue）子板块
            const revenue = t.revenue || {};
            const revFaq = revenue.faq || [];
            const revTables = revenue.tables || [];
            if (revFaq.length > 0 || revTables.length > 0 || (revenue.text && revenue.text.trim())) {
                html += '<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;font-weight:600;color:#e6e8eb">💰 协议收入 (revenue)</summary>';
                html += '<div style="margin-top:6px;font-size:12px;line-height:1.6">';
                revFaq.forEach(f => {
                    html += '<div style="margin:6px 0"><strong>' + escapeHtml(f.q) + '</strong><br>' + escapeHtml(f.a) + '</div>';
                });
                html += renderTokenomicsTables(revTables);
                if (revenue.text && revenue.text.trim()) {
                    html += '<div style="margin-top:6px;font-size:11px;color:#9ca3af">原文文本：</div><div style="max-height:400px;overflow:auto;white-space:pre-wrap;color:#9ca3af;font-size:11px;margin-top:2px;border-left:2px solid #2a2f3a;padding-left:8px">' + escapeHtml(revenue.text) + '</div>';
                }
                html += '</div></details>';
            }

            // 估值（valuation）子板块
            const valuation = t.valuation || {};
            const valFaq = valuation.faq || [];
            const valTables = valuation.tables || [];
            if (valFaq.length > 0 || valTables.length > 0 || (valuation.text && valuation.text.trim())) {
                html += '<details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;font-weight:600;color:#e6e8eb">📈 代币估值 (valuation)</summary>';
                html += '<div style="margin-top:6px;font-size:12px;line-height:1.6">';
                valFaq.forEach(f => {
                    html += '<div style="margin:6px 0"><strong>' + escapeHtml(f.q) + '</strong><br>' + escapeHtml(f.a) + '</div>';
                });
                html += renderTokenomicsTables(valTables);
                if (valuation.text && valuation.text.trim()) {
                    html += '<div style="margin-top:6px;font-size:11px;color:#9ca3af">原文文本：</div><div style="max-height:400px;overflow:auto;white-space:pre-wrap;color:#9ca3af;font-size:11px;margin-top:2px;border-left:2px solid #2a2f3a;padding-left:8px">' + escapeHtml(valuation.text) + '</div>';
                }
                html += '</div></details>';
            }

            // 代币经济学相关图片（分配图/排放曲线等，提取时下载保存）
            if (t.chart_images && t.chart_images.length > 0) {
                html += '<div class="tkm-charts">';
                t.chart_images.forEach((img, i) => {
                    const fname = (img.file || '').split('/').pop();
                    if (!fname) return;
                    const src = `/api/tokenomics-images/${selectedAssetId}/${encodeURIComponent(fname)}`;
                    const label = img.label || `图表 ${i + 1}`;
                    html += `<figure style="margin:8px 0">
                        <img src="${src}" alt="${escapeHtml(label)}" loading="lazy"
                             style="max-width:100%;border-radius:8px;border:1px solid #2a2f3a;background:#111" />
                        <figcaption style="font-size:11px;color:#9ca3af;margin-top:4px">${escapeHtml(label)}</figcaption>
                    </figure>`;
                });
                html += '</div>';
            }

            html += `<span class="tkm-confidence ${confClass}">${confText}</span>`;
            if (t.extraction_notes) {
                html += `<div style="margin-top:8px;font-size:11px;color:#6b7280">${escapeHtml(t.extraction_notes)}</div>`;
            }
            if (t.source_urls && t.source_urls.length > 0) {
                html += '<div class="tkm-source">来源: ';
                t.source_urls.forEach((url, i) => {
                    html += `<a href="${escapeHtml(url)}" target="_blank">[${i + 1}]</a> `;
                });
                html += '</div>';
            }
            // 基本面覆盖与新鲜度（工单 SSOT-001）：卡片级缺失留痕，不在每字段旁堆徽标
            if (meta && meta.fields) {
                const cov = meta.coverage || {};
                const miss = (cov.missing || []).map(k => TKM_FUND_LABELS[k] || k);
                const staleCnt = Object.keys(meta.fields).filter(k => {
                    const f = meta.fields[k];
                    return f && (f.missing_reason === 'stale');
                }).length;
                const bits = [];
                if (cov.total) bits.push(`已采集 ${cov.present}/${cov.total} 项`);
                if (miss.length) bits.push('缺失：' + miss.join('、'));
                if (staleCnt > 0) bits.push('⚠️ 数据陈旧（超 180 天）');
                if (meta.assembled_at) bits.push('数据时点 ' + String(meta.assembled_at).slice(0, 10));
                if (bits.length) {
                    html += `<div style="margin-top:8px;font-size:11px;color:#6b7280;line-height:1.7">${escapeHtml(bits.join(' · '))}</div>`;
                }
            }
            html += '</div>';

            detail.innerHTML = html;
            detail.style.display = 'block';
        }

        function copyAllLinks () {
            // 复制全部文档入口链接（不受分页 25 条限制影响）
            const urls = (currentDocEntries || []).map(e => e.url).filter(u => u);
            if (urls.length === 0) {
                alert('没有可复制的链接');
                return;
            }
            const text = urls.join('\n');
            navigator.clipboard.writeText(text).then(() => {
                const btn = document.getElementById('copy-all-btn');
                btn.textContent = '✅ 已复制 ' + urls.length + ' 条链接';
                btn.classList.add('copied');
                setTimeout(() => {
                    btn.textContent = '📋 复制全部链接';
                    btn.classList.remove('copied');
                }, 2000);
            }).catch(() => {
                // fallback for older browsers
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.style.position = 'fixed';
                ta.style.left = '-9999px';
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                document.body.removeChild(ta);
                const btn = document.getElementById('copy-all-btn');
                btn.textContent = '✅ 已复制 ' + urls.length + ' 条链接';
                btn.classList.add('copied');
                setTimeout(() => {
                    btn.textContent = '📋 复制全部链接';
                    btn.classList.remove('copied');
                }, 2000);
            });
        }

        // ───────────────────────────────────────────────────────────
        // 一键查看 / 复制全部投研信息（仅展示 DB 中已有数据，不触发重新抓取）
        // ───────────────────────────────────────────────────────────
        function researchAssetLabel () {
            const sym = (document.getElementById('mat-symbol') || {}).textContent || '';
            const name = (document.getElementById('mat-name') || {}).textContent || '';
            return [sym, name].filter(s => (s || '').trim()).join(' ').trim() || '未知代币';
        }

        function _fmtNum (v) {
            if (v == null || v === '') return null;
            const n = Number(v);
            if (isNaN(n)) return String(v);
            if (Math.abs(n) >= 1e9) return (n / 1e9).toFixed(2) + 'B';
            if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(2) + 'M';
            if (Math.abs(n) >= 1e3) return (n / 1e3).toFixed(1) + 'K';
            return n.toLocaleString();
        }

        async function viewAllResearch () {
            if (!currentResearchAssetId) { alert('请先搜索并选择一个代币'); return; }
            const id = currentResearchAssetId;
            const statusEl = document.getElementById('research-view-status');
            const btn = document.getElementById('view-all-btn');
            btn.disabled = true;
            btn.textContent = '⏳ 加载中...';
            if (statusEl) statusEl.textContent = '';

            const sections = [
                {
                    title: '代币经济学',
                    url: `/api/assets/${id}/tokenomics`,
                    has: (d) => d && d.ok && d.data && Object.keys(d.data).length > 0,
                    render: (d) => renderTokenomics(d.data, d.meta),
                },
                {
                    title: '白皮书摘要',
                    url: `/api/assets/${id}/whitepaper-summary`,
                    has: (d) => d && d.ok && Array.isArray(d.data) && d.data.length > 0,
                    render: (d) => renderWhitepaperSummary(d.data),
                },
                {
                    title: '代币解锁测算',
                    url: `/api/unlocks/${id}`,
                    has: (d) => d && d.ok && d.has_unlock_data && d.data,
                    render: (d) => renderUnlocks(d.data),
                },
                {
                    title: '链上数据分析',
                    url: `/api/onchain/holder/${id}`,
                    has: (d) => d && d.ok && d.by_chain && Object.keys(d.by_chain).length > 0,
                    render: (d) => renderOnchainSnapshot(d),
                },
                {
                    title: '社交热度',
                    url: `/api/social/${id}`,
                    has: (d) => d && d.ok && d.data,
                    render: (d) => renderSocial(d.data),
                },
            ];

            let loaded = 0, empty = 0;
            await Promise.all(sections.map(async (s) => {
                try {
                    const res = await fetch(s.url);
                    const d = await res.json();
                    if (s.has(d)) { s.render(d); loaded++; }
                    else { empty++; }
                } catch (e) { empty++; }
            }));

            btn.disabled = false;
            btn.textContent = '📑 查看全部投研';
            if (statusEl) {
                statusEl.textContent = `已加载 ${loaded} 项投研信息` + (empty ? `，暂无 ${empty} 项` : '');
            }
        }

        async function _copyText (text) {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                await navigator.clipboard.writeText(text);
            } else {
                const ta = document.createElement('textarea');
                ta.value = text;
                ta.style.position = 'fixed';
                ta.style.left = '-9999px';
                document.body.appendChild(ta);
                ta.select();
                document.execCommand('copy');
                document.body.removeChild(ta);
            }
        }

        async function copyAllResearch () {
            if (!currentResearchAssetId) { alert('请先搜索并选择一个代币'); return; }
            const id = currentResearchAssetId;
            const btn = document.getElementById('copy-research-btn');
            const orig = btn.textContent;
            btn.disabled = true;
            btn.textContent = '⏳ 整理中...';
            try {
                const [tk, wp, ulk, onc, soc] = await Promise.all([
                    fetch(`/api/assets/${id}/tokenomics`).then(r => r.json()).catch(() => null),
                    fetch(`/api/assets/${id}/whitepaper-summary`).then(r => r.json()).catch(() => null),
                    fetch(`/api/unlocks/${id}`).then(r => r.json()).catch(() => null),
                    fetch(`/api/onchain/holder/${id}`).then(r => r.json()).catch(() => null),
                    fetch(`/api/social/${id}`).then(r => r.json()).catch(() => null),
                ]);

                const blocks = [];
                if (tk && tk.ok && tk.data && Object.keys(tk.data).length > 0)
                    blocks.push('【代币经济学】\n' + _buildTokenomicsText(tk.data));
                if (wp && wp.ok && Array.isArray(wp.data) && wp.data.length > 0)
                    blocks.push('【白皮书摘要】\n' + _buildWhitepaperText(wp.data));
                if (ulk && ulk.ok && ulk.has_unlock_data && ulk.data)
                    blocks.push('【代币解锁测算】\n' + _buildUnlocksText(ulk.data));
                if (onc && onc.ok && onc.by_chain && Object.keys(onc.by_chain).length > 0)
                    blocks.push('【链上数据分析】\n' + _buildOnchainText(onc));
                if (soc && soc.ok && soc.data)
                    blocks.push('【社交热度】\n' + _buildSocialText(soc.data));

                if (blocks.length === 0) {
                    alert('该代币暂无已提取的投研信息');
                    return;
                }
                const header = `【${researchAssetLabel()} 投研信息汇总】\n`;
                await _copyText(header + blocks.join('\n\n'));
                btn.textContent = '✅ 已复制 ' + blocks.length + ' 项投研信息';
            } catch (e) {
                alert('复制失败: ' + e.message);
            } finally {
                setTimeout(() => { btn.disabled = false; btn.textContent = orig; }, 2000);
            }
        }

        function _buildTokenomicsText (t) {
            const L = [];
            const line = (k, v) => { if (v !== null && v !== undefined && v !== '') L.push(`${k}: ${v}`); };
            line('总量', t.total_supply != null ? Number(t.total_supply).toLocaleString() : null);
            line('流通量', t.circulating_supply != null ? Number(t.circulating_supply).toLocaleString() : null);
            line('最大供应', t.max_supply != null ? Number(t.max_supply).toLocaleString() : null);
            const tax = [];
            if (t.buy_tax_pct !== null && t.buy_tax_pct !== undefined) tax.push(`买入 ${t.buy_tax_pct}%`);
            if (t.sell_tax_pct !== null && t.sell_tax_pct !== undefined) tax.push(`卖出 ${t.sell_tax_pct}%`);
            if (tax.length) L.push('税率: ' + tax.join(' / '));
            line('税率说明', t.tax_info);
            if (t.contract_renounced !== null && t.contract_renounced !== undefined) L.push('合约放弃: ' + (t.contract_renounced ? '是' : '否'));
            if (t.lp_locked !== null && t.lp_locked !== undefined) L.push('LP锁定: ' + (t.lp_locked ? '是' : '否'));
            line('LP说明', t.lp_lock_info);
            line('销毁', t.burn_info);
            line('释放计划', t.emission_schedule);
            line('通胀信息', t.inflation_info);
            line('治理', t.governance_info);
            line('用途', t.utility_info);
            if (t.allocation && t.allocation.length > 0) {
                L.push('分配比例:');
                t.allocation.forEach(a => {
                    const pct = a.pct != null ? a.pct + '%' : '';
                    L.push(`  - ${a.category || '未命名'}${pct ? ': ' + pct : ''}`);
                });
            }
            const rev = t.revenue || {};
            if (rev.faq && rev.faq.length) {
                L.push('协议收入(revenue):');
                rev.faq.forEach(f => L.push(`  Q: ${f.q}\n  A: ${f.a}`));
            }
            if (rev.text && rev.text.trim()) L.push('  原文: ' + rev.text.trim());
            const val = t.valuation || {};
            if (val.faq && val.faq.length) {
                L.push('代币估值(valuation):');
                val.faq.forEach(f => L.push(`  Q: ${f.q}\n  A: ${f.a}`));
            }
            if (val.text && val.text.trim()) L.push('  原文: ' + val.text.trim());
            line('置信度', t.confidence != null ? (Number(t.confidence) * 100).toFixed(0) + '%' : null);
            line('提取备注', t.extraction_notes);
            if (t.source_urls && t.source_urls.length) L.push('来源: ' + t.source_urls.join(' / '));
            return L.join('\n');
        }

        function _buildWhitepaperText (list) {
            return list.map(s => {
                const L = [];
                const conf = s.confidence != null ? (Number(s.confidence) * 100).toFixed(0) + '%' : 'N/A';
                L.push(`（置信度: ${conf}）`);
                if (s.one_liner) L.push('一句话: ' + s.one_liner);
                if (s.summary_short) L.push('简介: ' + s.summary_short);
                if (s.problem_statement) L.push('🔴 问题: ' + s.problem_statement);
                if (s.solution) L.push('🟢 方案: ' + s.solution);
                if (s.core_mechanism) L.push('⚙️ 核心机制: ' + s.core_mechanism);
                if (s.key_innovations && s.key_innovations.length) L.push('💡 关键创新: ' + s.key_innovations.join('、'));
                if (s.token_utility) L.push('🪙 代币用途: ' + s.token_utility);
                if (s.team_info) L.push('👥 团队: ' + s.team_info);
                if (s.risks && s.risks.length) L.push('⚠️ 风险:\n' + s.risks.map(r => '  - ' + r).join('\n'));
                return L.join('\n');
            }).join('\n\n');
        }

        function _buildUnlocksText (d) {
            const L = [];
            const ov = d.overview || {};
            const events = d.unlock_events || [];
            L.push(`（${events.length} 条解锁事件 — 来源 ${d.source_name || '缓存'}${(d.updated_at || '').slice(0, 16)}）`);
            if (d.pressure && d.pressure.pressure_score != null) {
                const p = d.pressure;
                const rkMap = { high: '高', medium: '中', low: '低' };
                L.push(`⚡ 抛压风险: ${rkMap[p.risk_level] || '低'} (${p.pressure_score}分)`);
                const parts = [];
                if (p.unlock_pct_30d != null) parts.push(`未来30天解锁 ${p.unlock_pct_30d}%`);
                if (p.unlock_pct_7d != null) parts.push(`7天 ${p.unlock_pct_7d}%`);
                if (p.next_unlock_date) parts.push(`下次解锁 ${p.next_unlock_date}`);
                if (p.top10_concentration != null) parts.push(`Top10集中 ${p.top10_concentration}%`);
                if (parts.length) L.push('  ' + parts.join(' · '));
            }
            // 审计 P0-3：与详情卡同口径 —— 只给裁决后的唯一流通比例（带快照时间）
            const adj = d.supply_adjudication;
            if (adj && adj.circulating_pct != null) {
                L.push(`流通比例: ${adj.circulating_pct}%` + (adj.snapshot_time ? ` (快照 ${String(adj.snapshot_time).slice(0, 16)})` : ''));
                if (adj.rejected_sources && adj.rejected_sources.length) {
                    L.push('  已弃用源站自报口径: ' + adj.rejected_sources.join('、'));
                }
            } else if (ov.released_pct != null) {
                L.push(`释放进度: ${ov.released_pct}%` + (ov.released_amount_str ? ` (${ov.released_amount_str} / ${ov.total_amount_str})` : ''));
            }
            if (ov.market_cap_str) L.push('市值: ' + ov.market_cap_str);
            if (ov.fdv_str) L.push('FDV: ' + ov.fdv_str);
            if (ov.next_unlock_date) {
                L.push('下一次解锁:');
                L.push('  日期: ' + ov.next_unlock_date);
                if (ov.next_unlock_value_str) L.push('  价值: ' + ov.next_unlock_value_str);
                if (ov.next_unlock_pct != null) L.push('  占比: ' + ov.next_unlock_pct + '%');
                if (ov.next_unlock_when) L.push('  时间: ' + ov.next_unlock_when);
            }
            if (events.length) {
                L.push('近期解锁事件:');
                const futureEv = events.filter(e => e.is_upcoming).slice(0, 3);
                const pastEv = events.filter(e => !e.is_upcoming).slice(0, 3);
                [...futureEv, ...pastEv].forEach(e => {
                    L.push(`  ${e.is_upcoming ? '🔜' : '✅'} ${e.date} ${e.value_str || e.amount_str || ''} (${e.pct != null ? e.pct : '?'}%)`);
                });
            }
            return L.join('\n');
        }

        function _buildOnchainText (d) {
            const L = [];
            L.push(`（${d.symbol || ''}）`);
            L.push('── 持仓集中度（快照）──');
            const byChain = d.by_chain || {};
            for (const chain of Object.keys(byChain)) {
                const snap = byChain[chain][0] || {};
                L.push(`[${chain.toUpperCase()}]`);
                if (snap.total_holders != null) L.push('  持币地址: ' + Number(snap.total_holders).toLocaleString());
                if (snap.top10_concentration != null) L.push('  Top10: ' + snap.top10_concentration + '%');
                if (snap.top50_concentration != null) L.push('  Top50: ' + snap.top50_concentration + '%');
                if (snap.top100_concentration != null) L.push('  Top100: ' + snap.top100_concentration + '%');
                if (snap.exchange_wallet_pct != null) L.push('  交易所占比: ' + snap.exchange_wallet_pct + '%');
                if (snap.holder_change_7d != null) L.push('  7日地址变化: ' + (snap.holder_change_7d > 0 ? '+' : '') + snap.holder_change_7d);
                if (snap.fetched_at) L.push('  快照时间: ' + String(snap.fetched_at).slice(0, 16));
            }
            return L.join('\n');
        }

        function _buildSocialText (d) {
            const L = [];
            const score = d.score;
            const conf = d.confidence || '';
            L.push(`综合热度 ${score != null ? score : '?'} / 100 — ${conf || '?'}${d.from_cache ? '（缓存 ' + String(d.fetched_at || '').slice(0, 16) + '）' : ''}`);
            const sd = d.score_detail || {};
            const dims = [['社区规模', sd.community], ['舆情情绪', sd.sentiment], ['趋势新闻', sd.trend], ['市场热度', sd.market]];
            dims.forEach(([name, val]) => L.push(`${name}: ${val != null ? val : '缺失'}`));
            const cm = d.community || {};
            if (Object.keys(cm).length) {
                L.push('── 社区规模 ──');
                if (cm.twitter_followers != null) L.push('  Twitter: ' + _fmtNum(cm.twitter_followers));
                if (cm.reddit_subscribers != null) L.push('  Reddit: ' + _fmtNum(cm.reddit_subscribers));
                if (cm.telegram_channel_user_count != null) L.push('  Telegram: ' + _fmtNum(cm.telegram_channel_user_count));
                if (cm.github_stars != null) L.push('  GitHub Stars: ' + _fmtNum(cm.github_stars));
            }
            const st = d.sentiment || {};
            if (st && Object.keys(st).length) {
                L.push('── 实时舆情 ──');
                if (st.sentiment) L.push('  情绪: ' + st.sentiment);
                if (st.sentiment_score != null) L.push('  情绪分: ' + st.sentiment_score);
                if (st.bullish_ratio != null || st.bearish_ratio != null) L.push('  看涨/看跌: ' + (st.bullish_ratio != null ? st.bullish_ratio + '%' : '?') + ' / ' + (st.bearish_ratio != null ? st.bearish_ratio + '%' : '?'));
                if (st.key_topics && st.key_topics.length) L.push('  热点主题: ' + st.key_topics.join('、'));
                if (st.summary) L.push('  摘要: ' + st.summary);
            }
            const tr = d.trend || {};
            const updates = tr.updates || [];
            const news = tr.news || [];
            if (tr.trending_rank != null || updates.length || news.length) {
                L.push('── 趋势新闻 ──');
                if (tr.trending_rank != null) L.push('  全球热搜榜: 第 ' + tr.trending_rank + ' 名');
                updates.slice(0, 5).forEach(u => L.push('  动态: ' + (u.text || '').slice(0, 80)));
                news.slice(0, 5).forEach(n => L.push('  新闻: ' + (n.title || '').slice(0, 80)));
            }
            const mk = d.market || {};
            if (Object.keys(mk).length) {
                L.push('── 市场热度 ──');
                if (mk.price_usd != null) L.push('  价格: $' + Number(mk.price_usd).toLocaleString());
                if (mk.market_cap_usd != null) L.push('  市值: $' + _fmtNum(mk.market_cap_usd));
                if (mk.total_volume_usd != null) L.push('  24h成交: $' + _fmtNum(mk.total_volume_usd));
                if (mk.price_change_24h != null) L.push('  24h涨跌: ' + (mk.price_change_24h > 0 ? '+' : '') + mk.price_change_24h + '%');
                if (mk.market_cap_rank != null) L.push('  市值排名: #' + mk.market_cap_rank);
            }
            return L.join('\n');
        }

        async function runAiClassify () {
            if (!selectedAssetId) return;
            const btn = document.getElementById('notebooklm-btn');
            const origText = btn.textContent;
            btn.textContent = '🤖 分类中...';
            btn.disabled = true;
            try {
                const res = await fetch('/api/assets/' + selectedAssetId + '/ai-classify', { method: 'POST' });
                const data = await res.json();
                if (!data.ok || !data.task_id) throw new Error(data.error || '启动失败');

                selectedTaskId = data.task_id;
                loadTaskLog(data.task_id);
                if (logPanelCollapsed) toggleLogPanel();
                loadTasks();
                await waitForTask(data.task_id, 300000);

                const resultRes = await fetch('/api/tasks/' + data.task_id + '/result');
                const resultData = await resultRes.json();
                if (resultData.pending) throw new Error('AI 精确分类超时，请稍后重试');
                if (!resultData.ok || !resultData.result || !resultData.result.ok) {
                    throw new Error((resultData.result && resultData.result.error) || resultData.error || '未知错误');
                }

                const d = resultData.result.data || {};
                if ((d.total || 0) === 0) {
                    alert('该币所有链接已精确分类，无需 AI 处理');
                } else {
                    alert('AI精确分类完成：成功 ' + (d.classified || 0) + ' 条，失败 ' + (d.failed || 0) + ' 条');
                }
                loadMaterials(selectedAssetId);
            } catch (e) {
                alert('请求失败: ' + e.message);
            }
            btn.textContent = origText;
            btn.disabled = false;
        }

        async function queryOnchainData () {
            if (!selectedAssetId) return;
            const btn = document.getElementById('onchain-run-btn');
            const detail = document.getElementById('onchain-detail');
            const indicator = document.getElementById('onchain-indicator');
            const statusEl = document.getElementById('onchain-status');
            const origText = btn.textContent;
            let succeeded = false;

            btn.textContent = '⏳ 查询中...';
            btn.disabled = true;
            try {
                // 启动后台任务（返回 task_id，实时日志见日志面板）
                const startRes = await fetch('/api/onchain/query/' + selectedAssetId, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ force: 0 }),
                });
                const startData = await startRes.json();
                if (!startData.ok) throw new Error(startData.error || '启动失败');

                selectedTaskId = startData.task_id;
                loadTaskLog(startData.task_id);
                if (logPanelCollapsed) toggleLogPanel();
                loadTasks();
                await waitForTask(startData.task_id, 240000);

                const resultRes = await fetch('/api/tasks/' + startData.task_id + '/result');
                const resultData = await resultRes.json();
                if (resultData.pending) throw new Error('链上数据查询超时（4分钟），请稍后重试');
                if (!resultData.ok || !resultData.result || !resultData.result.ok) {
                    throw new Error((resultData.result && resultData.result.error) || resultData.error || '未知错误');
                }

                const d = resultData.result.data;
                const fromCache = d.from_cache ? '缓存' : '实时';
                let html = '<div style="font-size:12px;line-height:1.6;margin-top:8px">';

                // _note 提示（如 Etherscan Pro 限制）
                if (d._note) {
                    html += '<div style="background:#fef3c7;color:#92400e;padding:4px 8px;border-radius:4px;margin-bottom:6px">' + d._note + '</div>';
                }

                let hasContent = false;

                // 持仓数据
                if (d.chains && Object.keys(d.chains).length > 0) {
                    hasContent = true;
                    html += '<strong>── 持仓集中度 ──</strong><br>';
                    for (const [chain, info] of Object.entries(d.chains)) {
                        html += '<div style="margin:6px 0;padding:6px 8px;background:#1e222a;border-radius:6px">';
                        html += '<strong>[' + escapeHtml(chain.toUpperCase()) + ']</strong>';
                        if (info.total_holders) html += ' <span style="color:#8a92a0">持币地址 ' + Number(info.total_holders).toLocaleString() + '</span>';
                        html += '<br>';
                        html += onchainMetricRow('Top10', info.top10_concentration, '#dc2626');
                        html += onchainMetricRow('Top50', info.top50_concentration, '#f59e0b');
                        html += onchainMetricRow('Top100', info.top100_concentration, '#3b82f6');
                        if (info.exchange_wallet_pct != null) html += '<span style="color:#8a92a0">交易所占比</span> ' + info.exchange_wallet_pct + '%<br>';
                        if (info.holder_change_7d != null) html += '<span style="color:#8a92a0">7日地址变化</span> ' + (info.holder_change_7d > 0 ? '+' : '') + info.holder_change_7d + '<br>';

                        // Top 持有者
                        const holders = info.top_holders || [];
                        if (holders.length) {
                            html += '<div style="margin-top:6px"><strong>Top ' + holders.length + ' 持有者</strong></div>';
                            holders.forEach((h, idx) => {
                                const rank = h.rank != null ? h.rank : (idx + 1);
                                const pct = h.share_pct != null ? Number(h.share_pct) : null;
                                const label = h.label ? '<span style="color:#f59e0b;font-size:11px;margin-left:4px">[' + escapeHtml(h.label) + ']</span>' : '';
                                html += '<div style="margin:4px 0">';
                                html += '<span style="display:inline-block;width:24px;color:#6b7280">' + rank + '</span>';
                                html += '<span style="font-family:monospace;font-size:12px;color:#e6e8eb">' + escapeHtml(shortAddr(h.address)) + '</span>' + label;
                                html += '<span style="float:right;font-size:12px;color:#e6e8eb">' + (pct != null ? pct + '%' : '?') + '</span>';
                                html += '<div style="margin-left:24px;margin-top:1px">' + onchainBar(pct, '#7c3aed') + '</div>';
                                html += '</div>';
                            });
                        }

                        // 持仓分层
                        const tiers = info.tier_distribution || [];
                        if (tiers.length) {
                            html += '<div style="margin-top:6px"><strong>持仓分层</strong></div>';
                            tiers.forEach(t => {
                                const pctSupply = t.pct_supply != null ? Number(t.pct_supply) : null;
                                html += '<div style="margin:3px 0">';
                                html += '<span style="display:inline-block;width:64px;color:#8a92a0">' + escapeHtml(t.tier || '') + '</span>';
                                html += '<span style="display:inline-block;width:48px;color:#6b7280;font-size:11px">' + (t.count != null ? Number(t.count).toLocaleString() : '?') + '</span>';
                                html += onchainBar(pctSupply, '#059669');
                                html += '<span style="font-size:12px;color:#e6e8eb">' + (pctSupply != null ? pctSupply + '%' : '?') + '</span>';
                                html += '</div>';
                            });
                        }

                        html += '</div>';
                    }
                }

                // 大额转账
                if (d.transfers && d.transfers.length > 0) {
                    hasContent = true;
                    html += '<br><strong>── 近7日大额转账 ──</strong><br>';
                    const alerts = d.transfers.filter(t => t.is_to_exchange);
                    if (alerts.length > 0) {
                        html += '<span style="color:#dc2626">转入交易所告警: ' + alerts.length + ' 笔</span><br>';
                    }
                    for (const tx of d.transfers.slice(0, 5)) {
                        const prefix = tx.is_to_exchange ? '<span style="color:#dc2626">⚠️</span> ' : '&nbsp;&nbsp;';
                        const val = tx.value_usd ? '$' + tx.value_usd.toLocaleString() : tx.value.toFixed(2);
                        html += prefix + tx.from_address.slice(0, 6) + '... → ' + tx.to_address.slice(0, 6) + '...  ' + val;
                        if (tx.to_exchange) html += '  [' + tx.to_exchange + ']';
                        html += '<br>';
                    }
                }

                if (!hasContent) {
                    html += '<span style="color:#8a92a0">暂无链上数据（可能无合约地址、需 API Pro 订阅、或该链近期无活动）</span><br>';
                }

                if (d.elapsed_ms) {
                    html += '<br><span style="color:#6b7280;font-size:11px">查询耗时: ' + d.elapsed_ms + 'ms</span>';
                }

                html += '</div>';
                detail.innerHTML = html;
                detail.style.display = 'block';
                indicator.className = 'status-indicator success';
                statusEl.textContent = '已拉取（来源:' + fromCache + ', ' + (d.symbol || '') + '）';
                succeeded = true;
                btn.textContent = '✅ 已查询';
                btn.classList.add('copied');
            } catch (e) {
                alert('请求失败: ' + e.message);
                btn.textContent = origText;
            }
            setTimeout(() => {
                btn.textContent = succeeded ? '重新拉取链上数据' : origText;
                btn.classList.remove('copied');
                btn.disabled = false;
            }, 3000);
        }

        async function runAiNoiseClean () {
            if (!selectedAssetId) return;
            const btn = document.getElementById('noise-clean-btn');
            const origText = btn.textContent;
            if (!confirm('确定对该资产执行 AI 噪声清理？\n将删除 AI 判定为噪声的 deep_crawl 链接。')) return;

            btn.textContent = '⏳ 清理中...';
            btn.disabled = true;
            try {
                const res = await fetch(`/api/assets/${selectedAssetId}/ai-noise-clean`, { method: 'POST' });
                const data = await res.json();
                if (!data.ok) {
                    const errMsg = data.error || '未知错误';
                    const stderrMsg = data.stderr ? ' | ' + data.stderr.slice(0, 200) : '';
                    alert('AI 噪声清理失败: ' + errMsg + stderrMsg);
                    btn.textContent = origText;
                    btn.disabled = false;
                    return;
                }

                const d = data.data || {};
                const s = d.summary || {};
                const parts = [];
                if (s.assets != null) parts.push('处理资产 ' + s.assets + ' 个');
                if (s.noise_links != null) parts.push('删除噪声 ' + s.noise_links + ' 条');
                if (s.kept_links != null) parts.push('保留 ' + s.kept_links + ' 条');
                if (s.checked != null) parts.push('已检查 ' + s.checked + ' 条');
                alert('AI 噪声清理完成。\n' + (parts.length ? parts.join('，') + '。' : ''));
                btn.textContent = '✅ 已清理';
                btn.classList.add('copied');
                loadMaterials(selectedAssetId);
            } catch (e) {
                alert('请求失败: ' + e.message);
                btn.textContent = origText;
            }
            setTimeout(() => { btn.textContent = origText; btn.classList.remove('copied'); btn.disabled = false; }, 3000);
        }

        async function queryUnlocksData (forceRefresh) {
            if (!selectedAssetId) return;
            const btn = document.getElementById('ulk-run-btn');
            const forceLink = document.getElementById('ulk-force-link');
            const errEl = document.getElementById('ulk-error');
            const origText = btn.textContent;

            btn.textContent = forceRefresh ? '⏳ 强制刷新中...' : '⏳ 爬取中...';
            btn.disabled = true;
            errEl.style.display = 'none';
            try {
                await runUnlocksTask(
                    '/api/unlocks/query/' + selectedAssetId,
                    { force: forceRefresh ? 1 : 0 },
                    '拉取超时（4分钟），请稍后重试'
                );
            } catch (e) {
                errEl.textContent = '拉取失败: ' + e.message;
                errEl.style.display = 'block';
                document.getElementById('ulk-status').textContent = '拉取失败: ' + e.message.slice(0, 60);
                document.getElementById('ulk-status').className = 'status-text missing';
                btn.textContent = origText;
                forceLink.style.display = 'inline';
            }
            setTimeout(() => { btn.classList.remove('running'); btn.disabled = false; }, 3000);
        }

        async function queryUnlocksByUrl (url) {
            await runUnlocksTask(
                '/api/unlocks/scrape-url/' + selectedAssetId,
                { url: url },
                '网址抓取超时（4分钟），请稍后重试'
            );
        }

        async function queryUnlocksAi () {
            await runUnlocksTask(
                '/api/unlocks/ai-estimate/' + selectedAssetId,
                {},
                'AI 测算超时（4分钟），请稍后重试'
            );
        }

        function promptForTokenomicsUrl () {
            return new Promise((resolve) => {
                const modal = document.getElementById('url-modal');
                const input = document.getElementById('url-input');
                if (!modal || !input) { resolve(null); return; }

                input.value = '';
                input.style.borderColor = '';
                modal.classList.add('active');
                input.focus();

                function cleanup () { modal.classList.remove('active'); }

                function resolveAi () { cleanup(); resolve(null); }

                function resolveUrl () {
                    const v = input.value.trim();
                    if (/^https?:\/\//i.test(v)) {
                        cleanup();
                        resolve(v);
                    } else {
                        input.style.borderColor = '#f87171';
                        input.focus();
                    }
                }

                document.getElementById('url-confirm-btn').onclick = resolveUrl;
                document.getElementById('url-ai-btn').onclick = resolveAi;
                input.onkeydown = function (e) {
                    if (e.key === 'Enter') resolveUrl();
                };
                modal.onclick = function (e) {
                    if (e.target === modal) resolveAi();
                };
            });
        }

        async function safeJson (res, url) {
            // 安全解析响应：先检查 HTTP 状态，再解析 JSON，避免 502「Bad Gateway」
            // 等非 JSON 响应被 res.json() 抛成晦涩的 "Unexpected token 'B'..."。
            if (!res.ok) {
                let detail = '';
                try { detail = (await res.text()).slice(0, 200); } catch (e) { }
                throw new Error(`服务器错误 ${res.status}${detail ? '（' + detail + '）' : ''}`);
            }
            const text = await res.text();
            try {
                return JSON.parse(text);
            } catch (e) {
                throw new Error('服务器返回异常响应: ' + text.slice(0, 200));
            }
        }

        async function runUnlocksTask (startUrl, body, timeoutMsg) {
            const startRes = await fetch(startUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const startData = await safeJson(startRes, startUrl);
            if (!startData.ok) throw new Error(startData.error || '启动失败');

            selectedTaskId = startData.task_id;
            loadTaskLog(startData.task_id);
            if (logPanelCollapsed) toggleLogPanel();
            loadTasks();
            await waitForTask(startData.task_id, 240000);

            const resultRes = await fetch('/api/tasks/' + startData.task_id + '/result');
            const resultData = await safeJson(resultRes, '/api/tasks/' + startData.task_id + '/result');
            if (resultData.pending) throw new Error(timeoutMsg);

            const result = resultData.result;
            if (resultData.ok && result && result.ok) {
                renderUnlocks(result.data);
                return;
            }

            // tokenomist 未收录：让用户输入 tokenomics 网址，未输入则改用 AI 测算
            if (result && result.needs_url) {
                const url = await promptForTokenomicsUrl();
                if (url) {
                    await queryUnlocksByUrl(url);
                } else {
                    await queryUnlocksAi();
                }
                return;
            }

            throw new Error((result && result.error) || resultData.error || '未知错误');
        }

        async function runTokenomicsExtract () {
            if (!currentResearchAssetId) return;
            const btn = document.getElementById('tkm-run-btn');
            btn.disabled = true;
            btn.classList.add('running');
            btn.textContent = '提取中...';

            try {
                await runTokenomicsTask(
                    '/api/tokenomics/query/' + currentResearchAssetId,
                    { force: 0 },
                    '提取超时（5分钟），请稍后重试'
                );
            } catch (e) {
                alert('提取失败: ' + e.message);
            }
            btn.disabled = false;
            btn.classList.remove('running');
            btn.textContent = '重新提取';
        }

        async function runTokenomicsTask (startUrl, body, timeoutMsg, maxWait = 360000) {
            const startRes = await fetch(startUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const startData = await safeJson(startRes, startUrl);
            if (!startData.ok) throw new Error(startData.error || '启动失败');

            selectedTaskId = startData.task_id;
            loadTaskLog(startData.task_id);
            if (logPanelCollapsed) toggleLogPanel();
            loadTasks();
            await waitForTask(startData.task_id, maxWait);

            const resultRes = await fetch('/api/tasks/' + startData.task_id + '/result');
            const resultData = await safeJson(resultRes, '/api/tasks/' + startData.task_id + '/result');
            if (resultData.pending) throw new Error(timeoutMsg);

            const result = resultData.result;
            if (resultData.ok && result && result.ok) {
                // 任务完成后从 DB 重新读取，避免 worker 闭包内回读竞态导致 result.data 为空
                try {
                    const d = await (await fetch('/api/assets/' + currentResearchAssetId + '/tokenomics')).json();
                    if (d.ok && d.data && Object.keys(d.data).length > 0) {
                        renderTokenomics(d.data, d.meta);
                        return;
                    }
                } catch (e) { /* 落到兜底分支用 result.data 渲染 */ }
                if (result.data && Object.keys(result.data).length > 0) {
                    renderTokenomics(result.data);
                } else {
                    renderTokenomics({});
                }
                return;
            }

            // tokenomics.com 未收录：询问用户提供网址，未提供则改用 AI 测算
            if (result && result.needs_url) {
                const url = await promptForTokenomicsUrl();
                if (url) {
                    await queryTokenomicsByUrl(url);
                } else {
                    await queryTokenomicsAi();
                }
                return;
            }

            throw new Error((result && result.error) || resultData.error || '未知错误');
        }

        async function queryTokenomicsByUrl (url) {
            await runTokenomicsTask(
                '/api/tokenomics/scrape-url/' + currentResearchAssetId,
                { url: url },
                '网址抓取超时（5分钟），请稍后重试'
            );
        }

        async function queryTokenomicsAi () {
            await runTokenomicsTask(
                '/api/tokenomics/ai/' + currentResearchAssetId,
                {},
                'AI 测算超时（10分钟），请稍后重试',
                660000
            );
        }

        async function waitForTask (taskId, maxWait = 300000) {
            const start = Date.now();
            while (Date.now() - start < maxWait) {
                await sleep(2000);
                let data;
                try {
                    const res = await fetch(`/api/tasks/${taskId}`);
                    data = await safeJson(res, `/api/tasks/${taskId}`);
                } catch (e) {
                    // 轮询请求暂时失败（如 502），任务仍在后台运行，忽略并继续等待
                    continue;
                }
                if (data.ok && data.task && data.task.status !== 'pending' && data.task.status !== 'running') {
                    return;
                }
            }
        }

        function sleep (ms) {
            return new Promise(resolve => setTimeout(resolve, ms));
        }

        function closeMaterials () {
            materialsPanel.classList.remove('visible');
            document.getElementById('research-section').style.display = 'none';
            selectedAssetId = null;
            currentResearchAssetId = null;
        }

        async function addManualEntry () {
            if (!selectedAssetId) return;
            const url = prompt('请输入官网链接（https://...）');
            if (!url || !url.trim()) return;
            const trimmed = url.trim();
            if (!trimmed.startsWith('http')) {
                alert('URL 必须以 http 开头');
                return;
            }
            try {
                const res = await fetch(`/api/assets/${selectedAssetId}/add_entry`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ url: trimmed }),
                });
                const data = await res.json();
                if (!data.ok) {
                    alert('添加失败: ' + (data.error || '未知错误'));
                    return;
                }
                if (data.data.entry_id) {
                    alert('已添加官网链接');
                } else {
                    alert('该链接已存在，未重复添加');
                }
                loadMaterials(selectedAssetId);
            } catch (e) {
                alert('请求失败: ' + e.message);
            }
        }

        async function fetchWithRetry (url, options, retries = 2, delayMs = 2000) {
            for (let i = 0; i <= retries; i++) {
                try {
                    const res = await fetch(url, options);
                    // 网关层 502/503/504 常是后端容器重启/抖动，自动重试
                    if (res.status >= 500 && i < retries) {
                        await new Promise(r => setTimeout(r, delayMs));
                        continue;
                    }
                    return res;
                } catch (e) {
                    if (i === retries) throw e;
                    await new Promise(r => setTimeout(r, delayMs));
                }
            }
        }

        async function reCrawlAsset () {
            if (!selectedAssetId) return;
            const btn = document.getElementById('recrawl-btn');
            if (!confirm('确定重新爬取该资产的所有文档链接？\n\n流程：B2→B3→B2→... 循环直到收敛\n最多 8 轮，后台执行，完成后自动提示。')) return;

            btn.disabled = true;
            btn.textContent = '⏳ 爬取中...';

            try {
                const startRes = await fetchWithRetry(`/api/assets/${selectedAssetId}/re-crawl-full`, { method: 'POST' });
                const startData = await startRes.json();
                if (!startData?.ok) throw new Error(startData?.error || `HTTP ${startRes.status}`);

                const startTime = Date.now();
                const MAX_WAIT = 15 * 60 * 1000; // 最多等 15 分钟
                while (true) {
                    if (Date.now() - startTime > MAX_WAIT) throw new Error('爬取超时（超过 15 分钟）');
                    await new Promise(r => setTimeout(r, 3000));
                    const stRes = await fetchWithRetry(`/api/assets/${selectedAssetId}/re-crawl-full/status`, {}, 2, 1000);
                    const stData = await stRes.json();
                    if (!stData?.ok) throw new Error(stData?.error || '状态查询失败');
                    if (!stData.pending) {
                        if (stData.not_started) continue; // 尚未开始（多 worker 状态同步），继续轮询
                        const result = stData.result || {};
                        if (!result.ok) throw new Error(result.error || '爬取失败');
                        const d = result.data || {};
                        const reset = d.reset || {};
                        let msg = `已清理 ${reset.deleted_crawl_links ?? 0} 条爬取产物、重置 ${reset.reset_seed_links ?? 0} 条种子入口。\n`;
                        const rounds = d.rounds || [];
                        msg += `共执行 ${rounds.length} 轮：\n`;
                        for (const r of rounds) {
                            const b2 = r.b2 || {};
                            const b3 = r.b3 || {};
                            msg += `  Round ${r.round}: B2 ${b2.ok ? 'OK' : 'FAIL'} (+${b2.new_docs || 0} docs) | B3 ${b3.ok ? 'OK' : 'FAIL'}\n`;
                        }
                        msg += `累计发现 ${d.total_discovered ?? 0} 条文档链接。`;
                        if (d.stopped_by_doc_limit) {
                            msg += '已达到 100 条上限，提前停止。';
                        }
                        msg += '\n请刷新资料面板查看新链接。';
                        alert(msg);
                        break;
                    }
                }

                btn.textContent = '🔄 重新爬取';
                btn.disabled = false;
                loadMaterials(selectedAssetId);
            } catch (e) {
                let msg = e.message || String(e);
                if (e instanceof SyntaxError && /Unexpected token|valid JSON/i.test(msg)) {
                    msg = '后端服务暂时无响应（网关返回了非 JSON 内容，通常是服务正在重启或超时），请稍后重试';
                }
                alert('操作失败: ' + msg);
                btn.textContent = '🔄 重新爬取';
                btn.disabled = false;
            }
        }

        function formatBytes (bytes) {
            if (!bytes) return '';
            if (bytes < 1024) return bytes + ' B';
            if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
            return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
        }

        // ── 操作 ──
        async function startTask (taskKey) {
            if (!confirm(`确定启动任务: ${taskKey} ?`)) return;
            try {
                const res = await fetch('/api/tasks/start', {
                    method: 'POST',
                    headers: opsHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({ task_key: taskKey })
                });
                const data = await res.json();
                if (data.ok) {
                    selectedTaskId = data.task_id;
                    if (logPanelCollapsed) toggleLogPanel();
                    loadTasks();
                } else {
                    alert('启动失败: ' + data.error);
                }
            } catch (e) {
                alert('启动失败: ' + e.message);
            }
        }

        async function stopTask (taskId) {
            if (!confirm('确定停止此任务?')) return;
            try {
                await fetch(`/api/tasks/${taskId}/stop`, { method: 'POST', headers: opsHeaders() });
                loadTasks();
            } catch (e) {
                alert('停止失败: ' + e.message);
            }
        }

        // ── 日志面板 ──
        let _logCache = { taskId: null, lines: [], maxLines: 1000 };

        async function loadTaskLog (taskId) {
            try {
                // 并行请求：日志 + 任务状态，减少串行延迟
                const [logRes, taskRes] = await Promise.all([
                    fetch(`/api/tasks/${taskId}/log?limit=500`),
                    fetch(`/api/tasks/${taskId}`)
                ]);
                const logData = await logRes.json();
                const taskData = await taskRes.json();
                if (!logData.ok) return;
                const logs = logData.logs || [];
                const panel = document.getElementById('log-content');
                const dot = document.getElementById('log-dot');
                const title = document.getElementById('log-title');
                const countEl = document.getElementById('log-count');

                const isRunning = taskData.ok && taskData.task && taskData.task.status === 'running';

                dot.className = 'dot' + (isRunning ? ' live' : '');
                title.textContent = `${taskData.ok ? taskData.task.name : '任务'} · 日志`;
                countEl.textContent = `${logs.length} 行`;

                if (logs.length === 0) {
                    panel.innerHTML = '<div class="empty">暂无日志输出</div>';
                    _logCache = { taskId, lines: [], maxLines: 1000 };
                    return;
                }

                // 切换任务 → 全量重建
                if (_logCache.taskId !== taskId) {
                    _logCache = { taskId, lines: [], maxLines: 1000 };
                    panel.innerHTML = '';
                }

                // 只追加新增的行（增量更新，避免全量重渲）
                const newLines = logs.slice(_logCache.lines.length);
                if (newLines.length > 0) {
                    const frag = document.createDocumentFragment();
                    for (let i = 0; i < newLines.length; i++) {
                        const div = document.createElement('div');
                        div.className = 'log-line';
                        div.textContent = newLines[i];
                        frag.appendChild(div);
                    }
                    panel.appendChild(frag);
                    _logCache.lines = logs;

                    // 裁剪到 maxLines（从头部删）
                    const children = panel.children;
                    if (children.length > _logCache.maxLines) {
                        const removeCount = children.length - _logCache.maxLines;
                        for (let i = 0; i < removeCount; i++) {
                            panel.removeChild(children[0]);
                        }
                    }
                }

                // 自动滚动到底部（用户没手动上滚时）
                const isAtBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80
                    || lastLogCount === 0;
                if (isAtBottom) {
                    panel.scrollTop = panel.scrollHeight;
                }
                lastLogCount = logs.length;
            } catch (e) {
                console.error('log error:', e);
            }
        }

        function toggleLogPanel () {
            const panel = document.getElementById('log-panel');
            logPanelCollapsed = !logPanelCollapsed;
            panel.classList.toggle('collapsed', logPanelCollapsed);
        }

        function clearLog () {
            document.getElementById('log-content').innerHTML = '<div class="empty">日志已清空（刷新后会重新加载）</div>';
        }

        // ── 任务进度 ──
        async function loadTaskProgress () {
            try {
                const res = await fetch('/api/task_progress', { headers: opsHeaders() });
                const data = await res.json();
                if (!data.ok) throw new Error(data.error);
                const items = data.data;
                const list = document.getElementById('progress-list');
                list.innerHTML = items.map(item => {
                    let barClass = '';
                    if (item.pct >= 90) barClass = ' near';
                    else if (item.pct < 30) barClass = ' low';
                    return `
                    <div class="progress-item">
                        <span class="prog-label">${escapeHtml(item.task)}</span>
                        <div class="prog-bar-wrap">
                            <div class="prog-bar-fill${barClass}" style="width:${item.pct}%"></div>
                        </div>
                        <span class="prog-nums">${item.done.toLocaleString()} / ${item.total.toLocaleString()} · 剩 ${item.remaining.toLocaleString()}</span>
                        <span class="prog-pct">${item.pct}%</span>
                    </div>`;
                }).join('');
            } catch (e) {
                console.error('task progress error:', e);
            }
        }

        // ── 解锁追踪列表 ──

        const UNLOCK_MONTHS = { Jan: 1, Feb: 2, Mar: 3, Apr: 4, May: 5, Jun: 6, Jul: 7, Aug: 8, Sep: 9, Oct: 10, Nov: 11, Dec: 12 };

        function parseUnlockDate (s) {
            if (!s) return '';
            if (/^\d{4}-\d{2}-\d{2}/.test(s)) return s.slice(0, 10);
            const m = String(s).match(/(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})/);
            if (m && UNLOCK_MONTHS[m[2]]) {
                return m[3] + '-' + String(UNLOCK_MONTHS[m[2]]).padStart(2, '0') + '-' + String(m[1]).padStart(2, '0');
            }
            return '';
        }

        let _watchlistOnly = false;
        function toggleWatchlistFilter (only) {
            _watchlistOnly = Boolean(only);
            loadWatchlist();
        }

        function _fmtUsdShort (v) {
            if (v == null) return '—';
            const n = Number(v);
            if (!Number.isFinite(n)) return '—';
            if (n >= 1e9) return '$' + (n / 1e9).toFixed(2) + 'B';
            if (n >= 1e6) return '$' + (n / 1e6).toFixed(1) + 'M';
            if (n >= 1e3) return '$' + (n / 1e3).toFixed(1) + 'K';
            return '$' + n.toFixed(0);
        }

        let _unlockSnapshotMode = false;

        async function loadWatchlist () {
            // 快照回看模式不请求实时数据，过期亦不回退（含 DOM 初始化竞态保护）
            if (_unlockSnapshotMode || new URLSearchParams(location.search).get('snap')) return;
            try {
                const res = await fetch('/api/watchlist?days=60&watchlist_only=' + (_watchlistOnly ? '1' : '0'));
                const data = await res.json();
                if (!data.ok) throw new Error(data.error);
                renderWatchlist(data.data || [], data.caliber_note || '');
            } catch (e) {
                document.getElementById('watchlist-content').innerHTML = window.P2
                    ? P2.failureBlock('解锁追踪', P2.lastOk('/api/watchlist'), 'loadWatchlist()')
                    : '<div class="no-data">加载失败: ' + escapeHtml(e.message) + '</div>';
            }
        }

        let _watchlistData = null;

        function renderWatchlist (items, caliberNote) {
            _watchlistData = { items: items || [], caliberNote: caliberNote || '', fetched_at: new Date().toISOString() };
            const box = document.getElementById('watchlist-content');
            const withVal = (items || []).filter(w => w.unlock_value_usd != null).length;
            const srcSet = [...new Set((items || []).map(w => w.source_code).filter(Boolean))];
            const bar = '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;' +
                'font-size:11px;color:#8a92a0;margin-bottom:8px;padding:6px 8px;background:#141821;border-radius:6px">' +
                '<span>' + escapeHtml(caliberNote || '与事件日历/高危同源 canonical 视图；手工追踪仅作备注与过滤')
                + ' · 金额覆盖 ' + withVal + '/' + (items || []).length + ' 条 · 来源 '
                + escapeHtml(srcSet.slice(0, 4).join(', ') || 'canonical')
                + ' · 同日多源（如 AIOZ）按 canonical 单值收敛，非缺数</span>' +
                '<span><button type="button" onclick="toggleWatchlistFilter(false)" style="background:' +
                (!_watchlistOnly ? '#2563eb' : 'transparent') + ';color:#fff;border:1px solid #374151;border-radius:4px;padding:2px 7px;cursor:pointer">全部近期解锁</button> ' +
                '<button type="button" onclick="toggleWatchlistFilter(true)" style="background:' +
                (_watchlistOnly ? '#2563eb' : 'transparent') + ';color:#fff;border:1px solid #374151;border-radius:4px;padding:2px 7px;cursor:pointer">仅看手工追踪</button></span></div>';
            if (!items || items.length === 0) {
                box.innerHTML = bar + '<div class="no-data">' +
                    (_watchlistOnly
                        ? '暂无手工追踪条目。可在「全部近期解锁」中查看全站解锁，或在资产库「代币解锁测算」中点击「🔔 加入解锁追踪」。'
                        : '近期 60 天暂无 canonical 解锁数据。') + '</div>';
                return;
            }
            // 排序：临近(approaching)最前，其次按解锁日期升序
            const sorted = [...items].sort((a, b) => {
                if (a.approaching !== b.approaching) return a.approaching ? -1 : 1;
                if (a.days_left != null && b.days_left != null) return a.days_left - b.days_left;
                return 0;
            });
            box.innerHTML = bar + '<div class="watchlist-grid">' + sorted.map(w => {
                const approaching = w.approaching;
                const overdue = w.overdue;
                let bg = 'background:#1a1d24';
                let border = '1px solid #2a2e37';
                let badge = '';
                if (approaching) { bg = 'background:#2a1a0f'; border = '1px solid #d97706'; badge = '<span style="background:#d97706;color:#fff;padding:2px 6px;border-radius:4px;font-size:11px">🔔 ' + w.days_left + '天后解锁</span>'; }
                if (overdue) { bg = 'background:#1f0f10'; border = '1px solid #dc2626'; badge = '<span style="background:#dc2626;color:#fff;padding:2px 6px;border-radius:4px;font-size:11px">已解锁</span>'; }
                const chg = w.change_pct;
                const chgHtml = chg == null
                    ? '<span style="color:#6b7280">—</span>'
                    : '<span style="color:' + (chg < 0 ? '#dc2626' : '#16a34a') + '">' + (chg > 0 ? '+' : '') + chg + '%</span>';
                const entryHtml = w.entry_price != null ? '$' + Number(w.entry_price).toLocaleString(undefined, { maximumFractionDigits: 6 }) : '—';
                const lastHtml = w.last_price != null ? '$' + Number(w.last_price).toLocaleString(undefined, { maximumFractionDigits: 6 }) : '—';
                const dateHtml = w.target_unlock_date || '—';
                const pctHtml = w.target_unlock_pct != null ? Number(w.target_unlock_pct).toFixed(2) + '%' : '—';
                const usdHtml = _fmtUsdShort(w.unlock_value_usd);
                const noteHtml = w.short_plan_note ? '<div style="font-size:11px;color:#9ca3af;margin-top:4px">📝 ' + escapeHtml(w.short_plan_note) + '</div>' : '';
                const trackHtml = w.tracked
                    ? '<div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:4px;font-size:11px;color:#9ca3af">' +
                      '<span>加入价: ' + entryHtml + '</span><span>现价: ' + lastHtml + '</span><span>涨跌: ' + chgHtml + '</span></div>'
                    : '';
                return `<div class="watchlist-item" style="${bg};${border};border-radius:8px;padding:10px 12px">
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                        <span><strong style="font-size:14px">${escapeHtml(w.symbol || '')}</strong> <span style="font-size:12px;color:#8a92a0">${escapeHtml(w.name || '')}</span></span>
                        ${w.tracked ? `<button type="button" onclick="removeFromWatchlist(${w.watch_id})" style="background:none;border:none;color:#9ca3af;cursor:pointer;font-size:14px" title="移出手工追踪">✕</button>` : ''}
                    </div>
                    <div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:6px;font-size:12px">
                        <span>解锁日: <strong>${escapeHtml(dateHtml)}</strong></span>
                        <span>金额: <strong>${usdHtml}</strong></span>
                        <span>占市值: <strong>${escapeHtml(pctHtml)}</strong></span>
                        <span style="color:#6b7280">来源: ${escapeHtml(w.source_code || 'canonical')}</span>
                    </div>
                    ${trackHtml}
                    ${badge ? '<div style="margin-top:6px">' + badge + '</div>' : ''}
                    ${noteHtml}
                </div>`;
            }).join('') + '</div>';
        }

        async function addToWatchlist (assetId, dateStr, pct) {
            if (!assetId) return;
            const note = prompt('加入追踪列表。请填写做空计划备注（可留空）:', '');
            if (note === null) return;
            try {
                const res = await fetch('/api/watchlist', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        asset_id: assetId,
                        short_plan_note: note,
                        target_unlock_date: dateStr || null,
                        target_unlock_pct: pct || null,
                    }),
                });
                const data = await res.json();
                if (!data.ok) { alert('加入失败: ' + (data.error || '未知错误')); return; }
                loadWatchlist();
            } catch (e) {
                alert('请求失败: ' + e.message);
            }
        }

        async function removeFromWatchlist (watchId) {
            if (!confirm('确认从追踪列表移除？')) return;
            try {
                const res = await fetch('/api/watchlist/' + watchId, { method: 'DELETE' });
                const data = await res.json();
                if (!data.ok) { alert('移除失败: ' + (data.error || '未知错误')); return; }
                loadWatchlist();
            } catch (e) {
                alert('请求失败: ' + e.message);
            }
        }

        // ── 可暂停定时器注册表：页面隐藏时统一停表，恢复时补一次最新数据 ──
        const _pausableTimers = [];
        const _visibilityResumeHooks = [];

        function pausableInterval (fn, ms) {
            const entry = {
                fn: fn,
                ms: ms,
                id: null,
                running: false,
                start: function () {
                    if (entry.running) return;
                    entry.running = true;
                    entry.id = setInterval(entry.fn, entry.ms);
                },
                stop: function () {
                    if (!entry.running) return;
                    clearInterval(entry.id);
                    entry.id = null;
                    entry.running = false;
                }
            };
            _pausableTimers.push(entry);
            if (!document.hidden) entry.start();
            return entry;
        }

        document.addEventListener('visibilitychange', function () {
            if (document.hidden) {
                _pausableTimers.forEach(function (t) { t.stop(); });
            } else {
                _pausableTimers.forEach(function (t) { t.start(); });
                _visibilityResumeHooks.forEach(function (fn) {
                    try { fn(); } catch (e) { console.error('visibility resume error:', e); }
                });
            }
        });

        // ── 初始化 ──
        loadTopCatalysts();
        loadWatchlist();
        // 任务系三项加载统一交给 MODULES.tasks（视口进入 / 导航点击触发），消除首屏重复调用
        _visibilityResumeHooks.push(function () { loadTopCatalysts(); });

        // 只在选中运行中任务时刷新日志（5s：降低 worker 占用，避免与搜索等 API 争抢，复现报告 P1-4）
        pausableInterval(function () {
            if (selectedTaskId) {
                fetch(`/api/tasks/${selectedTaskId}`).then(r => r.json()).then(d => {
                    if (d.ok && d.task) {
                        // 更新当前任务状态
                        const row = document.querySelector(`.task-row.active`);
                        if (row) {
                            const statusEl = row.querySelector('.status');
                            if (statusEl) {
                                statusEl.className = 'status ' + d.task.status;
                                statusEl.textContent = statusText(d.task.status);
                            }
                        }
                        // 运行中就刷新日志，完成了就停
                        if (d.task.status === 'running' || d.task.status === 'pending') {
                            loadTaskLog(selectedTaskId);
                        } else {
                            // 完成了刷新一次最终日志和列表
                            loadTaskLog(selectedTaskId);
                            loadTasks();
                            selectedTaskId = null;
                        }
                    }
                });
            }
        }, 5000);

        pausableInterval(loadTopCatalysts, 5 * 60 * 1000);  // 催化剂 5 分钟刷新一次
        // 原 setInterval(loadTaskProgress, 30000) 已移除：统一由 MODULES.tasks 的 30s 刷新承担

        // ── 添加代币弹窗逻辑 ──
        let selectedDsToken = null;
        let dsTokens = [];

        function openAddAssetModal () {
            document.getElementById('add-asset-modal').classList.add('active');
            selectedDsToken = null;
            dsTokens = [];
            document.getElementById('ds-search-input').value = '';
            document.getElementById('ds-results').innerHTML = '';
            document.getElementById('create-symbol').value = '';
            document.getElementById('create-name').value = '';
            document.getElementById('link-previews').innerHTML = '';
            switchAssetTab('ds');
            document.getElementById('create-asset-btn').disabled = false;
            document.getElementById('ds-search-btn').disabled = false;
        }

        function closeAddAssetModal () {
            document.getElementById('add-asset-modal').classList.remove('active');
        }



        // 观察列表操作
        async function toggleOpportunityWatch (assetId, symbol, btn) {
            if (!assetId) return;
            try {
                const res = await fetch('/api/opportunity/watchlist', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ asset_id: parseInt(assetId), symbol: symbol || '' })
                });
                const data = await res.json();
                if (data.ok) {
                    btn.textContent = data.watching ? '✅ 已观察' : '🔔 加入观察';
                    btn.style.background = data.watching ? '#065f46' : '#334155';
                } else {
                    btn.textContent = '❌ 失败';
                }
            } catch (e) {
                btn.textContent = '❌ 失败';
            }
        }

        // 点击遮罩关闭 + 观察按钮事件委托（DOM 未加载完成时跳过）
        document.addEventListener('DOMContentLoaded', function () {
            const modal = document.getElementById('add-asset-modal');
            if (modal) {
                modal.addEventListener('click', function (e) {
                    if (e.target === this) closeAddAssetModal();
                });
            }
            // P1：机会卡"加入观察"按钮事件委托
            document.body.addEventListener('click', function (e) {
                const btn = e.target.closest('.watch-btn');
                if (!btn) return;
                e.preventDefault();
                const assetId = btn.getAttribute('data-asset-id');
                const symbol = btn.getAttribute('data-symbol');
                toggleOpportunityWatch(assetId, symbol, btn);
            });
        });

        function switchAssetTab (tab) {
            document.getElementById('tab-ds').classList.toggle('active', tab === 'ds');
            document.getElementById('tab-manual').classList.toggle('active', tab === 'manual');
            document.getElementById('tab-ds-content').style.display = tab === 'ds' ? '' : 'none';
            document.getElementById('tab-manual-content').style.display = tab === 'manual' ? '' : 'none';
        }

        async function searchDexScreener () {
            const q = document.getElementById('ds-search-input').value.trim();
            if (!q) return;
            const resultsDiv = document.getElementById('ds-results');
            const btn = document.getElementById('ds-search-btn');
            btn.disabled = true;
            btn.textContent = '搜索中...';
            resultsDiv.innerHTML = '<div class="ds-loading">搜索 DexScreener 中...</div>';
            dsTokens = [];

            try {
                const res = await fetch('/api/dexscreener/search?q=' + encodeURIComponent(q));
                const data = await res.json();
                if (!data.ok) {
                    resultsDiv.innerHTML = '<div class="ds-empty">搜索失败: ' + escapeHtml(data.error) + '</div>';
                    return;
                }
                const tokens = data.tokens || [];
                dsTokens = tokens;
                if (tokens.length === 0) {
                    resultsDiv.innerHTML = '<div class="ds-empty">未找到匹配的代币，请尝试搜索合约地址</div>';
                    return;
                }
                resultsDiv.innerHTML = tokens.map((t, i) => {
                    const liq = t.liquidity_usd >= 1000000
                        ? '$' + (t.liquidity_usd / 1000000).toFixed(2) + 'M'
                        : '$' + t.liquidity_usd.toLocaleString();
                    const vol = t.volume_24h >= 1000000
                        ? '$' + (t.volume_24h / 1000000).toFixed(2) + 'M'
                        : '$' + t.volume_24h.toLocaleString();
                    const links = [];
                    (t.websites || []).forEach(w => {
                        links.push(`<a href="${escapeHtml(w.url)}" target="_blank" onclick="event.stopPropagation()">${escapeHtml(w.label || 'Website')}</a>`);
                    });
                    (t.socials || []).forEach(s => {
                        links.push(`<a href="${escapeHtml(s.url)}" target="_blank" onclick="event.stopPropagation()">${escapeHtml(s.type)}</a>`);
                    });
                    return `
                    <div class="ds-result-card" id="ds-card-${i}">
                        <div class="ds-header">
                            <span class="ds-name">${escapeHtml(t.name)}</span>
                            <span class="ds-symbol">${escapeHtml(t.symbol)}</span>
                        </div>
                        <div class="ds-meta">
                            <span>链: ${escapeHtml(t.chain_id)}</span>
                            <span>DEX: ${escapeHtml(t.dex_id)}</span>
                            <span>流动性: ${liq}</span>
                            <span>24h量: ${vol}</span>
                        </div>
                        ${links.length ? '<div class="ds-links">' + links.join(' · ') + '</div>' : ''}
                        <button type="button" class="ds-select-btn" onclick="selectDsToken(${i})">选择此代币</button>
                    </div>`;
                }).join('');
            } catch (e) {
                resultsDiv.innerHTML = '<div class="ds-empty">网络错误: ' + escapeHtml(e.message) + '</div>';
            } finally {
                btn.disabled = false;
                btn.textContent = '搜索';
            }
        }

        function selectDsToken (idx) {
            const cards = document.querySelectorAll('.ds-result-card');
            cards.forEach(c => c.classList.remove('selected'));
            const card = document.getElementById('ds-card-' + idx);
            if (card) card.classList.add('selected');

            const t = dsTokens[idx];
            if (!t) return;
            selectedDsToken = t;
            document.getElementById('create-symbol').value = t.symbol;
            document.getElementById('create-name').value = t.name;
            renderLinkPreviews(t);
            switchAssetTab('manual');
        }

        function renderLinkPreviews (token) {
            const container = document.getElementById('link-previews');
            const links = [];
            (token.websites || []).forEach(w => {
                links.push({ entry_type: 'official_website', url: w.url, label: w.label || '官网' });
            });
            (token.socials || []).forEach(s => {
                let entryType = 'other';
                if (s.type === 'twitter') entryType = 'other';
                if (s.type === 'telegram') entryType = 'other';
                if (s.type === 'github') entryType = 'github';
                links.push({ entry_type: entryType, url: s.url, label: s.type });
            });
            if (links.length === 0) {
                container.innerHTML = '<div style="font-size:12px;color:#8a92a0;padding:8px 0">DexScreener 未提供链接，可手动添加</div>';
                return;
            }
            container.innerHTML = '<div style="font-size:12px;color:#8a92a0;margin-bottom:6px">将自动添加以下链接：</div>' +
                links.map(l => `
                <div class="link-preview">
                    <span class="link-type">${escapeHtml(l.label)}</span>
                    <span style="word-break:break-all">${escapeHtml(l.url)}</span>
                </div>`).join('');
        }

        async function triggerDeepCrawl (assetId) {
            try {
                const res = await fetch(`/api/assets/${assetId}/deep_crawl`, { method: 'POST' });
                const data = await res.json();
                if (data.ok) {
                    console.log(`B2 deep crawl triggered for asset ${assetId}, pid=${data.data.pid}`);
                }
            } catch (e) {
                console.error('trigger deep crawl failed:', e);
            }
        }

        async function createAsset () {
            const symbol = document.getElementById('create-symbol').value.trim();
            const name = document.getElementById('create-name').value.trim();
            const assetType = document.getElementById('create-type').value;

            if (!symbol) { alert('请输入代币符号'); return; }
            if (!name) { alert('请输入代币名称'); return; }

            const links = [];
            if (selectedDsToken) {
                (selectedDsToken.websites || []).forEach(w => {
                    links.push({ entry_type: 'official_website', entry_url: w.url });
                });
                (selectedDsToken.socials || []).forEach(s => {
                    let entryType = 'other';
                    if (s.type === 'github') entryType = 'github';
                    links.push({ entry_type: entryType, entry_url: s.url });
                });
            }

            const btn = document.getElementById('create-asset-btn');
            btn.disabled = true;
            btn.textContent = '创建中...';

            try {
                const res = await fetch('/api/assets/create', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ symbol, name, asset_type: assetType, links }),
                });
                const data = await res.json();
                if (!data.ok) {
                    alert('创建失败: ' + (data.error || '未知错误'));
                    return;
                }
                const d = data.data;
                if (d.created) {
                    alert(`已创建代币 ${d.symbol}（${d.name}），已添加 ${d.entry_count} 条链接，正在触发深度爬取...`);
                    closeAddAssetModal();
                    selectedAssetId = d.asset_id;
                    loadMaterials(d.asset_id);
                    triggerDeepCrawl(d.asset_id);
                } else {
                    alert(d.message || '资产已存在');
                    closeAddAssetModal();
                    selectedAssetId = d.asset_id;
                    loadMaterials(d.asset_id);
                }
            } catch (e) {
                alert('创建失败: ' + e.message);
            } finally {
                btn.disabled = false;
                btn.textContent = '创建代币';
            }
        }

        // ── 赛道轮动热力图 ──
        const SECTOR_LABELS = {
            'l1': 'L1 公链', 'l2': 'L2 扩容', 'defi': 'DeFi 金融',
            'launchpad': 'Launchpad 打新',
            'meme': 'Meme 文化', 'gamefi': 'GameFi', 'ai': 'AI + 加密',
            'rwa': 'RWA 现实资产', 'stablecoin': '稳定币', 'cex_token': 'CEX 平台币',
            'derivatives': '衍生品', 'depin': 'DePIN', 'infra': '基础设施',
            'other': '其他'
        };

        // ── 每日变化榜 ──
        const DIFF_CATEGORY_LABELS = {
            'price_change_24h': '24h 涨跌幅',
            'volume_surge_24h': '成交量异动',
            'price_volume_surge': '量价齐升',
            'market_cap_mover': '市值变化榜',
            'sector_rotation': '板块轮动',
            'fund_flow': '资金流向',
            'unlock_7d': '解锁抛压',
            'tvl_surge_24h': 'TVL 增幅',
            'social_surge': '社交热度',
            'cmc_gainers_24h': 'CMC 涨幅榜',
            'cmc_losers_24h': 'CMC 跌幅榜',
            'whale_mover': '巨鲸筹码',
            'exchange_flow_24h': '交易所资金流',
            'derivatives_oi': 'OI 变动',
            'funding_rate_extreme': '资金费率',
            'liquidation_24h': '清算榜',
            'long_short_ratio': '多空比'
        };
        const DIFF_CATEGORY_TIP = {
            'price_change_24h': '按全市场 24 小时涨跌幅从大到小排序：左列为头部（涨得最多），右列为尾部（跌得最多）',
            'volume_surge_24h': '放量榜：按 24h 量/市值比（换手率）排序，左列为放量最显著；缩量榜：按 24h 成交量环比前一日降幅排序，右列为缩量最显著',
            'price_volume_surge': '涨幅前 50% 且 放量前 50% 的交集，按量价共振综合分排序：真正有资金推动的异动',
            'market_cap_mover': '按 24h 市值变动率绝对值排序（大资金进出），涨/跌各自从 1 起排名',
            'sector_rotation': '连续 3 天赛道强度排名前 5 的板块，搭配量价齐升领涨龙头：高确定性的板块轮动机会',
            'fund_flow': '资金流向榜：上层为赛道级资金净流入/净流出，下层为币种级大资金进出（以市值变动近似）',
            'unlock_7d': '按未来 7 天代币解锁抛压占流通市值比例排序：左列为抛压最大',
            'tvl_surge_24h': '按 24h 协议 TVL 环比增幅排序（DeFi 资金流入）',
            'social_surge': '按社交热度日环比增幅排序（需有前一日数据）',
            'cmc_gainers_24h': 'CMC 官方 24h 涨幅榜（覆盖全市场含新币）',
            'cmc_losers_24h': 'CMC 官方 24h 跌幅榜（覆盖全市场含新币）',
            'whale_mover': '链上持仓快照中鲸鱼地址 7d 持仓变动：左列为增持吸筹（up），右列为减持出货（down）· 取 |变动| 最大的链',
            'exchange_flow_24h': '按当日链上交易所充提净额排序：左列为净提币（囤币/吸筹），右列为净充值（潜在砸盘）· 已过滤 <3 个整点观测 / <$0.5M 噪声',
            'derivatives_oi': 'Coinglass 跨所聚合 OI 24h 变动：左列为 OI 增（杠杆/新仓入场），右列为 OI 减（去杠杆/平仓）· 取最新快照',
            'funding_rate_extreme': 'Coinglass Binance 最新资金费率极端值：左列为高正费率（多军拥挤/回调风险），右列为负费率（空军拥挤/轧空风险）· 仅看方向不看绝对值',
            'liquidation_24h': '按 24h 全所清算额排序：左列为多单爆仓占主导（下跌踩踏），右列为空单爆仓占主导（上涨轧空）',
            'long_short_ratio': 'Binance 大户持仓多空比（top_position_ratio，缺失回退全体账户）：左列为多空比高（>1，大户多单占优/拥挤看多），右列为低（<1，拥挤看空）· 每日 03:20 采集取最新快照'
        };
        const SECTOR_LABELS_SHORT = {
            'l1': 'L1', 'l2': 'L2', 'defi': 'DeFi', 'launchpad': 'Launchpad',
            'meme': 'Meme',
            'gamefi': 'GameFi', 'ai': 'AI', 'rwa': 'RWA',
            'stablecoin': '稳定币', 'cex_token': 'CEX',
            'derivatives': '衍生品', 'depin': 'DePIN', 'infra': '基础设施',
            'other': '其他'
        };
        const MCAP_TIER_LABELS = {
            'top10': 'TOP10', 'top100': 'TOP100',
            'top500': 'TOP500', 'top1000': 'TOP1000',
            'top3000': 'TOP3000'
        };
        let currentDiffCategory = 'price_change_24h';
        let selectedDiffSectors = [];   // 已选赛道，[] = 全部
        let selectedDiffTier = 'all';   // 当前市值分层：all / top10 / top100 / top500 / top1000

        // 高亮信号 asset_id 集合（用于变化榜标注 ⭐）
        let highlightAssetIdSet = new Set();

        // 资金流向数据缓存
        let fundFlowData = null;

        // 每日变化榜：当前查看的日期偏移（0=最新, 1=昨天, 3=3天前）
        let diffDateOffset = 0;
        let diffWatchlistOnly = false;
        let diffFilterNoise = false;
        // 高危信号币种集合（变化榜 ⚠️ 标记用）
        let riskSignalSymbols = new Set();
        // 高亮信号币种集合（变化榜 ⭐ 标记用）
        let highlightSignalSymbols = new Set();

        // 涨跌颜色惯例：red-up（A股：红涨绿跌，与 catalyst.html 统一） / green-up（国际：绿涨红跌）
        let diffColorScheme = localStorage.getItem('diffColorScheme') || 'red-up';
        function applyDiffColorScheme () {
            const sec = document.getElementById('daily-diff');
            if (!sec) return;
            sec.classList.toggle('scheme-red-up', diffColorScheme === 'red-up');
            const toggle = document.getElementById('diff-color-toggle');
            if (toggle) toggle.textContent = diffColorScheme === 'red-up' ? '🀄 红涨绿跌' : '🌐 绿涨红跌';
        }
        function toggleDiffColorScheme () {
            diffColorScheme = diffColorScheme === 'red-up' ? 'green-up' : 'red-up';
            localStorage.setItem('diffColorScheme', diffColorScheme);
            applyDiffColorScheme();
        }

        // 宏观速览条：稳定币总供给 + 净流（市场总水龙头）
        function _renderDiffMacro (sc) {
            if (!sc) return '';
            const fmtB = v => (v === null || v === undefined) ? '—' :
                (v >= 0 ? '+' : '') + Number(v).toFixed(2) + 'B';
            const up = diffColorScheme === 'red-up';  // 是否 A 股配色
            const posColor = up ? '#ef5350' : '#26a69a';  // 正(增/流入)颜色
            const negColor = up ? '#26a69a' : '#ef5350';  // 负(减/流出)颜色
            const colorOf = v => (v === null || v === undefined || v === 0) ? '#888' : (v > 0 ? posColor : negColor);
            const b = color => '<span style="color:' + color + ';font-weight:600">';
            const e = '</span>';
            return '' +
                '<div style="display:flex;flex-wrap:wrap;gap:6px 22px;align-items:center;' +
                'padding:8px 12px;margin:6px 0 2px;background:rgba(38,166,154,0.07);' +
                'border:1px solid rgba(38,166,154,0.25);border-radius:8px;font-size:12px;color:#bbb">' +
                '<span style="font-weight:700;color:#8fd3c7">💧 宏观速览</span>' +
                '<span>稳定币总供给 ' + b('#ddd') + fmtB(sc.total_supply_b) + e +
                ' <span style="color:#777">(' + (sc.date || '') + ')</span></span>' +
                '<span>1d 净流 ' + b(colorOf(sc.change_1d_b)) + fmtB(sc.change_1d_b) + e + '</span>' +
                '<span>7d 净流 ' + b(colorOf(sc.netflow_7d_b)) + fmtB(sc.netflow_7d_b) + e + '</span>' +
                '<span>30d 净流 ' + b(colorOf(sc.netflow_30d_b)) + fmtB(sc.netflow_30d_b) + e + '</span>' +
                (sc.total_7d_pct !== null && sc.total_7d_pct !== undefined
                    ? '<span>总供给 7d ' + b(colorOf(sc.total_7d_pct)) + (sc.total_7d_pct >= 0 ? '+' : '') + Number(sc.total_7d_pct).toFixed(2) + '%' + e + '</span>'
                    : '') +
                '<span style="color:#777;margin-left:auto">市场总水龙头：净流入=弹药积累（偏多），净流出=流动性收缩（偏空）</span>' +
                '</div>';
        }

        async function loadDailyDiff (isRefresh) {
            const content = document.getElementById('daily-diff-content');
            const dateEl = document.getElementById('daily-diff-date');
            const refreshBtn = document.getElementById('daily-diff-refresh');
            const captionEl = document.getElementById('daily-diff-caption');
            if (isRefresh && refreshBtn) {
                refreshBtn.disabled = true;
                refreshBtn.textContent = '刷新中…';
            }
            content.innerHTML = '<div class="hot-tokens-loading">加载中...</div>';
            try {
                // 组装查询参数
                const params = new URLSearchParams();
                if (selectedDiffSectors.length > 0) params.set('sectors', selectedDiffSectors.join(','));
                if (selectedDiffTier !== 'all') params.set('mcap_tiers', selectedDiffTier);
                if (diffDateOffset > 0) params.set('date_offset', diffDateOffset);
                if (diffWatchlistOnly) params.set('watchlist_only', 1);
                if (diffFilterNoise) params.set('filter_noise', 1);
                const qs = params.toString();
                const data = await fetchJSON('/api/daily-diff' + (qs ? '?' + qs : ''));
                if (!data.ok) {
                    content.innerHTML = '<div style="text-align:center;padding:20px;color:#ef5350;font-size:13px">加载失败：' + escapeHtml(data.error || '未知错误') + '<br><button type="button" onclick=\"loadDailyDiff(true)\" style=\"margin-top:8px;padding:6px 14px;background:#ef5350;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px\">重试</button></div>';
                    return;
                }
                if (!data.diff_date || !data.categories || Object.keys(data.categories).length === 0) {
                    content.innerHTML = '<div class="hot-tokens-loading">暂无数据（等待首次生成）</div>';
                    return;
                }

                const now = new Date();
                const hh = String(now.getHours()).padStart(2, '0');
                const mm = String(now.getMinutes()).padStart(2, '0');
                const offsetLabel = diffDateOffset === 0 ? '' :
                    diffDateOffset === 1 ? '　·　昨天' :
                        diffDateOffset === 3 ? '　·　3天前' :
                            '　·　' + diffDateOffset + '天前';
                dateEl.textContent = '数据日期: ' + data.diff_date + offsetLabel + '　·　更新于 ' + hh + ':' + mm;

                // 副标题动态反映实际可用的信号口径
                const cats = Object.keys(data.categories);
                const allCats = cats.concat(['fund_flow']);
                if (!allCats.includes(currentDiffCategory)) {
                    currentDiffCategory = cats[0];
                }
                if (captionEl) {
                    captionEl.textContent = '信号口径：' + cats.map(c => DIFF_CATEGORY_LABELS[c] || c).join(' / ');
                }

                let html = '';

                // ── 宏观速览条（稳定币总供给 = 市场总水龙头）──
                if (data.macro && data.macro.stablecoin) {
                    html += _renderDiffMacro(data.macro.stablecoin);
                }

                // ── 强势面板（连板/板块龙头/量价齐升）：仅最新日期视图展示 ──
                // streak_days 语义为「截至该日」，历史视图不展示以免与「当前强势」混淆
                if (diffDateOffset === 0) {
                    html += _renderStrongPanel(data);
                }

                // ── 市值分层 Tabs ──
                const tiers = data.available_tiers || [];
                if (tiers.length > 0) {
                    html += '<div class="diff-tier-tabs">';
                    html += '<div class="diff-tier-tab' + (selectedDiffTier === 'all' ? ' active' : '') + '" onclick="switchDiffTier(\'all\')">全部</div>';
                    tiers.forEach(t => {
                        const label = MCAP_TIER_LABELS[t] || t;
                        html += '<div class="diff-tier-tab' + (selectedDiffTier === t ? ' active' : '') + '" onclick="switchDiffTier(\'' + t + '\')">' + label + '</div>';
                    });
                    html += '</div>';
                }

                // ── 赛道过滤 Chips ──
                const sectors = data.available_sectors || [];
                if (sectors.length > 0) {
                    html += '<div class="diff-sector-chips">';
                    html += '<span class="diff-filter-label">赛道：</span>';
                    html += '<div class="diff-sector-chip' + (selectedDiffSectors.length === 0 ? ' active' : '') + '" onclick="toggleDiffSector(\'__all__\')">全部</div>';
                    sectors.forEach(s => {
                        const label = SECTOR_LABELS_SHORT[s] || s;
                        const active = selectedDiffSectors.includes(s) ? ' active' : '';
                        html += '<div class="diff-sector-chip' + active + '" onclick="toggleDiffSector(\'' + s + '\')">' + label + '</div>';
                    });
                    html += '</div>';
                }

                // ── 信号口径 Tabs ──
                html += '<div class="daily-diff-tabs">';
                cats.forEach(cat => {
                    const label = DIFF_CATEGORY_LABELS[cat] || cat;
                    const active = cat === currentDiffCategory ? ' active' : '';
                    html += '<div class="daily-diff-tab' + active + '" onclick="switchDiffCategory(\'' + cat + '\')">' + label + '</div>';
                });
                // 资金流向（独立 tab，不走 categories）
                const ffActive = currentDiffCategory === 'fund_flow' ? ' active' : '';
                html += '<div class="daily-diff-tab' + ffActive + '" onclick="switchDiffCategory(\'fund_flow\')">资金流向</div>';
                html += '</div>';

                // 资金流向：独立接口 + 两层结构
                if (currentDiffCategory === 'fund_flow') {
                    html += '<div id="fund-flow-container">加载中...</div>';
                    content.innerHTML = html;
                    loadFundFlow(data.diff_date);
                    return;
                }

                const catData = data.categories[currentDiffCategory];
                const upAll = catData.up || [];
                const downAll = catData.down || [];
                // P2 刀 2 / B2：非原生加密标的按 asset_class 隔离（与决策闸门同源，不做符号名单）
                const isNative = x => !window.P2 || P2.isCryptoNative(x);
                const upList = upAll.filter(isNative);
                const downList = downAll.filter(isNative);
                const isolated = [...upAll, ...downAll].filter(x => !isNative(x));
                const tip = escapeHtml(DIFF_CATEGORY_TIP[currentDiffCategory] || '');

                html += '<div class="daily-diff-grid">';

                // 根据当前信号口径动态生成左右两栏表头
                const upHeadMap = {
                    'price_change_24h': ['📈 涨幅榜', '全市场 Top（24h 涨幅最大）'],
                    'volume_surge_24h': ['📈 放量榜', '全市场 Top（成交量异动最大）'],
                    'price_volume_surge': ['🔥 量价齐升', '涨幅 + 放量双确认（共振得分）'],
                    'sector_rotation': ['🌀 板块轮动', '强势赛道 + 领涨龙头（高确定性）'],
                    'unlock_7d': ['🔓 抛压榜', '全市场 Top（未来 7d 解锁抛压最大）'],
                    'whale_mover': ['🐋 巨鲸吸筹', '7d 鲸鱼持仓增持 Top（up）'],
                    'exchange_flow_24h': ['🏦 净提币', '提币离场（囤币/吸筹）Top'],
                    'derivatives_oi': ['⚙️ OI 增加', '24h OI 增幅 Top（新仓/杠杆）'],
                    'funding_rate_extreme': ['🔥 高正费率', '多军拥挤（回调/反转风险）'],
                    'liquidation_24h': ['💥 多单爆仓', '下跌踩踏（多军集中爆仓）'],
                    'long_short_ratio': ['⚖️ 多占优', '大户持仓多空比 >1（拥挤看多）']
                };
                const downHeadMap = {
                    'price_change_24h': ['📉 跌幅榜', '全市场 Bottom（24h 跌幅最大）'],
                    'volume_surge_24h': ['📉 缩量榜', '全市场 Bottom（成交量异动最小）'],
                    'price_volume_surge': ['💤 低位盘整', '跌幅 + 缩量（资金不关注）'],
                    'sector_rotation': ['', ''],
                    'unlock_7d': ['🔒 轻压榜', '全市场 Bottom（未来 7d 解锁抛压最小）'],
                    'whale_mover': ['🐋 巨鲸出货', '7d 鲸鱼持仓减持 Top（down）'],
                    'exchange_flow_24h': ['🏦 净充值', '充币进所（潜在砸盘）Top'],
                    'derivatives_oi': ['⚙️ OI 减少', '24h OI 降幅 Top（去杠杆/平仓）'],
                    'funding_rate_extreme': ['❄️ 负费率', '空军拥挤（轧空风险）'],
                    'liquidation_24h': ['💥 空单爆仓', '上涨轧空（空军集中爆仓）'],
                    'long_short_ratio': ['⚖️ 空占优', '大户持仓多空比 <1（拥挤看空）']
                };
                const upHead = upHeadMap[currentDiffCategory] || ['📈 正向榜', '全市场 Top'];
                const downHead = downHeadMap[currentDiffCategory] || ['📉 负向榜', '全市场 Bottom'];

                // 判断当前 category 是否只有 up 列（如 unlock_7d、price_volume_surge、sector_rotation）
                const onlyUp = currentDiffCategory === 'unlock_7d'
                    || currentDiffCategory === 'price_volume_surge'
                    || currentDiffCategory === 'sector_rotation';
                const gridClass = onlyUp ? ' daily-diff-grid-single' : '';

                // 上涨/正向
                html += '<div class="daily-diff-col up">';
                html += '<h4 class="col-head" title="' + tip + '">' + upHead[0] + ' <span class="col-tip">' + upHead[1] + '</span></h4>';
                if (upList.length === 0) {
                    html += '<div style="color:#6b7280;font-size:12px">暂无数据</div>';
                } else if (currentDiffCategory === 'sector_rotation') {
                    // 板块轮动：按赛道分组展示
                    html += _renderSectorRotationGroups(upList);
                } else {
                    upList.slice(0, 10).forEach(item => {
                        html += _renderDiffItem(item, 'up', currentDiffCategory);
                    });
                }
                html += '</div>';

                // 下跌/负向（仅双列模式显示）
                if (!onlyUp) {
                    html += '<div class="daily-diff-col down">';
                    html += '<h4 class="col-head" title="' + tip + '">' + downHead[0] + ' <span class="col-tip">' + downHead[1] + '</span></h4>';
                    if (downList.length === 0) {
                        html += '<div style="color:#6b7280;font-size:12px">暂无数据</div>';
                    } else {
                        downList.slice(0, 10).forEach(item => {
                            html += _renderDiffItem(item, 'down', currentDiffCategory);
                        });
                    }
                    html += '</div>';
                }

                html += '</div>';
                if (isolated.length) {
                    const seen = new Set();
                    const rows = isolated.filter(x => {
                        const k = x.asset_id || x.symbol;
                        if (seen.has(k)) return false;
                        seen.add(k);
                        return true;
                    }).slice(0, 12).map(x =>
                        '<span class="p2-isolated-asset">' + escapeHtml(x.symbol) + (x.name ? ' ' + escapeHtml(x.name) : '')
                        + (window.P2 ? P2.assetClassBadge(x) : '') + '</span>'
                    ).join('');
                    html += '<div class="p2-isolated-zone"><b>关联非加密 / 代币化标的隔离区（' + isolated.length
                        + ' 条，与决策闸门同源按 asset_class 隔离，不参与加密异动结论）：</b>' + rows + '</div>';
                }
                content.innerHTML = html;
            } catch (e) {
                content.innerHTML = P2.failureBlock('每日变化榜', P2.lastOk('/api/daily-diff'), 'loadDailyDiff(true)');
            } finally {
                if (refreshBtn) {
                    refreshBtn.disabled = false;
                    refreshBtn.textContent = '刷新';
                }
            }
        }

        // ── 榜单数值单位映射 ──────────────────────────────────────────────
        // metric_value 语义随榜单不同，不能一律按百分比渲染：
        //   pct=百分比 / score=综合分 / usd=美元金额 / ratio=比值(倍) / rate=费率(需 4 位小数)
        const DIFF_VAL_UNIT = {
            price_volume_surge: 'score',
            sector_rotation: 'score',
            unlock_7d: 'usd',
            exchange_flow_24h: 'usd',
            liquidation_24h: 'usd',
            long_short_ratio: 'ratio',
            funding_rate_extreme: 'rate'
        };

        function _fmtUsdCompact (v) {
            const sign = v < 0 ? '-$' : '$';
            const a = Math.abs(v);
            if (a >= 1e9) return sign + (a / 1e9).toFixed(2) + 'B';
            if (a >= 1e6) return sign + (a / 1e6).toFixed(2) + 'M';
            if (a >= 1e3) return sign + (a / 1e3).toFixed(1) + 'K';
            return sign + a.toFixed(0);
        }

        function _formatDiffMetric (category, v) {
            if (v === null || v === undefined) return '-';
            switch (DIFF_VAL_UNIT[category]) {
                case 'score': return v.toFixed(1) + ' 分';
                case 'usd': return _fmtUsdCompact(v);
                case 'ratio': return v.toFixed(2) + 'x';
                case 'rate': return v.toFixed(4) + '%';
                default: return v.toFixed(2) + '%';
            }
        }

        // 渲染单条 diff 记录
        function _renderDiffItem (item, direction, category) {
            let val = '-';
            let valSign = '';
            if (item.metric_value !== null && item.metric_value !== undefined) {
                val = _formatDiffMetric(category, item.metric_value);
                const unit = DIFF_VAL_UNIT[category];
                valSign = (direction === 'up' && (unit === undefined || unit === 'rate')) ? '+' : '';
            }
            const rankLabel = direction === 'up' ? 'Top ' : 'Bottom ';
            const sector = item.primary_sector;
            const sectorLabel = sector ? (SECTOR_LABELS_SHORT[sector] || sector) : '';
            const tier = item.mcap_tier;
            const tierLabel = tier ? (MCAP_TIER_LABELS[tier] || tier) : '';

            let html = '';
            html += '<div class="diff-item ' + direction + '" title="榜单内排名第 ' + item.rank + '｜点击查看研报" onclick="window.open(\'/research/' + item.asset_id + '\', \'_blank\')">';
            html += '<span class="rank" title="榜单内排名（涨/跌方向各自从 1 起）">' + rankLabel + item.rank + '</span>';
            html += '<span class="symbol">';
            if (highlightAssetIdSet.has(Number(item.asset_id))) {
                html += '<span class="highlight-star" title="⭐ 高亮信号覆盖">⭐</span> ';
            }
            if (riskSignalSymbols.has(item.symbol.toUpperCase())) {
                html += '<span class="risk-badge" title="⚠️ 高危信号覆盖">⚠️</span> ';
            }
            html += escapeHtml(item.symbol) + (window.P2 ? P2.assetClassBadge(item) : '') + '</span>';
            html += '<span class="name">';
            if (item.chain) html += '<span class="chain-badge">' + escapeHtml(item.chain) + '</span>';
            html += escapeHtml(item.name || '');
            if (sectorLabel) html += '<span class="sector-tag">' + sectorLabel + '</span>';
            // 连续上榜标记（权威 N 日连板，由服务端 streak_days 提供；仅最新日期视图下显示）
            if (diffDateOffset === 0 && item.streak_days && item.streak_days >= 2) {
                const sdTitle = item.streak_start_ambiguous
                    ? '连续在榜 ' + item.streak_days + ' 天（起始 ' + (item.streak_first_date || '') + '，该日为榜单口径变更日，起点之前无可比数据）'
                    : '连续在榜 ' + item.streak_days + ' 天（起始 ' + (item.streak_first_date || '') + '）';
                html += '<span class="streak-badge" title="' + sdTitle + '">🔥' + item.streak_days + '天</span>';
                // streak_start_ambiguous：起点恰为榜单口径变更日，天数=口径年龄而非标的强度，
                // 事实仍成立（确实连续在榜 N 天）故保留角标，仅在 tooltip 显式说明不可比。
            }
            html += '</span>';
            html += '<span class="value">' + valSign + val + '</span>';
            html += '<span class="attr-btn" onclick="event.stopPropagation();showDiffAttribution(' + item.asset_id + ', \'' + category + '\', \'' + direction + '\')" title="查看异动归因">📋</span>';
            html += '</div>';
            return html;
        }

        // ── 变化榜强势面板（Tier 1）：从已加载的榜单数据本地派生，零新接口 / 零 AI / 零落库 ──
        const DIFF_STRONG_MIN_STREAK = 2;    // 连板榜入选门槛（天）
        const DIFF_STRONG_TOP_STREAK = 8;    // 连板榜展示条数
        const DIFF_STRONG_TOP_LEADER = 4;    // 板块龙头展示条数
        const DIFF_STRONG_TOP_SURGE = 5;     // 量价齐升展示条数

        // 连板榜：遍历全部类别/方向，取 streak_days>=门槛，按连板天数降序
        function _collectDiffStreaks (categories) {
            const rows = [];
            // 排除 streak_start_ambiguous（连板起点恰为榜单口径变更日，如 volume_surge_24h
            // 2026-09-08 由 top-20 扩到 top-40）：这类连板天数=口径年龄而非标的强度，
            // 跨标的比较无区分度，放进「强势榜」会把榜单灌成同一数值。
            Object.keys(categories).forEach(cat => {
                ['up', 'down'].forEach(dir => {
                    (categories[cat][dir] || []).forEach(item => {
                        if (window.P2 && !P2.isCryptoNative(item)) return;
                        const sd = item.streak_days || 1;
                        if (sd < DIFF_STRONG_MIN_STREAK) return;
                        if (item.streak_start_ambiguous) return;
                        rows.push({ item, cat, dir, sd });
                    });
                });
            });
            rows.sort((a, b) => b.sd - a.sd
                || (b.item.metric_value || 0) - (a.item.metric_value || 0));
            return rows;
        }

        // 板块轮动龙头：每个赛道取综合分最高的龙头，按分数降序
        function _collectRotationLeaders (categories) {
            const up = (categories.sector_rotation && categories.sector_rotation.up) || [];
            const best = {};
            up.forEach(item => {
                if (window.P2 && !P2.isCryptoNative(item)) return;
                const sector = item.primary_sector
                    || (item.detail && item.detail.primary_sector) || 'other';
                if (!best[sector] || (item.metric_value || 0) > (best[sector].metric_value || 0)) {
                    best[sector] = item;
                }
            });
            return Object.keys(best).map(s => best[s])
                .sort((a, b) => (b.metric_value || 0) - (a.metric_value || 0));
        }

        // 量价齐升：up 方向按综合分降序
        function _collectSurgeTop (categories) {
            const up = (categories.price_volume_surge && categories.price_volume_surge.up) || [];
            return up.filter(x => !window.P2 || P2.isCryptoNative(x))
                .sort((a, b) => (b.metric_value || 0) - (a.metric_value || 0));
        }

        function _renderStrongRow (assetId, symbol, metaHtml, valHtml, title) {
            return '<div class="strong-row" title="' + escapeHtml(title) + '" '
                + 'onclick="window.open(\'/research/' + assetId + '\', \'_blank\')">'
                + symbol + '<span class="strong-meta">' + metaHtml + '</span>'
                + valHtml + '</div>';
        }

        function _renderStrongPanel (data) {
            const cats = data.categories || {};
            const streaks = _collectDiffStreaks(cats);
            const leaders = _collectRotationLeaders(cats);
            const surges = _collectSurgeTop(cats);
            if (streaks.length === 0 && leaders.length === 0 && surges.length === 0) return '';

            let html = '<div class="diff-strong-panel">';
            html += '<div class="strong-panel-head">🏆 强势面板'
                + '<span class="strong-panel-sub">连板 / 板块龙头 / 量价齐升 · 由榜单数据本地派生</span></div>';
            html += '<div class="strong-panel-grid">';

            // ① 连板榜
            html += '<div class="strong-col">';
            html += '<div class="strong-col-head">🔥 连板榜<span>连续 ' + DIFF_STRONG_MIN_STREAK + '+ 天上榜</span></div>';
            if (streaks.length === 0) {
                html += '<div class="strong-empty">暂无连板标的</div>';
            } else {
                streaks.slice(0, DIFF_STRONG_TOP_STREAK).forEach(r => {
                    const catLabel = DIFF_CATEGORY_LABELS[r.cat] || r.cat;
                    const dirLabel = r.dir === 'up' ? '↑' : '↓';
                    const symbolHtml = '<span class="strong-badge">🔥' + r.sd + '天</span> '
                        + '<span class="strong-symbol">' + escapeHtml(r.item.symbol) + '</span>';
                    const meta = escapeHtml(catLabel) + ' ' + dirLabel;
                    const val = '<span class="strong-val ' + r.dir + '">'
                        + _formatDiffMetric(r.cat, r.item.metric_value) + '</span>';
                    const title = (r.item.name || r.item.symbol) + ' · ' + catLabel
                        + ' · 连续 ' + r.sd + ' 天（起始 ' + (r.item.streak_first_date || '') + '）';
                    html += _renderStrongRow(r.item.asset_id, symbolHtml, meta, val, title);
                });
            }
            html += '</div>';

            // ② 板块轮动龙头
            html += '<div class="strong-col">';
            html += '<div class="strong-col-head">🌀 板块龙头<span>各赛道综合分第一</span></div>';
            if (leaders.length === 0) {
                html += '<div class="strong-empty">暂无板块轮动数据</div>';
            } else {
                leaders.slice(0, DIFF_STRONG_TOP_LEADER).forEach(item => {
                    const sector = item.primary_sector
                        || (item.detail && item.detail.primary_sector) || 'other';
                    const sectorLabel = SECTOR_LABELS_SHORT[sector] || sector;
                    const consec = (item.detail && item.detail.consecutive_days)
                        || item.consecutive_days || 0;
                    const meta = escapeHtml(sectorLabel) + (consec ? ' · ' + consec + '天' : '');
                    const val = '<span class="strong-val up">' + _formatDiffMetric('sector_rotation', item.metric_value) + '</span>';
                    const title = (item.name || item.symbol) + ' · ' + sectorLabel + ' 龙头';
                    html += _renderStrongRow(item.asset_id,
                        '<span class="strong-symbol">' + escapeHtml(item.symbol) + '</span>',
                        meta, val, title);
                });
            }
            html += '</div>';

            // ③ 量价齐升 TOP
            html += '<div class="strong-col">';
            html += '<div class="strong-col-head">🔥 量价齐升<span>涨幅 + 放量双确认</span></div>';
            if (surges.length === 0) {
                html += '<div class="strong-empty">暂无量价共振数据</div>';
            } else {
                surges.slice(0, DIFF_STRONG_TOP_SURGE).forEach(item => {
                    const sector = item.primary_sector;
                    const sectorLabel = sector ? (SECTOR_LABELS_SHORT[sector] || sector) : '';
                    const meta = escapeHtml(sectorLabel || (item.name || ''));
                    const val = '<span class="strong-val up">' + _formatDiffMetric('price_volume_surge', item.metric_value) + '</span>';
                    const title = (item.name || item.symbol) + ' · 量价共振综合分';
                    html += _renderStrongRow(item.asset_id,
                        '<span class="strong-symbol">' + escapeHtml(item.symbol) + '</span>',
                        meta, val, title);
                });
            }
            html += '</div>';

            html += '</div></div>';
            return html;
        }

        // 显示异动归因弹窗
        async function showDiffAttribution (assetId, category, direction) {
            // 已有弹窗则先关闭
            _closeAttrModal();

            const overlay = document.createElement('div');
            overlay.className = 'attr-modal-overlay';
            overlay.id = 'attr-modal-overlay';
            overlay.onclick = function (e) {
                if (e.target === overlay) _closeAttrModal();
            };
            document.body.appendChild(overlay);

            const catLabel = DIFF_CATEGORY_LABELS[category] || category;
            const dirLabel = direction === 'up' ? '上涨 / 流入' : '下跌 / 流出';

            overlay.innerHTML = `
                <div class="attr-modal">
                    <div class="attr-modal-head">
                        <span class="attr-modal-title">📊 异动归因</span>
                        <button type="button" class="attr-modal-close" onclick="_closeAttrModal()">✕</button>
                    </div>
                    <div class="attr-modal-body" id="attr-modal-body">
                        <div style="text-align:center;color:#6b7280;padding:20px">加载中...</div>
                    </div>
                </div>
            `;

            try {
                const r = await fetch('/api/daily-diff/attribution?asset_id=' + assetId +
                    (diffDateOffset > 0 ? '&date_offset=' + diffDateOffset : ''));
                const data = await r.json();
                const body = document.getElementById('attr-modal-body');
                if (!body) return;

                if (!data.ok) {
                    body.innerHTML = '<div style="color:#ef4444;text-align:center;padding:20px">加载失败: ' + escapeHtml(data.error || '未知错误') + '</div>';
                    return;
                }

                let html = '';

                // 头部：币种 + 类别
                html += '<div style="margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid #2a3040">';
                html += '<div style="font-size:16px;font-weight:600;color:#fff;margin-bottom:4px">' +
                    escapeHtml(data.symbol || '') + ' — ' + catLabel + '（' + dirLabel + '）</div>';
                html += '<div style="font-size:11px;color:#6b7280">数据日期: ' + escapeHtml(data.diff_date || '') + '</div>';
                html += '</div>';

                // 1. 催化剂
                html += '<div class="attr-section">';
                html += '<div class="attr-section-title">📰 催化剂事件</div>';
                if (data.catalysts && data.catalysts.length > 0) {
                    data.catalysts.forEach(function (c) {
                        html += '<div class="attr-item">';
                        html += '<div class="attr-item-title">' + escapeHtml(c.title_cn || c.title || '无标题') + '</div>';
                        html += '<div class="attr-item-meta">';
                        if (c.category) html += '<span style="margin-right:8px">' + escapeHtml(c.category) + '</span>';
                        if (c.published_at) {
                            const d = new Date(c.published_at);
                            html += '<span>' + d.toLocaleDateString('zh-CN') + '</span>';
                        }
                        html += '</div>';
                        if (c.summary) html += '<div class="attr-item-summary">' + escapeHtml(c.summary) + '...</div>';
                        html += '</div>';
                    });
                } else {
                    html += '<div class="attr-empty">近 3 天无相关催化剂事件</div>';
                }
                html += '</div>';

                // 2. 解锁事件
                html += '<div class="attr-section">';
                html += '<div class="attr-section-title">🔓 解锁事件（近3天 + 未来7天）</div>';
                if (data.unlocks && data.unlocks.length > 0) {
                    data.unlocks.forEach(function (u) {
                        const valStr = u.value_usd != null
                            ? (u.value_usd >= 1e9 ? (u.value_usd / 1e9).toFixed(2) + 'B USD'
                                : u.value_usd >= 1e6 ? (u.value_usd / 1e6).toFixed(1) + 'M USD'
                                    : u.value_usd.toFixed(0) + ' USD')
                            : '—';
                        const pctStr = u.pct_supply != null ? '（' + u.pct_supply.toFixed(2) + '% 供给）' : '';
                        html += '<div class="attr-unlock-item">';
                        html += '<span class="attr-unlock-date">' + escapeHtml(u.unlock_date || '—') + '</span>';
                        html += '<span class="attr-unlock-value">$' + valStr + pctStr + '</span>';
                        html += '</div>';
                    });
                } else {
                    html += '<div class="attr-empty">近 10 天无相关解锁事件</div>';
                }
                html += '</div>';

                // 3. 大额转账（占位）
                html += '<div class="attr-section">';
                html += '<div class="attr-section-title">🐋 大额转账</div>';
                html += '<div class="attr-empty">链上大额转账监控接入中，敬请期待</div>';
                html += '</div>';

                // 底部：查看完整研报
                html += '<div style="margin-top:16px;padding-top:12px;border-top:1px solid #2a3040;text-align:right">';
                html += '<button type="button" style="background:#2563eb;color:#fff;border:none;padding:6px 14px;border-radius:6px;font-size:12px;cursor:pointer" ' +
                    'onclick="window.open(\'/research/' + assetId + '\', \'_blank\')">查看完整研报 →</button>';
                html += '</div>';

                body.innerHTML = html;
            } catch (e) {
                const body = document.getElementById('attr-modal-body');
                if (body) {
                    body.innerHTML = '<div style="color:#ef4444;text-align:center;padding:20px">加载失败: ' + escapeHtml(e.message) + '</div>';
                }
            }
        }

        function _closeAttrModal () {
            const o = document.getElementById('attr-modal-overlay');
            if (o) o.remove();
        }

        // 加载资金流向榜
        async function loadFundFlow (dateStr) {
            const container = document.getElementById('fund-flow-container');
            if (!container) return;
            try {
                const params = new URLSearchParams();
                if (dateStr) params.set('date', dateStr);
                if (diffDateOffset > 0 && !dateStr) params.set('date_offset', diffDateOffset);
                if (diffWatchlistOnly) params.set('watchlist_only', 1);
                if (diffFilterNoise) params.set('filter_noise', 1);
                const qs = params.toString();
                const r = await fetch('/api/daily-diff/fund-flow' + (qs ? '?' + qs : ''));
                const data = await r.json();
                if (!data.ok) {
                    container.innerHTML = '<div style="color:#6b7280;text-align:center;padding:20px">资金流向数据加载失败</div>';
                    return;
                }
                fundFlowData = data;
                container.innerHTML = _renderFundFlow(data);
            } catch (e) {
                container.innerHTML = '<div style="color:#6b7280;text-align:center;padding:20px">网络错误: ' + e.message + '</div>';
            }
        }

        // 渲染资金流向榜（赛道级 + 币种级 两层）
        function _renderFundFlow (data) {
            const sectors = data.sectors || { inflow: [], outflow: [] };
            const coins = data.coins || { inflow: [], outflow: [] };

            let html = '';

            // ── 第一层：赛道级 ──
            html += '<div class="fund-flow-layer">';
            html += '<div class="fund-flow-layer-head">';
            html += '<span class="ff-layer-title">🏛️ 赛道级资金流向</span>';
            html += '<span class="ff-layer-tip">以市值变动率近似净流入/流出</span>';
            html += '</div>';
            html += '<div class="daily-diff-grid">';

            // 左侧：流入赛道
            html += '<div class="daily-diff-col up">';
            html += '<h4 class="col-head">📈 资金流入 <span class="col-tip">市值增长最快的赛道</span></h4>';
            if (sectors.inflow.length === 0) {
                html += '<div style="color:#6b7280;font-size:12px">暂无数据</div>';
            } else {
                sectors.inflow.forEach(function (s, i) {
                    html += _renderSectorFlowItem(s, 'up', i + 1);
                });
            }
            html += '</div>';

            // 右侧：流出赛道
            html += '<div class="daily-diff-col down">';
            html += '<h4 class="col-head">📉 资金流出 <span class="col-tip">市值下降最快的赛道</span></h4>';
            if (sectors.outflow.length === 0) {
                html += '<div style="color:#6b7280;font-size:12px">暂无数据</div>';
            } else {
                sectors.outflow.forEach(function (s, i) {
                    html += _renderSectorFlowItem(s, 'down', i + 1);
                });
            }
            html += '</div>';

            html += '</div></div>';

            // ── 第二层：币种级 ──
            html += '<div class="fund-flow-layer">';
            html += '<div class="fund-flow-layer-head">';
            html += '<span class="ff-layer-title">💰 币种级大资金进出</span>';
            html += '<span class="ff-layer-tip">市值变动绝对值排序（大资金进出规模）</span>';
            html += '</div>';
            html += '<div class="daily-diff-grid">';

            // 左侧：流入币种
            html += '<div class="daily-diff-col up">';
            html += '<h4 class="col-head">📈 市值增长 <span class="col-tip">全市场 Top（大资金流入）</span></h4>';
            if (coins.inflow.length === 0) {
                html += '<div style="color:#6b7280;font-size:12px">暂无数据</div>';
            } else {
                coins.inflow.forEach(function (c) {
                    html += _renderFundCoinItem(c, 'up');
                });
            }
            html += '</div>';

            // 右侧：流出币种
            html += '<div class="daily-diff-col down">';
            html += '<h4 class="col-head">📉 市值缩水 <span class="col-tip">全市场 Top（大资金流出）</span></h4>';
            if (coins.outflow.length === 0) {
                html += '<div style="color:#6b7280;font-size:12px">暂无数据</div>';
            } else {
                coins.outflow.forEach(function (c) {
                    html += _renderFundCoinItem(c, 'down');
                });
            }
            html += '</div>';

            html += '</div></div>';

            return html;
        }

        // 渲染单条赛道资金流向
        function _renderSectorFlowItem (s, direction, rank) {
            const pct = s.mcap_change_1d_pct != null ? s.mcap_change_1d_pct : 0;
            const pctStr = (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%';
            const label = s.sector_label || s.sector_key || '未知';
            const leaders = s.leaders || [];
            const leaderStr = leaders.slice(0, 3).map(function (l) {
                return l.symbol;
            }).join(' · ');

            let html = '';
            html += '<div class="diff-item ' + direction + '">';
            html += '<span class="rank">Top ' + rank + '</span>';
            html += '<span class="symbol">' + escapeHtml(label) + '</span>';
            html += '<span class="name">';
            html += '<span class="sector-tag" style="margin:0">' + (s.coin_count || 0) + '币</span>';
            if (leaderStr) html += '<span style="margin-left:4px;color:#6b7280;font-size:10px">' + escapeHtml(leaderStr) + '</span>';
            html += '</span>';
            html += '<span class="value">' + pctStr + '</span>';
            html += '</div>';
            return html;
        }

        // 渲染单条币种资金流向
        function _renderFundCoinItem (c, direction) {
            const pct = c.metric_value != null ? c.metric_value : 0;
            const pctStr = (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%';
            const changeUsd = c.market_cap_change_usd;
            const changeUsdStr = changeUsd != null
                ? (Math.abs(changeUsd) >= 1e9 ? (Math.abs(changeUsd) / 1e9).toFixed(2) + 'B'
                    : Math.abs(changeUsd) >= 1e6 ? (Math.abs(changeUsd) / 1e6).toFixed(1) + 'M'
                        : Math.abs(changeUsd).toFixed(0))
                : '';
            const sector = c.primary_sector;
            const sectorLabel = sector ? (SECTOR_LABELS_SHORT[sector] || sector) : '';

            let html = '';
            html += '<div class="diff-item ' + direction + '" title="市值变动 $' + changeUsdStr + '｜点击查看研报" onclick="window.open(\'/research/' + c.asset_id + '\', \'_blank\')">';
            html += '<span class="rank">' + (direction === 'up' ? 'Top ' : 'Bottom ') + c.rank + '</span>';
            html += '<span class="symbol">';
            if (highlightAssetIdSet.has(Number(c.asset_id))) {
                html += '<span class="highlight-star" title="⭐ 高亮信号覆盖">⭐</span> ';
            }
            if (riskSignalSymbols.has((c.symbol || '').toUpperCase())) {
                html += '<span class="risk-badge" title="⚠️ 高危信号覆盖">⚠️</span> ';
            }
            html += escapeHtml(c.symbol || '?') + '</span>';
            html += '<span class="name">';
            if (sectorLabel) html += '<span class="sector-tag">' + sectorLabel + '</span>';
            if (changeUsdStr) html += '<span style="margin-left:4px;color:#6b7280;font-size:10px">$' + changeUsdStr + '</span>';
            html += '</span>';
            html += '<span class="value">' + pctStr + '</span>';
            html += '<span class="attr-btn" onclick="event.stopPropagation();showDiffAttribution(' + c.asset_id + ', \'market_cap_mover\', \'' + direction + '\')" title="查看异动归因">📋</span>';
            html += '</div>';
            return html;
        }

        // 板块轮动：按赛道分组渲染
        function _renderSectorRotationGroups (items) {
            // 按赛道分组（从 detail_json / primary_sector 里取赛道信息）
            const groups = {};
            items.forEach(item => {
                const sector = item.primary_sector || (item.detail && item.detail.primary_sector) || 'other';
                if (!groups[sector]) groups[sector] = [];
                groups[sector].push(item);
            });

            let html = '';
            // 按赛道内的最高得分排序（最强赛道排前面）
            const sortedSectors = Object.keys(groups).sort((a, b) => {
                const maxA = Math.max(...groups[a].map(i => i.metric_value || 0));
                const maxB = Math.max(...groups[b].map(i => i.metric_value || 0));
                return maxB - maxA;
            });

            sortedSectors.forEach(sector => {
                const sectorItems = groups[sector];
                const sectorLabel = SECTOR_LABELS_SHORT[sector] || sector;
                // 取第一个币的赛道元信息（同组都一样）
                const first = sectorItems[0];
                const detail = first.detail || first.detail_json || {};
                const consecDays = detail.consecutive_days || first.consecutive_days || 0;
                const rankTrend = detail.sector_rank_trend !== undefined ? detail.sector_rank_trend : 0;
                const bestRank = detail.sector_best_rank || first.sector_best_rank || '-';

                // 趋势图标
                let trendIcon = '';
                if (rankTrend > 0) trendIcon = ' <span style="color:#4ade80;font-size:10px">↗ 上升</span>';
                else if (rankTrend < 0) trendIcon = ' <span style="color:#f87171;font-size:10px">↘ 回落</span>';
                else trendIcon = ' <span style="color:#6b7280;font-size:10px">→ 稳定</span>';

                html += '<div class="rotation-sector-group">';
                html += '<div class="rotation-sector-head">';
                html += '<span class="rotation-sector-name">🔥 ' + sectorLabel + '</span>';
                html += '<span class="rotation-sector-meta">';
                html += '连续 ' + consecDays + ' 天 · 最佳第 ' + bestRank + ' 名';
                html += trendIcon;
                html += '</span>';
                html += '</div>';
                html += '<div class="rotation-leaders">';
                sectorItems.forEach((item, idx) => {
                    const isLeader = (item.detail && item.detail.leader_index === 1) || idx === 0;
                    const badge = isLeader
                        ? '<span class="leader-badge leader">龙头</span>'
                        : '<span class="leader-badge follower">次龙</span>';
                    let val = item.metric_value !== null && item.metric_value !== undefined
                        ? item.metric_value.toFixed(1) + ' 分'
                        : '-';

                    html += '<div class="diff-item up rotation-item" title="板块轮动综合得分 · 点击查看研报" onclick="window.open(\'/research/' + item.asset_id + '\', \'_blank\')">';
                    html += '<span class="rank">' + badge + '</span>';
                    html += '<span class="symbol">' + escapeHtml(item.symbol) + '</span>';
                    html += '<span class="name">';
                    html += escapeHtml(item.name || '');
                    html += '</span>';
                    html += '<span class="value" style="color:#fbbf24">' + val + '</span>';
                    html += '</div>';
                });
                html += '</div>';
                html += '</div>';
            });

            return html;
        }

        function switchDiffCategory (cat) {
            currentDiffCategory = cat;
            loadDailyDiff();
        }
        function switchDiffTier (tier) {
            selectedDiffTier = tier;
            loadDailyDiff();
        }
        function toggleDiffSector (sector) {
            if (sector === '__all__') {
                selectedDiffSectors = [];  // 全部 = 空数组
            } else {
                const idx = selectedDiffSectors.indexOf(sector);
                if (idx >= 0) {
                    selectedDiffSectors.splice(idx, 1);
                } else {
                    selectedDiffSectors.push(sector);
                }
            }
            loadDailyDiff();
        }
        function switchDiffDateOffset (offset) {
            diffDateOffset = offset;
            // 更新按钮状态
            const tabs = document.querySelectorAll('#diff-date-tabs .diff-date-tab');
            tabs.forEach(function (t) {
                const o = parseInt(t.getAttribute('data-offset'));
                t.classList.toggle('active', o === offset);
            });
            loadDailyDiff();
        }

        // 切换「自选」过滤
        function toggleDiffWatchlist () {
            diffWatchlistOnly = !diffWatchlistOnly;
            document.getElementById('diff-toggle-watchlist').classList.toggle('active', diffWatchlistOnly);
            loadDailyDiff();
        }

        // 切换「去噪」过滤
        function toggleDiffNoise () {
            diffFilterNoise = !diffFilterNoise;
            document.getElementById('diff-toggle-noise').classList.toggle('active', diffFilterNoise);
            loadDailyDiff();
        }

        async function loadSectorHeatmap () {
            const content = document.getElementById('sector-heatmap-content');
            content.innerHTML = '<div class="sector-heatmap-loading">加载中...</div>';

            try {
                const data = await fetchJSON('/api/market/sector-heatmap?limit=12');
                if (!data.ok) {
                    content.innerHTML = '<div style="text-align:center;padding:20px;color:#ef5350;font-size:13px">加载失败：' + escapeHtml(data.error || '未知错误') + '<br><button type="button" onclick=\"loadSectorHeatmap()\" style=\"margin-top:8px;padding:6px 14px;background:#ef5350;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px\">重试</button></div>';
                    return;
                }

                const sectors = data.sectors || [];
                if (!sectors.length) {
                    content.innerHTML = '<div class="sector-heatmap-loading">暂无数据</div>';
                    return;
                }

                let html = '<div class="sector-heatmap-grid">';
                const maxHeat = Math.max(...sectors.map(s => s.heat_score || 0), 1);
                sectors.forEach(s => {
                    const label = SECTOR_LABELS[s.sector] || s.sector;
                    const heatPct = Math.min(100, (s.heat_score || 0) / maxHeat * 100);
                    const change = s.avg_change_24h || 0;
                    const changeCls = change >= 0 ? 'change-up' : 'change-down';
                    const changeSign = change >= 0 ? '+' : '';
                    const top = s.top_token || {};
                    const topChange = top.change_24h || 0;
                    const topChangeSign = topChange >= 0 ? '+' : '';

                    // 热度颜色：从蓝到红渐变
                    const hue = 220 - heatPct * 2.2; // 220(蓝) → 0(红)
                    const barColor = `hsl(${hue}, 80%, 55%)`;
                    const scoreColor = `hsl(${hue}, 80%, 60%)`;

                    html += '<div class="sector-heat-card" onclick="filterHotBySector(\'' + escapeHtml(s.sector) + '\')">';
                    html += '<div class="heat-bar" style="background:' + barColor + ';opacity:' + (0.4 + heatPct / 100 * 0.6) + '"></div>';
                    html += '<div class="heat-score" style="color:' + scoreColor + '">' + (s.heat_score || 0).toFixed(0) + '</div>';
                    html += '<div class="sec-name">' + escapeHtml(label) + '</div>';
                    html += '<div class="sec-stats">';
                    html += '<div>上榜代币: ' + s.token_count + ' 个</div>';
                    html += '<div>平均涨幅: <span class="' + changeCls + '">' + changeSign + change.toFixed(2) + '%</span></div>';
                    html += '<div>平均评分: ' + (s.avg_score || 0).toFixed(1) + '</div>';
                    html += '</div>';
                    if (top.symbol) {
                        html += '<div class="sec-top">';
                        html += '龙头: <span class="sym">' + escapeHtml(top.symbol) + '</span>';
                        html += ' <span class="' + (topChange >= 0 ? 'change-up' : 'change-down') + '">' + topChangeSign + topChange.toFixed(2) + '%</span>';
                        html += '</div>';
                    }
                    html += '</div>';
                });
                html += '</div>';

                content.innerHTML = html;

                const updated = document.getElementById('sector-heat-updated');
                if (updated) {
                    const now = new Date();
                    updated.textContent = '更新于 ' + now.toLocaleTimeString('zh-CN') + ' · 共 ' + data.total_sectors + ' 赛道 / ' + data.total_tokens + ' 币';
                }
            } catch (e) {
                content.innerHTML = '<div style="text-align:center;padding:20px;color:#ef5350;font-size:13px">网络错误：' + escapeHtml(e.message) + '<br><button type="button" onclick=\"loadSectorHeatmap()\" style=\"margin-top:8px;padding:6px 14px;background:#ef5350;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px\">重试</button></div>';
            }
        }

        function filterHotBySector (sector) {
            // 点击赛道卡片 → 滚动到每日推荐并按赛道过滤
            const section = document.querySelector('.hot-tokens-section');
            if (section) section.scrollIntoView({ behavior: 'smooth', block: 'start' });
            // 简单提示：当前版本暂不做前端过滤，可后续扩展
            console.log('Filter by sector:', sector);
        }

        // ── 推荐质量回测 ──
        async function loadBacktest () {
            const container = document.getElementById('backtest-container');
            if (!container) return;
            container.innerHTML = '<div class="bt-empty">加载中...</div>';

            try {
                const days = document.getElementById('bt-days').value;
                const topN = document.getElementById('bt-topn').value;
                const data = await fetchJSON('/api/market/backtest?days=' + days + '&top_n=' + topN);
                if (!data.ok) {
                    container.innerHTML = '<div class="bt-empty">加载失败: ' + escapeHtml(data.error || '') + '</div>';
                    return;
                }

                if (data.message || !data.overall || !data.overall.total_samples) {
                    let emptyHtml = '';
                    if (data.data_quality_note) {
                        emptyHtml += '<div class="bt-quality-note" style="margin-bottom:12px;padding:8px 12px;border-radius:6px;'
                            + 'background:rgba(245,158,11,.1);border:1px solid rgba(245,158,11,.3);'
                            + 'color:#fbbf24;font-size:12px">⚠️ ' + escapeHtml(data.data_quality_note) + '</div>';
                    }
                    emptyHtml += '<div class="bt-empty">' +
                        escapeHtml(data.message || '暂无回测数据') +
                        '<small>每日推荐会自动存档，积累 3-7 天后可查看回测结果</small></div>';
                    container.innerHTML = emptyHtml;
                    return;
                }

                renderBacktest(data);
            } catch (e) {
                container.innerHTML = '<div class="bt-empty">网络错误：' + escapeHtml(e.message) + '<br><button type="button" onclick=\"loadBacktest()\" style=\"margin-top:8px;padding:6px 14px;background:#ef5350;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px\">重试</button></div>';
            }
        }

        function renderBacktest (data) {
            const container = document.getElementById('backtest-container');
            const o = data.overall;

            // 数据质量口径提示（后端已剔除疑似标的/价格错配样本）
            let html = '';
            if (data.data_quality_note) {
                html += '<div class="bt-quality-note" style="margin-bottom:12px;padding:8px 12px;border-radius:6px;'
                    + 'background:rgba(245,158,11,.1);border:1px solid rgba(245,158,11,.3);'
                    + 'color:#fbbf24;font-size:12px">⚠️ ' + escapeHtml(data.data_quality_note) + '</div>';
            }

            // 疑似错配样本明细（可展开审计，仅展示前 5 条）
            if (data.outlier_examples && data.outlier_examples.length > 0) {
                let rows = '';
                data.outlier_examples.forEach(function (x) {
                    rows += '<div style="display:flex;gap:10px;flex-wrap:wrap;padding:3px 0;'
                        + 'border-top:1px solid rgba(255,255,255,.06)">'
                        + '<span>' + escapeHtml(x.symbol || '') + '</span>'
                        + '<span>' + escapeHtml(String(x.rec_date || '')) + '</span>'
                        + '<span>推荐价 ' + escapeHtml(String(x.rec_price)) + '</span>'
                        + '<span>现价 ' + escapeHtml(String(x.current_price)) + '</span>'
                        + '<span>比值 ' + escapeHtml(String(x.ratio)) + 'x</span></div>';
                });
                html += '<details style="margin:-4px 0 12px;font-size:11px;color:#94a3b8">'
                    + '<summary style="cursor:pointer">查看疑似错配样本（前 '
                    + data.outlier_examples.length + ' 条）</summary>'
                    + '<div style="margin-top:6px;padding:6px 10px;border-radius:6px;'
                    + 'background:rgba(0,0,0,.2)">' + rows + '</div></details>';
            }

            // 核心指标卡片
            html += '<div class="bt-stats-grid">';
            const statItems = [
                {
                    l: '平均收益率', v: (o.avg_return_pct >= 0 ? '+' : '') + o.avg_return_pct.toFixed(2) + '%',
                    cls: o.avg_return_pct >= 0 ? 'positive' : 'negative',
                    sub: '样本 ' + o.total_samples + ' 个 / ' + o.unique_days + ' 天'
                },
                {
                    l: '胜率', v: o.win_rate_pct.toFixed(1) + '%',
                    cls: o.win_rate_pct >= 50 ? 'positive' : 'negative',
                    sub: '上涨 ' + Math.round(o.total_samples * o.win_rate_pct / 100) + ' 个'
                },
                {
                    l: '盈亏比', v: o.profit_factor !== null && o.profit_factor !== undefined ? o.profit_factor.toFixed(2) : '—',
                    cls: o.profit_factor >= 1 ? 'positive' : 'negative',
                    sub: '平均盈 ' + (o.avg_win_pct || 0).toFixed(2) + '% / 亏 ' + (o.avg_loss_pct || 0).toFixed(2) + '%'
                },
                {
                    l: '中位数收益', v: (o.median_return_pct >= 0 ? '+' : '') + o.median_return_pct.toFixed(2) + '%',
                    cls: o.median_return_pct >= 0 ? 'positive' : 'negative',
                    sub: '最佳 ' + (o.best_return_pct >= 0 ? '+' : '') + o.best_return_pct.toFixed(2) + '% / 最差 ' + o.worst_return_pct.toFixed(2) + '%'
                },
            ];
            statItems.forEach(function (s) {
                html += '<div class="bt-stat-card"><div class="bt-label">' + escapeHtml(s.l) + '</div>';
                html += '<div class="bt-value ' + s.cls + '">' + escapeHtml(s.v) + '</div>';
                html += '<div class="bt-sub">' + escapeHtml(s.sub) + '</div></div>';
            });
            html += '</div>';

            // 固定持有期表现（日线精确口径，与「推荐日 vs 当前价」互补）
            if (data.horizon && data.horizon.length > 0) {
                html += '<div style="margin:0 0 16px">';
                html += '<div style="font-size:13px;font-weight:600;margin-bottom:8px">⏱ 固定持有期表现'
                    + '<span style="font-size:11px;font-weight:400;opacity:.65;margin-left:8px">'
                    + '推荐日 → +1/+3/+7 日线收盘价，仅精确合约样本</span></div>';
                html += '<div class="bt-stats-grid">';
                data.horizon.forEach(function (h) {
                    const cls = h.avg_return_pct >= 0 ? 'positive' : 'negative';
                    const sign = h.avg_return_pct >= 0 ? '+' : '';
                    const msign = h.median_return_pct >= 0 ? '+' : '';
                    const pf = h.profit_factor !== null && h.profit_factor !== undefined ? h.profit_factor.toFixed(2) : '—';
                    html += '<div class="bt-stat-card"><div class="bt-label">' + escapeHtml(h.label) + ' 平均收益</div>';
                    html += '<div class="bt-value ' + cls + '">'
                        + escapeHtml(sign + h.avg_return_pct.toFixed(2) + '%') + '</div>';
                    html += '<div class="bt-sub">样本 ' + h.count + ' / 胜率 ' + h.win_rate_pct.toFixed(1)
                        + '% / PF ' + pf + ' / 中位 ' + escapeHtml(msign + h.median_return_pct.toFixed(2) + '%')
                        + '</div></div>';
                });
                html += '</div></div>';
            }

            // 评分分层表现
            if (data.by_score_tier && data.by_score_tier.length > 0) {
                // 找最大绝对值用于进度条缩放
                const maxAbs = Math.max.apply(null, data.by_score_tier.map(function (t) {
                    return Math.abs(t.avg_return_pct);
                })) || 1;
                html += '<div class="bt-tiers">';
                data.by_score_tier.forEach(function (t) {
                    const pct = Math.min(100, Math.abs(t.avg_return_pct) / maxAbs * 100);
                    const color = t.avg_return_pct >= 0 ? '#ef4444' : '#10b981';
                    html += '<div class="bt-tier-card">';
                    html += '<div class="bt-tier-label"><span>' + escapeHtml(t.label) + '</span>';
                    html += '<span style="color:' + color + '">' + (t.avg_return_pct >= 0 ? '+' : '') + t.avg_return_pct.toFixed(2) + '%</span></div>';
                    html += '<div class="bt-tier-bar"><div class="bt-tier-fill" style="width:' + pct.toFixed(1) + '%;background:' + color + '"></div></div>';
                    html += '<div class="bt-tier-meta"><span>胜率 ' + t.win_rate_pct.toFixed(1) + '%</span><span>' + t.count + ' 样本</span></div>';
                    html += '</div>';
                });
                html += '</div>';
            }

            // 最佳/最差
            if (data.best && data.best.length > 0) {
                html += '<div class="bt-best-worst">';
                html += '<div class="bt-bw-card best"><h4>🏆 最佳推荐</h4>';
                data.best.forEach(function (b) {
                    const cls = b.return_pct >= 0 ? 'positive' : 'negative';
                    const sign = b.return_pct >= 0 ? '+' : '';
                    html += '<div class="bt-bw-item"><span class="bt-bw-sym">' + escapeHtml(b.symbol) + '</span>';
                    html += '<span class="bt-bw-ret ' + cls + '">' + sign + b.return_pct.toFixed(2) + '%</span></div>';
                });
                html += '</div>';
                html += '<div class="bt-bw-card worst"><h4>💀 最差推荐</h4>';
                (data.worst || []).forEach(function (w) {
                    const cls = w.return_pct >= 0 ? 'positive' : 'negative';
                    const sign = w.return_pct >= 0 ? '+' : '';
                    html += '<div class="bt-bw-item"><span class="bt-bw-sym">' + escapeHtml(w.symbol) + '</span>';
                    html += '<span class="bt-bw-ret ' + cls + '">' + sign + w.return_pct.toFixed(2) + '%</span></div>';
                });
                html += '</div></div>';
            }

            container.innerHTML = html;
        }

        // ── 多源热度榜（多源共识分含追高动量项，已加过热惩罚，默认客观涨幅榜） ──
        let hotFilter = 'gainers';
        let hotTier = 'top500';

        function switchHotFilter (filter, btn) {
            hotFilter = filter;
            document.querySelectorAll('.hot-filters button').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            loadHotTokens();
        }

        function switchHotTier (tier, btn) {
            hotTier = tier;
            document.querySelectorAll('.hot-tier-filters .tier-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            loadHotTokens();
        }

        // ── 大盘分析 ──
        async function loadMarketOverview (force) {
            const grid = document.getElementById('overview-grid');
            const updated = document.getElementById('overview-updated');
            if (!grid) return;

            // 骨架屏占位：卡片的真实清单由 renderOverview 决定，这里只做加载态
            grid.innerHTML = '<div class="dim-card loading">加载中…</div>'.repeat(6);
            try {
                const url = '/api/market/overview' + (force ? '?force_refresh=1' : '');
                const data = await fetchJSON(url, { timeout: 30000 }); // 大盘接口给 30 秒
                if (!data.ok) throw new Error(data.error || '加载失败');
                await renderOverview(data);

                // 数据新鲜度以服务端 fetched_at 为准，不用浏览器拉取时刻冒充数据更新时间
                // （审计 2026-12-28：大盘标「更新于 17:05」但 AI 文案是 16:xx）
                const fetchedSec = Number(data.fetched_at || 0);
                const dataTimeLabel = fetchedSec > 0
                    ? '数据截至 ' + new Date(fetchedSec * 1000).toLocaleString('zh-CN', {
                          month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false
                      })
                    : '数据生成中';
                // stale 数据：显示更新中提示，3 秒后自动拉取最新数据
                if (data.stale) {
                    const ageMin = Math.round((data.stale_age_sec || 0) / 60);
                    updated.innerHTML = dataTimeLabel +
                        ' · <span style="color:#f59e0b">后台更新中…</span>' +
                        (ageMin ? '（' + ageMin + '分钟前数据）' : '');
                    // 3 秒后自动刷新（仅当非强制刷新时，避免循环）
                    if (!force) {
                        setTimeout(function () {
                            // 只在 overview 可见时才刷新
                            const el = document.getElementById('overview');
                            if (el && el.getBoundingClientRect().top < window.innerHeight) {
                                loadMarketOverview(false);
                            }
                        }, 3000);
                    }
                } else {
                    updated.textContent = dataTimeLabel;
                }

                // 更新高亮信号 asset_id 集合（用于变化榜标注）
                const oppList = data.opportunity_list || {};
                const hlSignals = oppList.highlight_signals || oppList.opportunities || [];
                const newSet = new Set();
                hlSignals.forEach(function (s) {
                    const aid = s && s.asset_id;
                    if (aid != null) newSet.add(Number(aid));
                });
                highlightAssetIdSet = newSet;
            } catch (e) {
                grid.innerHTML = '<div class="dim-card" style="grid-column:1/-1;color:#ff5b5b;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap"><span>加载失败：' + escapeHtml(e.message) + '</span><button type="button" onclick="loadMarketOverview(true)" style="padding:6px 14px;background:#ff5b5b;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px">重试</button></div>';
            }
        }

        async function renderOverview (data) {
            const summary = data.summary || {};
            const grid = document.getElementById('overview-grid');

            // P1: 分项释义字典
            const SUB_LABEL = {
                fear_greed: { name: '恐惧贪婪指数', desc: 'BTC 市场情绪' },
                altcoin_season: { name: '山寨季指数', desc: 'alt 相对 BTC 强势度' },
                cefi: { name: 'CEX 情绪', desc: '中心化交易所资金/平台币/充提' },
                derivative: { name: '衍生品情绪', desc: 'CoinGlass 合约持仓/OI/费率' },
                price_action: { name: '价格行为', desc: '趋势/动量/波动综合' },
                sector: { name: '板块轮动', desc: '强势板块分布/资金集中度' },
                market_cap: { name: '市值结构', desc: '大/中/小盘分布健康度' },
                institution: { name: '机构/聪明钱', desc: 'ETF资金流（cryptoetf.today）' }
            };

            // P1: 情绪子分区间标签
            function emotionBand (score) {
                if (score == null) return { label: '', cls: '' };
                if (score <= 25) return { label: '极度恐慌', cls: 'band-bear' };
                if (score <= 45) return { label: '恐慌', cls: 'band-bear' };
                if (score <= 55) return { label: '中性', cls: 'band-neutral' };
                if (score <= 75) return { label: '贪婪', cls: 'band-bull' };
                return { label: '极度贪婪', cls: 'band-bull' };
            }

            // P1: 结构子分区间标签
            function structureBand (score) {
                if (score == null) return { label: '', cls: '' };
                if (score <= 40) return { label: '弱势', cls: 'band-bear' };
                if (score <= 60) return { label: '一般', cls: 'band-neutral' };
                return { label: '强势', cls: 'band-bull' };
            }

            // P1: 健康标签
            function healthTag (comp, key) {
                if (comp.status && comp.status !== 'ok') {
                    return '<span class="health-tag health-error">❌ ' + comp.status + '</span>';
                }
                // 检测断流兜底：原始值为0但score为50（中性兜底）
                const val = comp.value !== undefined ? comp.value : (comp.funding_rate !== undefined ? comp.funding_rate : null);
                const score = comp.score;
                if (val === 0 && score === 50 && (key === 'derivative' || key === 'cefi')) {
                    return '<span class="health-tag health-error">❌ 断流·已按中性兜底</span>';
                }
                // 检测滞后：通过 data_date 或 snapshot 判断
                if (comp.data_date) {
                    const today = new Date().toISOString().slice(0, 10);
                    if (comp.data_date < today) {
                        return '<span class="health-tag health-warn">⚠️ 数据滞后 ' + comp.data_date + '</span>';
                    }
                }
                return '<span class="health-tag health-ok">✅</span>';
            }

            // P1: 分项分数渲染（带进度条）
            function subScoreRow (key, comp, weightPct) {
                const label = SUB_LABEL[key] || { name: key, desc: '' };
                const score = comp.score !== undefined ? comp.score : null;
                const scoreTxt = window.P2 ? P2.safeText(score != null ? Number(score).toFixed(1) : null, '无数据')
                    : (score != null ? Number(score).toFixed(1) : '无数据');
                const health = healthTag(comp, key);
                const barWidth = score != null ? Math.min(100, Math.max(0, score)) : 0;
                let barColor = '#6b7280';
                if (score != null) {
                    if (key === 'fear_greed' || key === 'cefi') {
                        barColor = score <= 25 ? '#ef4444' : score <= 45 ? '#f59e0b' : score <= 55 ? '#6b7280' : score <= 75 ? '#22c55e' : '#22c55e';
                    } else if (key === 'altcoin_season') {
                        barColor = score < 50 ? '#f59e0b' : '#22c55e';
                    } else {
                        barColor = score <= 40 ? '#ef4444' : score <= 60 ? '#f59e0b' : '#22c55e';
                    }
                }
                // 衍生品额外信息：OI + 资金费率
                let extraInfo = '';
                if (key === 'derivative') {
                    const oi = comp.open_interest;
                    const fr = comp.funding_rate;
                    if (oi != null || fr != null) {
                        let oiTxt = oi != null ? (oi >= 1e9 ? (oi / 1e9).toFixed(2) + 'B' : oi >= 1e6 ? (oi / 1e6).toFixed(2) + 'M' : oi.toLocaleString()) : '-';
                        let frTxt = fr != null ? (fr * 100).toFixed(3) + '%' : '-';
                        let frColor = (fr != null && fr > 0) ? '#22c55e' : (fr != null && fr < 0) ? '#ef4444' : '#6b7280';
                        extraInfo = `<div style="display:flex;justify-content:space-between;font-size:0.78em;color:#6b7280;padding:0 2px;margin-top:4px">
                            <span>持仓量 OI：<span style="color:#d1d5db">${oiTxt}</span></span>
                            <span>资金费率：<span style="color:${frColor}">${frTxt}</span></span>
                        </div>`;
                    }
                }
                return `<div class="sub-score-row">
                    <div class="sub-score-header">
                        <span class="sub-score-name">${label.name} <small style="color:#6b7280">${label.desc}</small></span>
                        <span class="sub-score-val">${scoreTxt}</span>
                    </div>
                    <div class="sub-score-bar-wrap">
                        <div class="sub-score-bar" style="width:${barWidth}%;background:${barColor}"></div>
                    </div>
                    <div class="sub-score-meta">
                        <span class="sub-score-weight">权重 ${weightPct}%</span>
                        ${health}
                    </div>
                    ${extraInfo}
                </div>`;
            }

            // 渲染情绪子分
            const emotion = summary.emotion_subscore || {};
            const emotionScore = emotion.score;
            const emotionStatus = emotion.status || 'error';
            const emotionComponents = emotion.components || {};

            // 渲染结构子分
            const structure = summary.structure_subscore || {};
            const structureScore = structure.score;
            const structureStatus = structure.status || 'error';
            const structureComponents = structure.components || {};

            // ── 大盘一句话总结 ──
            (function renderOverviewSummary () {
                const el = document.getElementById('overview-summary');
                if (!el) return;

                const eBand = emotionBand(emotionScore);
                const sBand = structureBand(structureScore);
                const btcCycle = (data.btc_cycle || {}).phase || '未知';
                const cycleMap = {
                    'accumulation': '积累期', 'early_bull': '牛市早期',
                    'late_bull': '牛市晚期', 'bear': '熊市', 'recovery': '复苏期'
                };
                const cycleLabel = cycleMap[btcCycle] || btcCycle;

                // 亮点采集
                const highlights = [];

                // 亮点1：恐贪极值
                const fgVal = (emotionComponents.fear_greed || {}).value;
                if (fgVal != null) {
                    if (fgVal <= 25) highlights.push('恐贪 <span class="tag-bear">极度恐惧</span>，历史级抄底窗口');
                    else if (fgVal >= 75) highlights.push('恐贪 <span class="tag-bull">极度贪婪</span>，警惕回调');
                }

                // 亮点2：ETF 资金
                const etfData = (((data.dimensions || {})['4机构'] || {}).data || {});
                const etfNet = etfData.btc_net_flow_usd_m;
                if (etfNet != null && etfData.status === 'ok') {
                    if (etfNet >= 100) highlights.push('BTC ETF <span class="tag-bull">净流入 $' + Math.round(etfNet) + 'M</span>，机构加仓');
                    else if (etfNet <= -100) highlights.push('BTC ETF <span class="tag-bear">净流出 $' + Math.round(Math.abs(etfNet)) + 'M</span>，机构减仓');
                }

                // 亮点3：稳定币流（从 5板块 维度取）
                const dim5 = (data.dimensions || {})['5板块'] || {};
                const dim5data = dim5.data || {};
                const scRolling = dim5data.stablecoin_flow_rolling_7d || [];
                const stableFlow7d = scRolling.length ? scRolling[scRolling.length - 1] : null;
                if (stableFlow7d != null && Math.abs(stableFlow7d) >= 3e9) {
                    if (stableFlow7d > 0) highlights.push('稳定币 7d <span class="tag-bull">净流入 +$' + (stableFlow7d / 1e9).toFixed(1) + 'B</span>，弹药充足');
                    else highlights.push('稳定币 7d <span class="tag-bear">净流出 $' + (Math.abs(stableFlow7d) / 1e9).toFixed(1) + 'B</span>，资金离场');
                }

                // 亮点4：杠杆极值
                const fundingVal = (emotionComponents.derivative || {}).funding_rate;
                if (fundingVal != null) {
                    if (fundingVal > 0.001) highlights.push('资金费率 <span class="tag-bear">偏高</span>，多头拥挤');
                    else if (fundingVal < -0.0005) highlights.push('资金费率 <span class="tag-bull">负费率</span>，空头拥挤');
                }

                // 亮点5：高亮信号数
                const oppList = data.opportunity_list || {};
                const highlightCount = oppList.highlight_count || ((oppList.opportunities || []).length);
                if (highlightCount > 0) {
                    highlights.push('<strong>' + highlightCount + '</strong> 个高亮信号待关注');
                }

                // 组装一句话
                let summaryHtml = '';
                summaryHtml += '当前处于<strong>' + cycleLabel + '</strong>，';
                summaryHtml += '市场情绪<span class="tag-' + (eBand.cls === 'band-bull' ? 'bull' : eBand.cls === 'band-bear' ? 'bear' : 'neutral') + '">' + (eBand.label || '—') + '</span>';
                summaryHtml += '，结构<span class="tag-' + (sBand.cls === 'band-bull' ? 'bull' : sBand.cls === 'band-bear' ? 'bear' : 'neutral') + '">' + (sBand.label || '—') + '</span>';
                if (highlights.length) {
                    summaryHtml += '；' + highlights.slice(0, 3).join(' · ');
                }
                summaryHtml += '。';

                el.innerHTML = summaryHtml;
            })();

            let html = '';

            // 情绪子分卡片（P1: 可读性优化）
            const emotionExtreme = summary.emotion_subscore?.components?.fear_greed?.extreme !== 'NONE'
                || summary.emotion_subscore?.components?.cefi?.extreme !== 'NONE';
            const emotionBandInfo = emotionBand(emotionScore);
            const emotionScoreTxt = emotionScore != null && Number.isFinite(Number(emotionScore))
                ? Number(emotionScore).toFixed(1) : (window.P2 ? P2.safeText(emotionScore) : '无数据');
            // 统计异常项
            let emotionErrorCount = 0;
            Object.entries(emotionComponents).forEach(([key, comp]) => {
                if (comp.status && comp.status !== 'ok') emotionErrorCount++;
                else {
                    const val = comp.value !== undefined ? comp.value : (comp.funding_rate !== undefined ? comp.funding_rate : null);
                    if (val === 0 && comp.score === 50 && (key === 'derivative' || key === 'cefi')) emotionErrorCount++;
                }
            });
            html += `<div class="dim-card ${emotionExtreme ? 'extreme-high' : ''}">
                <div class="dim-card-header">
                    <span class="dim-card-icon">🧠</span>
                    <span class="dim-card-title">情绪子分</span>
                    <span class="dim-card-score ${emotionScore >= 60 ? 'bull' : emotionScore <= 40 ? 'bear' : 'neutral'}">
                        ${emotionScoreTxt} <small class="band-label ${emotionBandInfo.cls}">${emotionBandInfo.label}</small>
                    </span>
                </div>
                <div class="dim-metrics sub-score-list">
                    ${Object.entries(emotionComponents).map(([key, comp]) => {
                const weightPct = window.P2 ? P2.safePct(comp.weight) : '无数据';
                return subScoreRow(key, comp, weightPct);
            }).join('')}
                </div>
                <div class="dim-conclusion">覆盖度 ${P2.safePct(emotion.available_weight)}${emotionErrorCount > 0 ? ' ｜ <span style="color:#f59e0b">' + emotionErrorCount + ' 项异常</span>' : ''}</div>
            </div>`;

            // 结构子分卡片（P1: 可读性优化）
            // P2-C：本卡高亮由 BTC 占比（btc_dominance_extreme）极端触发，非「总市值极端」
            const structureExtreme = summary.structure_subscore?.components?.market_cap?.btc_dominance_extreme !== 'NONE';
            const structureBandInfo = structureBand(structureScore);
            const structureScoreTxt = structureScore != null && Number.isFinite(Number(structureScore))
                ? Number(structureScore).toFixed(1) : (window.P2 ? P2.safeText(structureScore) : '无数据');
            // 统计异常项
            let structureErrorCount = 0;
            Object.entries(structureComponents).forEach(([key, comp]) => {
                if (comp.status && comp.status !== 'ok') structureErrorCount++;
                else if (comp.data_date) {
                    const today = new Date().toISOString().slice(0, 10);
                    if (comp.data_date < today) structureErrorCount++;
                }
            });
            html += `<div class="dim-card ${structureExtreme ? 'extreme-high' : ''}">
                <div class="dim-card-header">
                    <span class="dim-card-icon">📊</span>
                    <span class="dim-card-title">结构子分</span>
                    <span class="dim-card-score ${structureScore >= 60 ? 'bull' : structureScore <= 40 ? 'bear' : 'neutral'}">
                        ${structureScoreTxt} <small class="band-label ${structureBandInfo.cls}">${structureBandInfo.label}</small>
                    </span>
                </div>
                <div class="dim-metrics sub-score-list">
                    ${Object.entries(structureComponents).map(([key, comp]) => {
                const weightPct = window.P2 ? P2.safePct(comp.weight) : '无数据';
                return subScoreRow(key, comp, weightPct);
            }).join('')}
                </div>
                <div class="dim-conclusion">覆盖度 ${P2.safePct(structure.available_weight)}${structureErrorCount > 0 ? ' ｜ <span style="color:#f59e0b">' + structureErrorCount + ' 项数据异常</span>' : ''}</div>
            </div>`;

            // BTC 周期定位卡（三维交叉：MVRV估值 + NUPL近似 + OBM活跃度）
            const btcCycle = data.btc_cycle || {};
            if (btcCycle.status === 'ok') {
                // 档位颜色：越热越红
                const score = btcCycle.cycle_heat_score != null ? btcCycle.cycle_heat_score : null;
                const heatLabel = btcCycle.cycle_heat_label || btcCycle.phase_label || '未知';
                let heatColor = '#6b7280'; // 默认灰
                if (score != null) {
                    if (score < 30) heatColor = '#10b981';      // 积累：绿
                    else if (score < 65) heatColor = '#3b82f6'; // 中段：蓝
                    else if (score < 85) heatColor = '#f59e0b'; // 升温：橙
                    else if (score < 95) heatColor = '#ef4444'; // 顶部风险早期：红
                    else heatColor = '#7f1d1d';                 // 顶部确认：深红
                }

                // 进度条宽度
                const scoreWidth = score != null ? Math.min(100, Math.max(0, score)).toFixed(1) : 0;

                // 单个指标行渲染辅助函数
                const fmtPct = (v) => v != null ? v.toFixed(1) + '%' : 'N/A';
                const fmtSmall = (label, full, roll) => {
                    let s = '';
                    if (full != null) s += `<small style="color:#9ca3af">全历史 ${full.toFixed(0)}%</small>`;
                    if (roll != null) {
                        if (s) s += ' / ';
                        s += `<small style="color:#9ca3af">近1年 ${roll.toFixed(0)}%</small>`;
                    }
                    return s ? ` (${s})` : '';
                };

                html += `<div class="dim-card">
                    <div class="dim-card-header">
                        <span class="dim-card-icon">🔄</span>
                        <span class="dim-card-title">BTC 周期定位</span>
                        <span class="dim-card-score" style="color:${heatColor};font-weight:700">${heatLabel}</span>
                    </div>
                    <div style="padding:8px 12px 0 12px">
                        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:4px">
                            <span style="font-size:0.85em;color:#9ca3af">周期热度评分</span>
                            <span style="font-weight:700;color:${heatColor}">${score != null ? score.toFixed(1) : 'N/A'}</span>
                        </div>
                        <div style="width:100%;height:6px;background:#374151;border-radius:3px;overflow:hidden">
                            <div style="width:${scoreWidth}%;height:100%;background:${heatColor};border-radius:3px"></div>
                        </div>
                        <div style="font-size:0.75em;color:#6b7280;margin-top:4px">
                            0=积累 · 30=中段 · 65=升温 · 85=顶部风险 · 95=顶部确认
                        </div>
                    </div>
                    <div class="dim-metrics sub-score-list" style="margin-top:8px">
                        <div class="sub-score-row">
                            <span class="sub-score-label">MVRV 估值分位</span>
                            <span class="sub-score-value">${fmtPct(btcCycle.mvrv_pct_full)}${btcCycle.mvrv_extreme && btcCycle.mvrv_extreme !== 'NONE' ? ' <small style="color:#ef4444">(' + btcCycle.mvrv_extreme + ')</small>' : ''}</span>
                        </div>
                        <div class="sub-score-row">
                            <span class="sub-score-label">NUPL 近似分位</span>
                            <span class="sub-score-value">${fmtPct(btcCycle.nupl_approx_pct)}</span>
                        </div>
                        <div class="sub-score-row">
                            <span class="sub-score-label">Liveliness</span>
                            <span class="sub-score-value">${btcCycle.liveliness != null ? btcCycle.liveliness.toFixed(3) : 'N/A'}${fmtSmall('分位', btcCycle.liveliness_pct_full, btcCycle.liveliness_pct_roll_365d)}</span>
                        </div>
                        <div class="sub-score-row">
                            <span class="sub-score-label">Dormancy</span>
                            <span class="sub-score-value">${btcCycle.dormancy != null ? btcCycle.dormancy.toFixed(1) + ' 天' : 'N/A'}${btcCycle.dormancy_percentile != null ? ' <small style="color:#9ca3af">全历史 ' + btcCycle.dormancy_percentile.toFixed(0) + '%</small>' : ''}</span>
                        </div>
                        <div class="sub-score-row">
                            <span class="sub-score-label">老币 CDD 占比</span>
                            <span class="sub-score-value">${btcCycle.old_coin_cdd_share != null ? (btcCycle.old_coin_cdd_share * 100).toFixed(1) + '%' : 'N/A'}${btcCycle.old_coin_cdd_share_percentile != null ? ' <small style="color:#9ca3af">全历史 ' + btcCycle.old_coin_cdd_share_percentile.toFixed(0) + '%</small>' : ''}</span>
                        </div>
                        <div class="sub-score-row">
                            <span class="sub-score-label">算力</span>
                            <span class="sub-score-value">${btcCycle.hashrate_ehs != null ? btcCycle.hashrate_ehs.toFixed(1) + ' EH/s' : 'N/A'}</span>
                        </div>
                    </div>
                    <div class="dim-conclusion" style="line-height:1.6;font-size:0.85em;color:#9ca3af">
                        <div>评分构成：0.40×MVRV分位 + 0.30×NUPL近似分位 + 0.30×Liveliness近1年滚动分位</div>
                        <div style="margin-top:4px">${(btcCycle.signals || []).map(s => `<span>• ${s}</span>`).join('<br>')}</div>
                    </div>
                </div>`;
            }

            // FEAT-SECTOR-DYN: 板块资金净流入（三周期联动 + 贡献度 + 口径气泡 + CSV导出 + 作用域修复）
            const dim5 = (data.dimensions || {})['5板块'] || {};
            const dim5data = dim5.data || {};
            const narrFlow = (dim5data.narrative_flow_ranking || {}).ranked || [];
            const chainRanking = dim5data.chain_flow_ranking || {};
            const chainFlow = chainRanking.ranked || [];
            const chainByWin = chainRanking.ranked_by_window || {};
            const dq = dim5data.data_quality || {};
            const scPcts = dim5data.stablecoin_flow_percentiles || {};

            function narrScore (n, win) {
                if (win === '1d') return n.composite_score_1d != null ? n.composite_score_1d : n.composite_score;
                if (win === '30d') return n.composite_score_30d != null ? n.composite_score_30d : n.composite_score;
                return n.composite_score;
            }
            function coinPct (c, win) {
                if (win === '1d') return c.percent_change_24h;
                if (win === '30d') return (c.percent_change_30d != null ? c.percent_change_30d : c.percent_change_7d);
                return c.percent_change_7d;
            }
            function chainList (win) { return chainByWin[win] || chainFlow; }
            function chainFlowField (win) { return win === '1d' ? 'flow_1d' : (win === '30d' ? 'flow_30d' : 'flow_7d'); }
            function chainPctField (win) { return chainFlowField(win) + '_pct'; }
            function scRoll (win) {
                var key = win === '1d' ? 'stablecoin_flow_rolling_1d' : (win === '30d' ? 'stablecoin_flow_rolling_30d' : 'stablecoin_flow_rolling_7d');
                return dim5data[key] || [];
            }
            function dqBadge (kind) {
                var q = dq[kind] || 'error';
                if (q === 'ok') return '<span class="sf-dq ok">精准</span>';
                if (q === 'degraded') return '<span class="sf-dq degraded">降级</span>';
                return '<span class="sf-dq error">缺失</span>';
            }
            function infoTip (text) {
                return '<span class="sf-info" title="' + String(text).replace(/"/g, '&quot;') + '">ⓘ</span>';
            }

            // FEAT-SECTOR-005: 稳定币净流迷你折线图（SVG sparkline）
            function renderScSparkline (values, dates) {
                const w = 200, h = 40, pad = 2;
                const len = values.length;
                if (len < 2) return '';
                const maxV = Math.max(...values);
                const minV = Math.min(...values);
                const range = maxV - minV || 1;
                const pts = values.map(function (v, i) {
                    const x = pad + (i / (len - 1)) * (w - pad * 2);
                    const y = h - pad - ((v - minV) / range) * (h - pad * 2);
                    return x.toFixed(1) + ',' + y.toFixed(1);
                });
                const lastV = values[len - 1];
                const firstV = values[0];
                const lineCls = lastV >= firstV ? 'spark-up' : 'spark-down';
                let zeroLine = '';
                if (minV < 0 && maxV > 0) {
                    const zy = h - pad - ((0 - minV) / range) * (h - pad * 2);
                    zeroLine = '<line x1="' + pad + '" y1="' + zy.toFixed(1) + '" x2="' + (w - pad) + '" y2="' + zy.toFixed(1) + '" class="spark-zero" />';
                }
                const lastX = pad + ((len - 1) / (len - 1)) * (w - pad * 2);
                const lastY = h - pad - ((lastV - minV) / range) * (h - pad * 2);
                const labelB = Math.abs(lastV) >= 1e9 ? (lastV / 1e9).toFixed(1) + 'B' : (lastV / 1e6).toFixed(0) + 'M';
                const lastDate = dates && dates.length ? dates[dates.length - 1] : '';
                return '<svg class="sc-sparkline ' + lineCls + '" viewBox="0 0 ' + w + ' ' + h + '" preserveAspectRatio="none">'
                    + zeroLine
                    + '<polyline points="' + pts.join(' ') + '" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" />'
                    + '<circle cx="' + lastX.toFixed(1) + '" cy="' + lastY.toFixed(1) + '" r="2.5" fill="currentColor" />'
                    + '</svg>'
                    + '<div class="sc-spark-label"><span>' + (lastV >= 0 ? '+' : '') + '$' + labelB + '</span><small>' + lastDate + '</small></div>';
            }

            // 成分币涨幅贡献度：权重×该周期涨幅 / Σ(权重×涨幅)；TOP3 标核心驱动，单币 |占比|>30% 标红
            function renderNarrCoins (coins, drillId, page, pageSize, win) {
                var start = page * pageSize;
                var end = Math.min(start + pageSize, coins.length);
                var contribs = coins.map(function (c) {
                    var p = coinPct(c, win);
                    var w = c.weight_pct;
                    return (p != null && w != null) ? (w / 100) * p : null;
                });
                var total = contribs.reduce(function (s, v) { return s + (v || 0); }, 0);
                var absTotal = contribs.reduce(function (s, v) { return s + Math.abs(v || 0); }, 0);
                var shares = contribs.map(function (v) {
                    if (v == null || absTotal === 0) return null;
                    var denom = Math.abs(total) < 1e-9 ? absTotal : total;
                    return (v / denom) * 100;
                });
                var top3 = shares.map(function (s, i) { return { i: i, s: s }; })
                    .filter(function (x) { return x.s != null; })
                    .sort(function (a, b) { return b.s - a.s; }).slice(0, 3).map(function (x) { return x.i; });
                var html = '<div class="drill-coins-page" id="' + drillId + '-coins">';
                for (var i = start; i < end; i++) {
                    var coin = coins[i];
                    var pct = coinPct(coin, win);
                    var coinCls = (pct || 0) >= 0 ? 'up' : 'down';
                    var pTxt = pct != null ? ((pct >= 0 ? '+' : '') + pct.toFixed(1) + '%') : '-';
                    var mcapTxt = coin.market_cap >= 1e9 ? '$' + (coin.market_cap / 1e9).toFixed(1) + 'B' : '$' + (coin.market_cap / 1e6).toFixed(0) + 'M';
                    var share = shares[i];
                    var shareTxt = share != null
                        ? '<span class="sf-contrib' + (Math.abs(share) > 30 ? ' hot' : '') + '" title="涨幅贡献度：权重×涨幅 / 赛道总涨幅">贡献 ' + (share >= 0 ? '+' : '') + share.toFixed(1) + '%</span>'
                        : '';
                    var driver = top3.indexOf(i) >= 0 ? '<span class="sf-driver">核心驱动</span>' : '';
                    var nameHtml = coin.asset_id && coin.symbol
                        ? '<a href="#" onclick="selectAssetById(' + coin.asset_id + '); event.stopPropagation();" style="color:#60a5fa;text-decoration:none;font-weight:600">' + coin.symbol + '</a> <span style="color:#d1d5db">' + coin.name + '</span>'
                        : (coin.symbol ? coin.symbol + ' ' : '') + '<span style="color:#9ca3af">' + coin.name + '</span>';
                    html += '<div class="drill-item">'
                        + '<span class="drill-name">' + nameHtml + ' ' + driver + ' <small style="color:#6b7280">' + shareTxt + '</small></span>'
                        + '<span class="drill-val"><small style="color:#6b7280">' + mcapTxt + '</small> <span class="' + coinCls + '">' + pTxt + '</span></span>'
                        + '</div>';
                }
                html += '</div>';
                return html;
            }

            function narrRow (n, nIdx, win) {
                var score = narrScore(n, win);
                if (score == null) score = 0;
                var cls = score >= 0 ? 'up' : 'down';
                var sign = score >= 0 ? '+' : '';
                var tvlTxt = '';
                if (n.mode === 'blended' && n.tvl_usd != null) {
                    var tvlAbs = n.tvl_usd >= 1e9 ? '$' + (n.tvl_usd / 1e9).toFixed(1) + 'B' : '$' + (n.tvl_usd / 1e6).toFixed(0) + 'M';
                    var tvlChg = n.tvl_change_7d_pct != null ? ' (' + (n.tvl_change_7d_pct >= 0 ? '+' : '') + n.tvl_change_7d_pct.toFixed(1) + '%)' : '';
                    tvlTxt = ' <small style="color:#6b7280">' + tvlAbs + tvlChg + '</small>';
                } else if (n.mode === 'mcap_only') {
                    tvlTxt = ' <small style="color:#9ca3af">暂无TVL</small>';
                }
                var modeTxt = n.mode === 'blended' ? '市值+TVL' : '仅市值';
                var trendLabel = n.trend_label || '';
                var trendCls = trendLabel.includes('上涨') ? 'trend-up' : (trendLabel.includes('下跌') ? 'trend-down' : (trendLabel.includes('横盘') ? 'trend-flat' : ''));
                var trendBadge = trendLabel ? '<span class="trend-badge ' + trendCls + '">' + trendLabel + '</span>' : '';
                var allCoins = n.top_coins_all || n.top_coins || [];
                var totalCoins = n.total_coins || allCoins.length;
                var hasDrill = allCoins.length > 0;
                var drillId = 'narr-drill-' + nIdx;
                var row = '<div class="dim-metric-row' + (hasDrill ? ' has-drill' : '') + '"' + (hasDrill ? ' onclick="SF.toggleDrill(\'' + drillId + '\')"' : '') + '>'
                    + '<span class="dim-metric-label">' + (hasDrill ? '<span class="drill-arrow" id="arrow-' + drillId + '">▶</span>' : '')
                    + n.narrative + ' ' + trendBadge + ' <small style="color:#6b7280">' + modeTxt + '</small></span>'
                    + '<span class="dim-metric-val ' + cls + '">' + sign + score.toFixed(1) + '%' + tvlTxt + '</span></div>';
                if (hasDrill) {
                    row += '<div class="drill-panel" id="' + drillId + '">' + renderNarrCoins(allCoins, drillId, 0, 10, win);
                    var totalPages = Math.ceil(allCoins.length / 10);
                    if (totalPages > 1) {
                        row += '<div class="drill-paginator" data-drill="' + drillId + '" data-page="0" data-total="' + totalPages + '" data-total-coins="' + totalCoins + '">'
                            + '<span class="drill-page-info">1 / ' + totalPages + ' · 共 ' + totalCoins + ' 币</span>'
                            + '<button type="button" class="drill-page-btn" onclick="SF.page(\'' + drillId + '\',-1,event)" disabled>◀</button>'
                            + '<button type="button" class="drill-page-btn" onclick="SF.page(\'' + drillId + '\',1,event)">▶</button></div>';
                    }
                    row += '</div>';
                }
                return row;
            }

            function chainRow (c, cIdx, win) {
                var fk = chainFlowField(win), pk = chainPctField(win);
                var flow = c[fk], pct = c[pk];
                var cls = (flow || 0) >= 0 ? 'up' : 'down';
                var sign = (flow || 0) >= 0 ? '+' : '';
                var flowStr = '$' + (Math.abs(flow || 0) / 1e9).toFixed(2) + 'B';
                var pctStr = pct != null ? ' (' + (pct >= 0 ? '+' : '') + pct.toFixed(1) + '%)' : '';
                var protos = c.protocols || [];
                var hasDrill = protos.length > 0;
                var drillId = 'chain-drill-' + cIdx + '-' + win;
                var row = '<div class="dim-metric-row' + (hasDrill ? ' has-drill' : '') + '"' + (hasDrill ? ' onclick="SF.toggleDrill(\'' + drillId + '\')"' : '') + '>'
                    + '<span class="dim-metric-label">' + (hasDrill ? '<span class="drill-arrow" id="arrow-' + drillId + '">▶</span>' : '') + c.chain + '</span>'
                    + '<span class="dim-metric-val ' + cls + '">' + sign + flowStr + pctStr + '</span></div>';
                if (hasDrill) {
                    row += '<div class="drill-panel" id="' + drillId + '">';
                    protos.forEach(function (p) {
                        var pCls = (p.change_7d || 0) >= 0 ? 'up' : 'down';
                        var pSign = (p.change_7d || 0) >= 0 ? '+' : '';
                        var p7 = p.change_7d != null ? pSign + p.change_7d.toFixed(1) + '%' : '-';
                        var tvlTxt = p.tvl >= 1e9 ? '$' + (p.tvl / 1e9).toFixed(1) + 'B' : '$' + (p.tvl / 1e6).toFixed(0) + 'M';
                        var nameHtml = p.asset_id && p.canonical_symbol
                            ? '<a href="#" onclick="selectAssetById(\'' + p.asset_id + '\'); event.stopPropagation();" style="color:#60a5fa;text-decoration:none;font-weight:600">' + p.canonical_symbol + '</a> <span style="color:#d1d5db">' + p.name + '</span>'
                            : (p.symbol ? p.symbol + ' ' : '') + '<span style="color:#9ca3af">' + p.name + '</span>';
                        row += '<div class="drill-item"><span class="drill-name">' + nameHtml + ' <small style="color:#6b7280">' + p.category + '</small></span>'
                            + '<span class="drill-val"><small style="color:#6b7280">' + tvlTxt + '</small> <span class="' + pCls + '">' + p7 + '</span></span></div>';
                    });
                    row += '</div>';
                }
                return row;
            }

            function renderScBlock (win) {
                var pct = scPcts[win];
                if (pct == null) return '<div class="dim-metric-row"><span class="dim-metric-label">稳定币净流入分位</span><span class="dim-metric-val" style="color:#6b7280">⚠️ 暂无数据</span></div>';
                var roll = scRoll(win);
                var extreme = pct > 90 ? 'HIGH' : (pct < 10 ? 'LOW' : 'NONE');
                var badge = extreme !== 'NONE' ? '<span class="extreme-badge ' + extreme.toLowerCase() + '">' + (extreme === 'HIGH' ? '▲ 极高' : '▼ 极低') + '</span>' : '';
                var h = '<div class="dim-section-label">稳定币净流入分位' + infoTip('近 30 天窗口内当前周期滚动净流的历史分位；>90% 标极高，<10% 标极低') + dqBadge('stablecoin') + '</div>';
                h += '<div class="dim-metric-row"><span class="dim-metric-label">30d 净流分位（' + win + ' 净流）' + badge + '</span>'
                    + '<span class="dim-metric-val' + (extreme !== 'NONE' ? ' extreme-' + extreme.toLowerCase() : '') + '">' + Number(pct).toFixed(0) + '%</span></div>';
                if (roll.length >= 2) h += '<div class="sc-sparkline-wrap">' + renderScSparkline(roll, dim5data.stablecoin_flow_dates || []) + '</div>';
                var an = dim5data.stablecoin_anomaly;
                if (an && an.label && win === '7d') {
                    var aCls = an.direction === 'inflow' ? 'sc-anom-inflow' : 'sc-anom-outflow';
                    h += '<div class="sc-anomaly ' + aCls + ' strength-' + (an.strength || 'low') + '"><span class="sc-anom-icon">⚠️</span><span class="sc-anom-label">' + an.label + '</span><span class="sc-anom-msg">' + (an.message || '') + '</span></div>';
                }
                return h;
            }

            // FEAT-SECTOR-DYN: 全局 UI 对象——把渲染函数闭包持有、方法挂 window，修复内联 onclick 作用域 bug
            var SF = {
                win: '7d',
                toggleDrill: function (id) { if (typeof toggleDrill === 'function') toggleDrill(id); },
                page: function (drillId, dir, event) {
                    if (event) event.stopPropagation();
                    var paginator = document.querySelector('.drill-paginator[data-drill="' + drillId + '"]');
                    if (!paginator) return;
                    var page = parseInt(paginator.getAttribute('data-page'));
                    var total = parseInt(paginator.getAttribute('data-total'));
                    var totalCoins = parseInt(paginator.getAttribute('data-total-coins'));
                    page = Math.max(0, Math.min(total - 1, page + dir));
                    paginator.setAttribute('data-page', page);
                    var narrIdx = parseInt(drillId.replace('narr-drill-', ''));
                    var n = narrFlow[narrIdx];
                    if (!n) return;
                    var allCoins = n.top_coins_all || n.top_coins || [];
                    var div = document.getElementById(drillId + '-coins');
                    if (div) div.outerHTML = renderNarrCoinsSafe(allCoins, drillId, page, SF.win);
                    var info = paginator.querySelector('.drill-page-info');
                    if (info) info.textContent = (page + 1) + ' / ' + total + ' · 共 ' + totalCoins + ' 币';
                    var btns = paginator.querySelectorAll('.drill-page-btn');
                    if (btns[0]) btns[0].disabled = page === 0;
                    if (btns[1]) btns[1].disabled = page === total - 1;
                },
                switchWindow: function (win) {
                    SF.win = win;
                    var btns = document.querySelectorAll('#sector-window-switch .sw-btn');
                    btns.forEach(function (b) { b.classList.toggle('active', b.getAttribute('data-win') === win); });
                    SF.renderBodies();
                },
                renderBodies: function () {
                    var win = SF.win;
                    var narrCol = document.getElementById('sector-narr-col');
                    if (narrCol) {
                        var sorted = narrFlow.slice().sort(function (a, b) {
                            var va = narrScore(a, win), vb = narrScore(b, win);
                            if (va == null && vb == null) return 0;
                            if (va == null) return 1;
                            if (vb == null) return -1;
                            return vb - va;
                        });
                        var html = '<div class="dim-section-label">金银榜（市值' + (dim5data.narrative_tvl_flow && dim5data.narrative_tvl_flow.status === 'ok' ? '+TVL' : '') + '） · 点击展开成分币' + infoTip('市值+TVL 加权评分，含价格效应；TVL 腿仅 7d 口径') + dqBadge('narrative') + '</div>';
                        sorted.forEach(function (n, i) { html += narrRow(n, i, win); });
                        narrCol.innerHTML = html;
                    }
                    var chainListEl = document.getElementById('sector-chain-list');
                    if (chainListEl) {
                        var list = chainList(win);
                        var h = '<div class="dim-section-label">链返净流入 TOP5（' + win + '） · 点击展开协议' + infoTip('TVL 差值估算，含币价波动，非真实资金流入') + dqBadge('chain') + '</div>';
                        if (list.length) list.forEach(function (c, i) { h += chainRow(c, i, win); });
                        else h += '<div class="dim-metric-row"><span class="dim-metric-label">链榜</span><span class="dim-metric-val" style="color:#6b7280">⚠️ 暂无数据</span></div>';
                        chainListEl.innerHTML = h;
                    }
                    var scEl = document.getElementById('sector-sc-block');
                    if (scEl) scEl.innerHTML = renderScBlock(win);
                    var foot = document.getElementById('sector-flow-footnote');
                    if (foot) foot.textContent = '单源失败自动降级标注（绿=精准 / 黄=降级 / 灰=缺失） · 当前周期 ' + win + ' 三榜同步 · 链净流为 TVL 差值含币价波动';
                },
                exportCsv: function () {
                    var win = SF.win;
                    var rows = [['板块资金净流入', '周期', win]];
                    rows.push([]);
                    rows.push(['金银榜（周期=' + win + '）']);
                    rows.push(['赛道', '综合分', '市值7d%', 'TVL7d%', '模式']);
                    narrFlow.slice().sort(function (a, b) {
                        var va = narrScore(a, win), vb = narrScore(b, win);
                        return (vb == null ? 0 : vb) - (va == null ? 0 : va);
                    }).forEach(function (n) {
                        rows.push([n.narrative, narrScore(n, win), n.mcap_change_7d_pct, n.tvl_change_7d_pct, n.mode]);
                    });
                    rows.push([]);
                    rows.push(['链返净流入 TOP5（周期=' + win + '）']);
                    rows.push(['链', '净流入USD(' + win + ')', '变化%(' + win + ')', 'TVL']);
                    chainList(win).forEach(function (c) {
                        var fk = chainFlowField(win), pk = chainPctField(win);
                        rows.push([c.chain, c[fk], c[pk], c.tvl]);
                    });
                    rows.push([]);
                    rows.push(['稳定币净流分位']);
                    ['1d', '7d', '30d'].forEach(function (w) { rows.push([w + ' 滚动净流分位', scPcts[w]]); });
                    var csv = rows.map(function (r) {
                        return r.map(function (v) {
                            if (v == null) return '';
                            var s = String(v);
                            return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
                        }).join(',');
                    }).join('\n');
                    var blob = new Blob(['\ufeff' + csv], { type: 'text/csv;charset=utf-8' });
                    var url = URL.createObjectURL(blob);
                    var a = document.createElement('a');
                    a.href = url;
                    a.download = '板块资金净流入_' + win + '_' + new Date().toISOString().slice(0, 10) + '.csv';
                    document.body.appendChild(a);
                    a.click();
                    document.body.removeChild(a);
                    URL.revokeObjectURL(url);
                }
            };
            // 分页渲染桥接（保持与 renderNarrCoins 同一实现）
            function renderNarrCoinsSafe (coins, drillId, page, win) {
                return renderNarrCoins(coins, drillId, page, 10, win);
            }
            window.SF = SF;

            // 组装两列布局：左=金银榜，右=链榜 + 稳定币分位
            var narrColInit = '<div class="dim-section-label">金银榜（市值' + (dim5data.narrative_tvl_flow && dim5data.narrative_tvl_flow.status === 'ok' ? '+TVL' : '') + '） · 点击展开成分币' + infoTip('市值+TVL 加权评分，含价格效应；TVL 腿仅 7d 口径') + dqBadge('narrative') + '</div>';
            var sortedInit = narrFlow.slice().sort(function (a, b) {
                var va = narrScore(a, '7d'), vb = narrScore(b, '7d');
                if (va == null && vb == null) return 0;
                if (va == null) return 1;
                if (vb == null) return -1;
                return vb - va;
            });
            sortedInit.forEach(function (n, i) { narrColInit += narrRow(n, i, '7d'); });
            if (!narrFlow.length) narrColInit += '<div class="dim-metric-row"><span class="dim-metric-label">金银榜</span><span class="dim-metric-val" style="color:#6b7280">⚠️ 暂无数据</span></div>';

            var chainListInit = '<div class="dim-section-label">链返净流入 TOP5（7d） · 点击展开协议' + infoTip('TVL 差值估算，含币价波动，非真实资金流入') + dqBadge('chain') + '</div>';
            var chainFlowInit = chainList('7d');
            if (chainFlowInit.length) chainFlowInit.forEach(function (c, i) { chainListInit += chainRow(c, i, '7d'); });
            else chainListInit += '<div class="dim-metric-row"><span class="dim-metric-label">链榜</span><span class="dim-metric-val" style="color:#6b7280">⚠️ 暂无数据</span></div>';

            var sectorFlowHtml = '<div class="dim-card">'
                + '<div class="dim-card-header">'
                + '<span class="dim-card-icon">🔄</span>'
                + '<span class="dim-card-title">板块资金净流入</span>'
                + '<div class="sector-window-switch" id="sector-window-switch">'
                + '<button type="button" class="sw-btn" data-win="1d" onclick="SF.switchWindow(\'1d\')">1d</button>'
                + '<button type="button" class="sw-btn active" data-win="7d" onclick="SF.switchWindow(\'7d\')">7d</button>'
                + '<button type="button" class="sw-btn" data-win="30d" onclick="SF.switchWindow(\'30d\')">30d</button>'
                + '</div>'
                + '<button type="button" class="sf-export-btn" onclick="SF.exportCsv()" title="导出当前周期三榜CSV">导出CSV</button>'
                + '</div>'
                + '<div class="dim-metrics"><div class="sector-flow-cols">'
                + '<div class="sector-flow-col" id="sector-narr-col">' + narrColInit + '</div>'
                + '<div class="sector-flow-col">'
                + '<div id="sector-chain-list">' + chainListInit + '</div>'
                + '<div id="sector-sc-block">' + renderScBlock('7d') + '</div>'
                + '</div>'
                + '</div></div>'
                + '<div class="dim-conclusion" id="sector-flow-footnote">单源失败自动降级标注（绿=精准 / 黄=降级 / 灰=缺失） · 当前周期 7d 三榜同步 · 链净流为 TVL 差值含币价波动</div>'
                + '</div>';
            document.getElementById('sector-flow-full-section').innerHTML = sectorFlowHtml;

            // 背离检测卡（P1-2：健康/危险/背离）
            const divSignals = (data.divergence_signals || {}).signals || [];
            html += `<div class="dim-card">
                <div class="dim-card-header">
                    <span class="dim-card-icon">🛰️</span>
                    <span class="dim-card-title">背离检测</span>
                    <span class="dim-card-score neutral">健康/危险</span>
                </div>
                <div class="dim-metrics">`;
            if (divSignals.length) {
                divSignals.forEach(function (s) {
                    const label = s.label || 'DEGRADED';
                    let cls = 'up', badge = '健康';
                    if (label === 'DANGEROUS') { cls = 'down'; badge = '危险'; }
                    else if (label === 'DIVERGENT') { cls = 'neutral'; badge = '背离'; }
                    else if (label === 'DEGRADED') { badge = '⚠️ 缺失'; }
                    const m = s.metrics || {};
                    const mTxt = Object.entries(m)
                        .filter(function (kv) { return kv[1] !== null && kv[1] !== undefined; })
                        .map(function (kv) {
                            const k = kv[0], v = kv[1];
                            if (typeof v === 'number') {
                                if (Math.abs(v) >= 1e9) return k + ': $' + (v / 1e9).toFixed(2) + 'B';
                                if (Math.abs(v) >= 1e6) return k + ': $' + (v / 1e6).toFixed(1) + 'M';
                                if (Math.abs(v) < 0.01 && v !== 0) return k + ': ' + v.toExponential(2);
                                return k + ': ' + v.toFixed(2);
                            }
                            return k + ': ' + v;
                        })
                        .join(' · ');
                    html += `<div class="dim-metric-row">
                        <span class="dim-metric-label">${s.icon || ''} ${s.name || s.signal} <small style="color:#6b7280">${mTxt}</small></span>
                        <span class="dim-metric-val ${cls}">${badge}</span>
                    </div>`;
                    html += `<div class="dim-conclusion" style="margin-top:2px;padding-top:2px;border-top:none;font-size:11px">${s.interpretation || '数据缺失，无法解读'}</div>`;
                });
            } else {
                html += `<div class="dim-metric-row"><span class="dim-metric-label">背离检测</span><span class="dim-metric-val" style="color:#6b7280">⚠️ 暂无数据</span></div>`;
            }
            html += `</div>
            </div>`;

            // P2-3 高亮信号区（FEAT-HIGHLIGHT-001：优先用精选 highlight_signals）
            const oppList = (data.opportunity_list || {}).opportunities || [];
            const oppExcluded = (data.opportunity_list || {}).excluded || [];
            const highlightList = (data.opportunity_list || {}).highlight_signals || oppList;
            renderSignalHighlight(highlightList, oppExcluded);

            // FEAT-RISK-001: 高危信号
            const riskList = (data.opportunity_list || {}).risk_signals || [];
            renderRiskSignals(riskList);

            // 催化剂事件板块
            const catData = (data.opportunity_list || {}).catalyst_events || {};
            renderCatalystSection(catData);

            // 链上异动板块
            const oaData = (data.opportunity_list || {}).onchain_anomalies || {};
            renderOnchainSection(oaData);

            // 机会清单卡（第五刀：HIGH/MED/LOW 分级渲染 + conviction_score）
            const highOpps = oppList.filter(o => o.conviction_tier === 'HIGH');
            const medOpps = oppList.filter(o => o.conviction_tier === 'MED');
            const lowOpps = oppList.filter(o => !o.conviction_tier || o.conviction_tier === 'LOW');

            // 分级标签
            const tierTags = [];
            if (highOpps.length) tierTags.push(`<span style="display:inline-flex;align-items:center;gap:4px;background:rgba(220,38,38,0.15);color:#f87171;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:700">● HIGH ${highOpps.length}</span>`);
            if (medOpps.length) tierTags.push(`<span style="display:inline-flex;align-items:center;gap:4px;background:rgba(245,158,11,0.15);color:#fbbf24;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:700">● MED ${medOpps.length}</span>`);

            html += `<div class="dim-card" style="border:1px solid ${highOpps.length ? 'rgba(220,38,38,0.4)' : medOpps.length ? 'rgba(245,158,11,0.3)' : '#1e2a3a'}; ${highOpps.length ? 'box-shadow:0 0 20px rgba(220,38,38,0.08)' : ''}">
                <div class="dim-card-header">
                    <span class="dim-card-icon">🎯</span>
                    <span class="dim-card-title">机会清单</span>
                    <span class="dim-card-score neutral" style="display:flex;gap:6px;align-items:center">${tierTags.join('')}<span style="color:#94a3b8;font-size:11px">${oppList.length} 条</span></span>
                </div>
                <div style="display:flex;flex-direction:column;gap:8px">`;

            function renderOpp (o) {
                const tier = o.conviction_tier || '?';
                const score = o.conviction_score != null ? o.conviction_score : '?';
                const isHigh = tier === 'HIGH';
                const isMed = tier === 'MED';

                // Tier 颜色方案
                const borderColor = isHigh ? '#dc2626' : isMed ? '#d97706' : '#475569';
                const glowColor = isHigh ? 'rgba(220,38,38,0.12)' : isMed ? 'rgba(245,158,11,0.08)' : 'transparent';
                const scoreBg = isHigh ? 'rgba(220,38,38,0.2)' : isMed ? 'rgba(245,158,11,0.15)' : 'rgba(71,85,105,0.2)';
                const scoreColor = isHigh ? '#f87171' : isMed ? '#fbbf24' : '#94a3b8';

                // 方向指示
                const dirArrow = o.direction === 'long' ? '↗' : o.direction === 'short' ? '↘' : '→';
                const dirColor = o.direction === 'long' ? '#4ade80' : o.direction === 'short' ? '#f87171' : '#94a3b8';
                const dirLabel = o.direction === 'long' ? '看多' : o.direction === 'short' ? '看空' : '中性';

                // 目标名称样式
                const targetStyle = isHigh ? 'color:#f87171;font-weight:700;font-size:14px' : isMed ? 'color:#fbbf24;font-weight:600;font-size:13px' : 'color:#e2e8f0;font-weight:500;font-size:13px';

                // 触发逻辑分段
                const trigger = o.trigger_logic || '';

                // P1：可操作化按钮
                let actionButtons = '';
                if (o.asset_id) {
                    actionButtons = `<div style="display:flex;align-items:center;gap:8px;margin-top:8px">
                        <a href="/research/${o.asset_id}" target="_blank" style="font-size:11px;color:#60a5fa;text-decoration:none;background:#1e293b;padding:3px 8px;border-radius:4px;border:1px solid #334155">📄 研报</a>
                        <button type="button" class="watch-btn" data-asset-id="${o.asset_id}" data-symbol="${o.target}" style="font-size:11px;color:#e2e8f0;background:#334155;padding:3px 8px;border-radius:4px;border:none;cursor:pointer">🔔 加入观察</button>
                    </div>`;
                }

                return `<div class="opp-card" style="background:#111827;border:1px solid ${borderColor}33;border-left:3px solid ${borderColor};border-radius:8px;padding:12px 14px;${isHigh ? 'box-shadow:0 0 16px ' + glowColor : ''}">
                    <div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:6px">
                        <div style="display:flex;align-items:center;gap:8px">
                            <span style="${targetStyle}">${o.target}</span>
                            <span style="display:inline-flex;align-items:center;gap:3px;font-size:12px;font-weight:600;color:${dirColor}">${dirArrow} ${dirLabel}</span>
                        </div>
                        <div style="display:flex;align-items:center;gap:6px">
                            <span style="font-size:11px;color:#6b7280;background:#1e293b;padding:2px 6px;border-radius:4px">${o.confidence || ''}</span>
                            <span style="display:inline-flex;align-items:center;justify-content:center;min-width:36px;height:24px;background:${scoreBg};color:${scoreColor};border-radius:12px;font-size:12px;font-weight:700;padding:0 6px">${score}</span>
                        </div>
                    </div>
                    <div style="font-size:12px;color:#cbd5e1;line-height:1.5;margin-bottom:6px">${trigger}</div>
                    ${(o.related_dims || []).length ? `<div style="display:flex;flex-wrap:wrap;gap:4px">${(o.related_dims || []).map(d => `<span style="font-size:10px;color:#94a3b8;background:#1e293b;border:1px solid #334155;padding:1px 6px;border-radius:4px">${d}</span>`).join('')}</div>` : ''}
                    ${actionButtons}
                </div>`;
            }

            // HIGH 置顶
            highOpps.forEach(o => { html += renderOpp(o); });
            // MED 次之
            medOpps.forEach(o => { html += renderOpp(o); });
            // LOW 折叠
            if (lowOpps.length) {
                html += `<details style="margin-top:4px"><summary style="font-size:12px;color:#6b7280;cursor:pointer;padding:4px 0">观察池 (${lowOpps.length} 条低置信)</summary>`;
                lowOpps.forEach(o => { html += renderOpp(o); });
                html += `</details>`;
            }

            // P0-3 修复： opportunities 空态时降级展示 excluded（低置信观测池）
            if (!oppList.length && oppExcluded.length) {
                // 按 signal_type 聚合
                const grouped = {};
                oppExcluded.forEach(o => {
                    const st = o.signal_type || 'other';
                    if (!grouped[st]) grouped[st] = [];
                    grouped[st].push(o);
                });

                html += `<div style="margin:12px 0;padding:10px 12px;background:rgba(71,85,105,0.15);border:1px dashed #475569;border-radius:8px">
                    <div style="display:flex;align-items:center;gap:8px;margin-bottom:8px">
                        <span style="font-size:13px;color:#e2e8f0;font-weight:600">🔭 低置信观测池</span>
                        <span style="font-size:11px;color:#94a3b8">当前无 HIGH/MED 信号，以下 ${oppExcluded.length} 条为引擎算出的低置信候选</span>
                    </div>`;

                Object.keys(grouped).forEach(st => {
                    const items = grouped[st];
                    const stMap = (typeof SIGNAL_TYPE_LABEL !== 'undefined' ? SIGNAL_TYPE_LABEL : {}) || {};
                    const typeLabel = (stMap[st] || { label: st }).label;
                    html += `<details style="margin-bottom:6px" open>
                        <summary style="font-size:12px;color:#94a3b8;cursor:pointer;padding:4px 0;display:flex;align-items:center;gap:6px">
                            <span style="background:#1e293b;padding:1px 6px;border-radius:4px">${typeLabel}</span>
                            <span>${items.length} 条</span>
                        </summary>
                        <div style="opacity:0.85">`;
                    items.forEach(o => { html += renderOpp(o); });
                    html += `</div></details>`;
                });

                html += `</div>`;
            } else if (!oppList.length) {
                html += `<div style="text-align:center;padding:20px;color:#6b7280">⚠️ 暂无高置信机会</div>`;
            }
            if (oppExcluded.length && oppList.length) {
                html += `<div style="font-size:11px;color:#6b7280;margin-top:6px;padding:4px 8px;background:#1e293b;border-radius:4px">已剔除低置信 ${oppExcluded.length} 条（可追溯）</div>`;
            }
            html += `</div>
            </div>`;

            // 事件日历（独立信息栏，不参与子分）
            // 2026-12-26：宏观日程改由 macro_calendar.py 从 FOMC / FRED 官方页实时解析
            // 未来 30 天，过期条目自动过滤；代币事件仍来自 biz.asset_unlock_event。
            const eventCal = data.event_calendar || {};
            const macroMeta = eventCal.macro_meta || {};
            const macroEvts = eventCal.hardcoded || [];
            const tokenEvts = (eventCal.unlock || []).concat(eventCal.token_events || []);
            const tokenEvtsShown = tokenEvts.slice(0, 15);
            const macroStatus = macroMeta.status || 'ok';
            const macroStatusTxt = macroStatus === 'ok' ? '官方已核验' : macroStatus === 'stale_cache' ? '缓存降级' : '源不可用';
            html += `<div class="dim-card">
                <div class="dim-card-header">
                    <span class="dim-card-icon">📅</span>
                    <span class="dim-card-title">事件日历</span>
                    <span class="dim-card-score neutral">仅展示 · 宏观 ${macroEvts.length} / 代币 ${tokenEvts.length}</span>
                </div>
                <div class="dim-metrics">
                    ${macroEvts.map(evt => `
                        <div class="dim-metric-row">
                            <span class="dim-metric-label">${evt.date}${evt.impact === 'high' ? ' · 高影响' : ''}</span>
                            <span class="dim-metric-val">${evt.event}${evt.time_note ? ` <small style="color:#6b7280">${evt.time_note}</small>` : ''}</span>
                        </div>
                    `).join('')}
                    ${!macroEvts.length ? `
                        <div class="dim-metric-row">
                            <span class="dim-metric-label">—</span>
                            <span class="dim-metric-val" style="color:#6b7280">未来 30 天无已核验宏观日程</span>
                        </div>` : ''}
                    ${tokenEvtsShown.map(evt => `
                        <div class="dim-metric-row">
                            <span class="dim-metric-label">${evt.date || 'TBD'}</span>
                            <span class="dim-metric-val">${evt.event}</span>
                        </div>
                    `).join('')}
                    ${tokenEvts.length > tokenEvtsShown.length ? `
                        <div class="dim-metric-row">
                            <span class="dim-metric-label">…</span>
                            <span class="dim-metric-val" style="color:#6b7280">另有 ${tokenEvts.length - tokenEvtsShown.length} 条代币事件未展示</span>
                        </div>` : ''}
                </div>
                <div class="dim-conclusion">宏观源：FOMC/FRED 官方日历（未来 30 天 · ${macroStatusTxt}）；BLS CPI/NFP 不可达未列。代币源：biz.asset_unlock_event（未来 33 天）</div>
            </div>`;

            // CM MVRV 估值热度卡
            try {
                const mvrvRes = await fetch('/api/cm/mvrv');
                const mvrvData = await mvrvRes.json();
                if (mvrvData.ok && mvrvData.cm_mvrv && mvrvData.cm_mvrv.length) {
                    const mvrvList = mvrvData.cm_mvrv;
                    const hasExtreme = mvrvList.some(m => m.extreme !== 'NONE');
                    html += `<div class="dim-card ${hasExtreme ? 'extreme-high' : ''}">
                        <div class="dim-card-header">
                            <span class="dim-card-icon">🌡️</span>
                            <span class="dim-card-title">MVRV 估值热度</span>
                            <span class="dim-card-score neutral">${mvrvList.length} 币</span>
                        </div>
                        <div class="dim-metrics">
                            ${mvrvList.map(m => {
                        const cls = m.extreme === 'HIGH' ? 'extreme-high' : m.extreme === 'LOW' ? 'extreme-low' : '';
                        const badge = m.extreme !== 'NONE'
                            ? `<span class="extreme-badge ${m.extreme.toLowerCase()}">${m.extreme === 'HIGH' ? '▲' : '▼'}</span>`
                            : '';
                        const pctTxt = m.pct_full != null ? m.pct_full.toFixed(0) + '%' : '-';
                        return `<div class="dim-metric-row">
                                    <span class="dim-metric-label">${m.symbol.toUpperCase()} <small style="color:#6b7280">MVRV ${m.value != null ? m.value.toFixed(2) : '-'}</small></span>
                                    <span class="dim-metric-val ${cls}">${pctTxt}${badge}</span>
                                </div>`;
                    }).join('')}
                        </div>
                        <div class="dim-conclusion">数据源: CoinMetrics Community（更新至 ${mvrvData.metric_date || '未知'}）</div>
                    </div>`;
                }
            } catch (e) {
                // MVRV 加载失败不阻塞大盘
            }

            // CM 链上活跃度卡
            try {
                const actRes = await fetch('/api/cm/activity');
                const actData = await actRes.json();
                if (actData.ok && actData.cm_activity && actData.cm_activity.length) {
                    const actList = actData.cm_activity;
                    const hasSignal = actList.some(a => a.signals && a.signals.length);
                    html += `<div class="dim-card ${hasSignal ? 'extreme-high' : ''}">
                        <div class="dim-card-header">
                            <span class="dim-card-icon">📊</span>
                            <span class="dim-card-title">链上活跃度</span>
                            <span class="dim-card-score neutral">${actList.length} 币</span>
                        </div>
                        <div class="dim-metrics">
                            ${actList.map(a => {
                        const adrColor = a.adr_pct != null && a.adr_pct < 20 ? '#00c087' : a.adr_pct != null && a.adr_pct > 80 ? '#ff5b5b' : '#e0e6ed';
                        const txColor = a.tx_pct != null && a.tx_pct < 20 ? '#00c087' : a.tx_pct != null && a.tx_pct > 80 ? '#ff5b5b' : '#e0e6ed';
                        const roiTag = a.roi_30d != null
                            ? (a.roi_30d < 0 ? '<span style="color:#ff5b5b">亏损</span>' : '<span style="color:#00c087">盈利</span>')
                            : '-';
                        const signals = (a.signals || []).map(s => '<span style="color:#f0b90b;font-size:10px">' + s + '</span>').join(' ');
                        return `<div class="dim-metric-row">
                                    <span class="dim-metric-label">${a.symbol.toUpperCase()} <small style="color:${adrColor}">活跃${a.adr_pct != null ? a.adr_pct.toFixed(0) + '%' : '-'}</small> <small style="color:${txColor}">交易${a.tx_pct != null ? a.tx_pct.toFixed(0) + '%' : '-'}</small></span>
                                    <span class="dim-metric-val">${roiTag} ${signals}</span>
                                </div>`;
                    }).join('')}
                        </div>
                        <div class="dim-conclusion">绿=历史低位 | 红=历史过热 | 全部币种展示${actData.metric_date ? ' | 更新至 ' + actData.metric_date : ''}</div>
                    </div>`;
                }
            } catch (e) {
                // 活跃度加载失败不阻塞大盘
            }

            // CM 估值锚卡
            try {
                const valRes = await fetch('/api/cm/valuation');
                const valData = await valRes.json();
                if (valData.ok && valData.cm_valuation && valData.cm_valuation.length) {
                    const valList = valData.cm_valuation;
                    const hasMismatch = valList.some(v => v.cap_consistency === 'mismatch');
                    html += `<div class="dim-card ${hasMismatch ? 'extreme-high' : ''}">
                        <div class="dim-card-header">
                            <span class="dim-card-icon">💎</span>
                            <span class="dim-card-title">估值锚</span>
                            <span class="dim-card-score neutral">${valList.length} 币</span>
                        </div>
                        <div class="dim-metrics">
                            ${valList.map(v => {
                        const priceTxt = v.price_usd != null ? (v.price_usd >= 1 ? '$' + v.price_usd.toFixed(2) : '$' + v.price_usd.toPrecision(4)) : '-';
                        const mcapTxt = v.market_cap != null ? (v.market_cap >= 1e12 ? '$' + (v.market_cap / 1e12).toFixed(2) + 'T' : v.market_cap >= 1e9 ? '$' + (v.market_cap / 1e9).toFixed(2) + 'B' : '$' + (v.market_cap / 1e6).toFixed(0) + 'M') : '-';
                        const supplyTxt = v.supply != null ? (v.supply >= 1e9 ? (v.supply / 1e9).toFixed(1) + 'B' : v.supply >= 1e6 ? (v.supply / 1e6).toFixed(0) + 'M' : v.supply.toFixed(0)) : '-';
                        const mvrvCls = v.mvrv != null ? (v.mvrv > 1.5 ? 'extreme-high' : v.mvrv < 0.8 ? 'extreme-low' : '') : '';
                        const mvrvTxt = v.mvrv != null ? v.mvrv.toFixed(2) : '-';
                        const mismatchTag = v.cap_consistency === 'mismatch' ? '<span style="color:#f0b90b;font-size:10px;margin-left:4px">⚠ 市值≠单价×供应</span>' : '';
                        return `<div class="dim-metric-row">
                                    <span class="dim-metric-label">${v.symbol.toUpperCase()} <small style="color:#6b7280">${priceTxt} · 供应${supplyTxt}</small>${mismatchTag}</span>
                                    <span class="dim-metric-val ${mvrvCls}">${mcapTxt} · MVRV ${mvrvTxt}</span>
                                </div>`;
                    }).join('')}
                        </div>
                        <div class="dim-conclusion">市值=单价×供应 | MVRV>1.5偏贵 &lt;0.8偏便宜 | 黄标=源数据口径不一致${valData.metric_date ? ' | 更新至 ' + valData.metric_date : ''}</div>
                    </div>`;
                }
            } catch (e) {
                // 估值锚加载失败不阻塞大盘
            }

            // GitHub 活跃度卡
            try {
                const ghRes = await fetch('/api/github/overview');
                const ghData = await ghRes.json();
                if (ghData.ok && ghData.total > 0) {
                    const staleTxt = ghData.stale_count > 0
                        ? `<span style="color:#ff5b5b">${ghData.stale_count} 个僵尸</span>`
                        : '<span style="color:#00c087">无僵尸</span>';
                    html += `<div class="dim-card">
                        <div class="dim-card-header">
                            <span class="dim-card-icon">💻</span>
                            <span class="dim-card-title">GitHub 活跃度</span>
                            <span class="dim-card-score neutral">${ghData.active_count} 活跃 · ${staleTxt}</span>
                        </div>
                        <div class="dim-metrics">
                            ${(ghData.active_top10 || []).map(r => {
                        const pushTxt = r.days_since_push != null ? r.days_since_push + '天前' : '-';
                        const langTxt = r.language ? `<small style="color:#6b7280">${r.language}</small>` : '';
                        return `<div class="dim-metric-row">
                                    <span class="dim-metric-label">${r.owner}/${r.repo} ${langTxt}</span>
                                    <span class="dim-metric-val">⭐${r.stars || 0} · 提交${r.commits_52w || 0}/年 · ${pushTxt}</span>
                                </div>`;
                    }).join('')}
                            ${(ghData.stale_top10 || []).map(r => {
                        const pushTxt = r.days_since_push != null ? r.days_since_push + '天前' : '-';
                        return `<div class="dim-metric-row" style="opacity:0.7">
                                    <span class="dim-metric-label" style="color:#ff5b5b">💀 ${r.owner}/${r.repo}</span>
                                    <span class="dim-metric-val" style="color:#ff5b5b">僵尸 ${pushTxt}</span>
                                </div>`;
                    }).join('')}
                        </div>
                        <div class="dim-conclusion">僵尸 = 90天无 push | 数据源: GitHub API</div>
                    </div>`;
                }
            } catch (e) {
                // GitHub 活跃度加载失败不阻塞大盘
            }

            // 黑客事件卡
            try {
                const hackRes = await fetch('/api/hack/feed');
                const hackData = await hackRes.json();
                if (hackData.ok && hackData.events && hackData.events.length) {
                    const events = hackData.events.slice(0, 10);
                    const totalLoss = events.reduce((s, e) => s + (e.amount_usd || 0), 0);
                    const lossTxt = totalLoss >= 1e9 ? '$' + (totalLoss / 1e9).toFixed(1) + 'B'
                        : totalLoss >= 1e6 ? '$' + (totalLoss / 1e6).toFixed(0) + 'M' : '$' + totalLoss.toFixed(0);
                    html += `<div class="dim-card">
                        <div class="dim-card-header">
                            <span class="dim-card-icon">🚨</span>
                            <span class="dim-card-title">安全事件</span>
                            <span class="dim-card-score neutral">${events.length} 起 · 损失 ${lossTxt}</span>
                        </div>
                        <div class="dim-metrics">
                            ${events.map(e => {
                        const amtTxt = e.amount_usd != null
                            ? (e.amount_usd >= 1e9 ? '$' + (e.amount_usd / 1e9).toFixed(1) + 'B'
                                : e.amount_usd >= 1e6 ? '$' + (e.amount_usd / 1e6).toFixed(0) + 'M'
                                    : '$' + e.amount_usd.toFixed(0))
                            : '-';
                        const chainTxt = (e.chain || []).join(', ') || '-';
                        const bridgeTag = e.bridge_hack ? ' <small style="color:#f0b90b">跨链桥</small>' : '';
                        return `<div class="dim-metric-row">
                                    <span class="dim-metric-label">${e.hack_date || '?'} ${e.name || e.asset_name || '?'}${bridgeTag}</span>
                                    <span class="dim-metric-val" style="color:#ff5b5b">${amtTxt}</span>
                                </div>`;
                    }).join('')}
                        </div>
                        <div class="dim-conclusion">数据源: DefiLlama /hacks | 仅展示近期事件</div>
                    </div>`;
                }
            } catch (e) {
                // 黑客事件加载失败不阻塞大盘
            }

            // 融资轮次卡
            try {
                const fundRes = await fetch('/api/funding/rounds');
                const fundData = await fundRes.json();
                if (fundData.ok && fundData.rounds && fundData.rounds.length) {
                    const rounds = fundData.rounds.slice(0, 10);
                    const totalRaise = rounds.reduce((s, r) => s + (r.amount_millions || 0), 0);
                    const raiseTxt = totalRaise >= 1000 ? '$' + (totalRaise / 1000).toFixed(1) + 'B'
                        : '$' + totalRaise.toFixed(0) + 'M';
                    const cutoffTxt = fundData.data_cutoff ? `数据截止 ${fundData.data_cutoff}` : '';
                    html += `<div class="dim-card">
                        <div class="dim-card-header">
                            <span class="dim-card-icon">💰</span>
                            <span class="dim-card-title">近期融资</span>
                            <span class="dim-card-score neutral">${rounds.length} 轮 · ${raiseTxt}</span>
                        </div>
                        <div class="dim-metrics">
                            ${rounds.map(r => {
                        const amtTxt = r.amount_millions != null
                            ? (r.amount_millions >= 1000 ? '$' + (r.amount_millions / 1000).toFixed(1) + 'B'
                                : '$' + r.amount_millions.toFixed(0) + 'M')
                            : '-';
                        const roundTxt = r.round || '-';
                        const leadTxt = (r.lead_investors || []).slice(0, 2).join(', ');
                        return `<div class="dim-metric-row">
                                    <span class="dim-metric-label">${r.raise_date || '?'} ${r.protocol || r.asset_name || '?'} <small style="color:#6b7280">${roundTxt}</small></span>
                                    <span class="dim-metric-val" style="color:#00c087">${amtTxt}${leadTxt ? ' <small style="color:#6b7280">' + leadTxt + '</small>' : ''}</span>
                                </div>`;
                    }).join('')}
                        </div>
                        <div class="dim-conclusion">数据源: DefiLlama /raises | ${cutoffTxt || '更新频率较慢'}</div>
                    </div>`;
                }
            } catch (e) {
                // 融资轮次加载失败不阻塞大盘
            }

            grid.innerHTML = html;

            // 隐藏旧的综合结论区域（如果存在）
            const sumEl = document.getElementById('overview-summary');
            if (sumEl) sumEl.style.display = 'none';
        }

        // ── P2-3 高亮信号渲染 ──
        // 刀3（2026-09-26 审计·P1-A）：层级判定单一真源 = conviction_tier。
        // 此前写法 `(conviction_tier||confidence)==='HIGH' || confidence==='high'`
        // 是双轨：tier 为 MED 而 confidence 硬编码为 'high' 时会进高置信区，
        // 卡片同时显示"中置信"徽章与 HIGH 分组（自相矛盾）。后端 _push_opportunity
        // 已把 confidence 由 tier 派生，这里 tier 缺失（旧数据/非规则来源）才回退 confidence。
        function signalLevelOf (o) {
            var tier = o && o.conviction_tier != null ? String(o.conviction_tier).toUpperCase() : '';
            if (tier === 'HIGH') return 'high';
            if (tier === 'MED') return 'medium';
            if (tier === 'LOW') return 'low';
            var conf = o && o.confidence != null ? String(o.confidence).toLowerCase() : '';
            if (conf === 'high') return 'high';
            if (conf === 'medium') return 'medium';
            if (conf === 'low') return 'low';
            return 'medium';
        }

        function renderSignalHighlight (oppList, oppExcluded) {
            const container = document.getElementById('signal-highlight-content');
            const countEl = document.getElementById('signal-count');
            if (!container) return;

            const highItems = oppList.filter(function (o) { return signalLevelOf(o) === 'high'; });
            const medItems = oppList.filter(function (o) { return signalLevelOf(o) === 'medium'; });
            const total = highItems.length + medItems.length;

            // C2（FIX-DETERMINACY-002，2026-09-27）：HIGH 席位成色一等公民。
            // 此前「有回测背书」与「从未回测（exempt/missing）」在 HIGH 区无从区分，
            // 只能逐卡看角标；这里在顶部给出占比，占比本身成为可见指标。
            // 判定与后端 _calibration_status 同源（calibrated=true / state=calibrated_ok）。
            var _calibOk = 0;
            highItems.forEach(function (o) {
                var cs = o.calibration_status || {};
                if (cs.calibrated === true || cs.state === 'calibrated_ok') _calibOk++;
            });
            var _unbacked = highItems.length - _calibOk;

            countEl.textContent = total > 0 ? total + ' 条信号' : '0 条';

            if (total === 0) {
                const excludedTxt = oppExcluded && oppExcluded.length > 0
                    ? '<div class="signal-empty-sub">已过滤低置信 ' + oppExcluded.length + ' 条</div>'
                    : '';
                container.innerHTML =
                    '<div class="signal-empty">' +
                    '<div class="signal-empty-icon">📡</div>' +
                    '今日无高置信信号' +
                    excludedTxt +
                    '</div>';
                return;
            }

            // FEAT-HIGHLIGHT-004: 折叠逻辑
            var COLLAPSE_THRESHOLD = 6;
            var showAll = window.__signalShowAll || false;
            var renderList = [];
            var collapsedCount = 0;
            if (total > COLLAPSE_THRESHOLD && !showAll) {
                var maxMed = Math.max(0, COLLAPSE_THRESHOLD - highItems.length);
                renderList = highItems.concat(medItems.slice(0, maxMed));
                collapsedCount = medItems.length - maxMed;
            } else {
                renderList = highItems.concat(medItems);
            }

            let html = '';
            // C2：高亮区顶部成色指标（仅在有 HIGH 席位时显示）
            if (highItems.length > 0) {
                html += '<div class="signal-high-credibility" title="HIGH 席位成色：'
                    + '「已校准背书」= 该信号类型有回测命中率支持；'
                    + '「未回测」= 属豁免集合或未进校准表，无历史背书。'
                    + '未回测类型默认封顶 MED，不在本区。">'
                    + 'HIGH ' + highItems.length + '：已校准背书 ' + _calibOk
                    + ' / 未回测 ' + _unbacked + '</div>';
            }
            html += '<div class="signal-list">';
            renderList.forEach(function (o) {
                var lvl = signalLevelOf(o) === 'high' ? 'high' : 'medium';
                html += renderSignalItem(o, lvl);
            });
            html += '</div>';

            // FEAT-HIGHLIGHT-004: 折叠展开按钮
            if (collapsedCount > 0) {
                html += '<div style="text-align:center"><button type="button" class="signal-collapse-btn" onclick="window.__signalShowAll=true;renderSignalHighlight(window.__signalOppList,window.__signalOppExcluded)">展开全部(' + total + ')</button></div>';
            }

            container.innerHTML = html;
            // 保存引用供折叠按钮回调
            window.__signalOppList = oppList;
            window.__signalOppExcluded = oppExcluded;

            // 收集高亮信号中的币种符号（供变化榜 ⭐ 标记）
            highlightSignalSymbols = new Set();
            (oppList || []).forEach(function (o) {
                var syms = o.involved_symbols || [];
                if (Array.isArray(syms)) {
                    syms.forEach(function (s) { if (s) highlightSignalSymbols.add(String(s).toUpperCase()); });
                }
                if (o.target && /^[A-Z0-9]{2,10}$/.test(o.target.toUpperCase())) {
                    highlightSignalSymbols.add(o.target.toUpperCase());
                }
            });
        }

        // ── FEAT-RISK-001: 高危信号渲染 ──
        function renderRiskSignals (riskList) {
            const container = document.getElementById('risk-signal-content');
            const countEl = document.getElementById('risk-signal-count');
            if (!container) return;

            const highItems = riskList.filter(function (o) { return signalLevelOf(o) === 'high'; });
            const medItems = riskList.filter(function (o) { return signalLevelOf(o) === 'medium'; });
            const lowItems = riskList.filter(function (o) { return signalLevelOf(o) === 'low'; });
            const total = riskList.length;

            countEl.textContent = total > 0 ? total + ' 条风险' : '0 条';

            if (total === 0) {
                container.innerHTML =
                    '<div class="signal-empty">' +
                    '<div class="signal-empty-icon">🛡️</div>' +
                    '暂无高危信号' +
                    '<div class="signal-empty-sub">市场整体风险可控</div>' +
                    '</div>';
                return;
            }

            // 折叠逻辑（同高亮信号）
            var COLLAPSE_THRESHOLD = 6;
            var showAll = window.__riskShowAll || false;
            var renderList = [];
            var collapsedCount = 0;
            if (total > COLLAPSE_THRESHOLD && !showAll) {
                // 按 high → medium → low 排序后截断，保证 high 全展示且 low 不被静默丢弃
                renderList = highItems.concat(medItems, lowItems).slice(0, COLLAPSE_THRESHOLD);
                collapsedCount = total - renderList.length;
            } else {
                renderList = highItems.concat(medItems, lowItems);
            }

            let html = '<div class="signal-list">';
            renderList.forEach(function (o) {
                var lvl = signalLevelOf(o) === 'high' ? 'high' : 'medium';
                html += renderSignalItem(o, lvl);
            });
            html += '</div>';

            if (collapsedCount > 0) {
                html += '<div style="text-align:center"><button type="button" class="signal-collapse-btn" onclick="window.__riskShowAll=true;renderRiskSignals(window.__riskList)">展开全部(' + total + ')</button></div>';
            }

            container.innerHTML = html;
            window.__riskList = riskList;

            // 收集高危信号中的币种符号（供变化榜 ⚠️ 标记）
            riskSignalSymbols = new Set();
            riskList.forEach(function (o) {
                var syms = o.involved_symbols || [];
                if (Array.isArray(syms)) {
                    syms.forEach(function (s) { if (s) riskSignalSymbols.add(String(s).toUpperCase()); });
                }
                if (o.target && /^[A-Z0-9]{2,10}$/.test(o.target.toUpperCase())) {
                    riskSignalSymbols.add(o.target.toUpperCase());
                }
            });
        }

        // ── FEAT-HIGHLIGHT-004: 信号类型映射表 ──
        var SIGNAL_TYPE_LABEL = {
            mvrv_deep_under: { label: 'MVRV深度低估', cls: 'st-mvrv' },
            mvrv_under_watch: { label: 'MVRV观察', cls: 'st-mvrv' },
            mvrv_watch: { label: 'MVRV观察', cls: 'st-mvrv' },
            mvrv_deep_over: { label: 'MVRV极度高估', cls: 'st-mvrv' },
            mvrv_over_watch: { label: 'MVRV高估观察', cls: 'st-mvrv' },
            fng_extreme: { label: '恐贪极值', cls: 'st-fng' },
            leverage_extreme: { label: '杠杆极值', cls: 'st-lev' },
            stablecoin_inflow: { label: '稳定币净流入', cls: 'st-stable' },
            etf_flow: { label: 'ETF资金流', cls: 'st-etf' },
            btc_left_accum: { label: 'BTC左侧积累', cls: 'st-btc' },
            cm_adoption_divergence: { label: 'CM采用背离', cls: 'st-cm' },
            catalyst: { label: '催化剂驱动', cls: 'st-catalyst' },
            conflict_game: { label: '多空博弈', cls: 'st-other' },
            whale_flow: { label: '链上巨鲸', cls: 'st-whale' },
            github_activity: { label: '开发活跃', cls: 'st-dev' },
            token_unlock: { label: '解锁抛压', cls: 'st-unlock' },
            kol_onchain: { label: 'KOL链上', cls: 'st-kol' },
            funding: { label: '融资落地', cls: 'st-other' },
            // FEAT-SIGNAL-SRC 新增
            price_surge: { label: '价格暴涨', cls: 'st-price' },
            price_crash: { label: '价格暴跌', cls: 'st-price' },
            price_volume_surge: { label: '量价齐升', cls: 'st-volume' },
            volume_surge: { label: '成交量异动', cls: 'st-volume' },
            sector_inflow: { label: '赛道资金流入', cls: 'st-sector' },
            sector_outflow: { label: '赛道资金流出', cls: 'st-sector' },
            // D2（2026-09-22 审计）：叙事/链净流入信号补齐 signal_type 后的前端标签
            narrative: { label: '赛道流入', cls: 'st-sector' },
            chain_inflow: { label: '链净流入', cls: 'st-sector' },
        };

        function renderSignalItem (o, level) {
            var cls = level === 'high' ? 'signal-item-high' : 'signal-item-medium';
            var badgeCls = level === 'high' ? 'signal-badge-high' : 'signal-badge-medium';
            var confLabel = level === 'high' ? '高置信' : '中置信';
            var dirLabel = o.direction === 'long' ? '多' : o.direction === 'short' ? '空' : '中性';
            var dirCls = o.direction === 'long' ? 'signal-dir-long' : o.direction === 'short' ? 'signal-dir-short' : '';
            var dims = (o.related_dims || []).join(', ');
            var score = o.conviction_score != null ? o.conviction_score : '?';
            var scoreNum = o.conviction_score != null ? Number(o.conviction_score) : 0;
            var scoreBar = o.conviction_score != null
                ? '<div class="signal-cs-wrap"><div class="signal-cs-bar" style="width:' + Math.min(100, Math.max(0, scoreNum)) + '%;background:' + (scoreNum >= 75 ? '#22c55e' : scoreNum >= 55 ? '#f0b90b' : '#6b7280') + '"></div></div>'
                : '';

            // FEAT-HORIZON-001: 周期标签 + 衰减进度
            var HORIZON_LABEL = { short: '短期', medium: '中期', long: '长期' };
            var HORIZON_CLS = { short: 'hz-short', medium: 'hz-medium', long: 'hz-long' };
            var horizon = o.horizon || 'medium';
            var horizonLabel = HORIZON_LABEL[horizon] || '中期';
            var horizonCls = HORIZON_CLS[horizon] || 'hz-medium';
            var expireDays = o.expire_days || 14;
            var daysOld = o.days_old != null ? o.days_old : 0;
            var remainPct = Math.max(0, Math.min(100, (1 - daysOld / expireDays) * 100));
            var decayedScore = o.decayed_score != null ? o.decayed_score : null;
            var decayedDisplay = decayedScore != null ? decayedScore.toFixed(0) : '';
            var horizonBadge = '<span class="signal-horizon ' + horizonCls + '">' + horizonLabel + '</span>';

            // 衰减进度条（显示信号剩余有效期）
            var decayBar = '';
            if (decayedScore != null && o.conviction_score != null) {
                var decayColor = remainPct > 60 ? '#22c55e' : remainPct > 30 ? '#f0b90b' : '#ef4444';
                decayBar = '<div class="signal-decay-wrap" title="信号有效期：' + expireDays + '天，已过 ' + daysOld + ' 天（剩 ' + remainPct.toFixed(0) + '%）">' +
                    '<div class="signal-decay-bar" style="width:' + remainPct.toFixed(0) + '%;background:' + decayColor + '"></div>' +
                    '<span class="signal-decay-text">剩 ' + Math.round(remainPct) + '% · ' + decayedDisplay + '分</span>' +
                    '</div>';
            }

            // 估值过滤器提示
            var valFilterNote = o.valuation_filter_note ? '<div class="signal-val-filter">🔊 ' + escapeHtml(o.valuation_filter_note) + '</div>' : '';

            // M2-A1（2026-09-28）：档位被降档（或早报兜底）时给出原因，避免「78 分却是 MED」无从理解。
            var _demoteTxt = o.display_note || o.tier_demote_reason || '';
            var demoteLine = _demoteTxt ? '<div class="signal-demote">⬇️ 降档说明：' + escapeHtml(_demoteTxt) + '</div>' : '';

            // 多信号合并：all_signals 数组（主卡 + 其他信号）
            var allSignals = o.all_signals && o.all_signals.length ? o.all_signals : [o];
            var isMerged = allSignals.length > 1;

            // 信号类型标签（可能多个）
            var typeBadges = allSignals.map(function (s) {
                var st = SIGNAL_TYPE_LABEL[s.signal_type] || { label: (s.signal_type || '信号'), cls: 'st-other' };
                return '<span class="signal-type ' + st.cls + '">' + escapeHtml(st.label) + '</span>';
            }).join('');

            // 共振角标
            var resonanceBadge = isMerged
                ? '<span class="signal-resonance">💫 ' + allSignals.length + '信号共振</span>'
                : '';

            // FEAT-HIGHLIGHT-004: 关键数值直显（主卡的）
            var km = o.key_metric ? '<span class="signal-km">' + escapeHtml(o.key_metric) + '</span>' : '';

            // FEAT-HIGHLIGHT-004: 强度拆解（主卡）
            var strength = o.conviction_strength != null ? o.conviction_strength : scoreNum;
            var bonus = o.resonance_bonus != null ? ('共振 +' + o.resonance_bonus) : '';
            var regime = o.regime_mult != null ? ('周期 ×' + Number(o.regime_mult).toFixed(2)) : '';
            var strengthTooltip = '最终置信分 = 基础强度 × 周期乘子 + 共振加分\n\n' +
                '• 基础强度：从估值/资金/动量等多轴加权得出的原始置信度（0-100）\n' +
                '• 共振加分：多个独立信号源同向确认时叠加（每多一个 +6 分，上限 +18）\n' +
                '• 周期乘子：根据 BTC 市场周期相位调制（底部1.10~1.15× 放大，顶部0.80~0.85× 收敛，中期1.00×）';
            var strengthLine = (o.conviction_strength != null)
                ? '<div class="signal-strength" title="' + strengthTooltip.replace(/\n/g, '&#10;') + '">' +
                '强度 ' + strength + ' · ' + bonus + ' · ' + regime +
                ' <span class="signal-strength-hint">ⓘ</span>' +
                '</div>'
                : '';

            // OPT-HL-DETERMINACY-001 / A2：事件强度主轴 + 共振数（让"确定性"可解释）
            var eventStrengthLine = (o.event_strength != null)
                ? '<div class="signal-event-strength" title="事件强度：信号自带真实事件量（金额/变化率）的连续度量，0-100；共振×N = 同标的不同信号类型数">' +
                '事件强度 ' + o.event_strength +
                (o.resonance_count ? ' · 共振×' + o.resonance_count : '') +
                '</div>'
                : '';

            // FEAT-HIGHLIGHT-004: HIGH 角标
            // P1-2（2026-09-18 审计）：AI 已降级（should_highlight=false）的卡片不挂 🔥HIGH，
            // 避免"AI 中性谨慎 + 系统 HIGH 看多"同屏打架。
            var fireBadge = level === 'high' && !o._ai_downgraded ? '<span class="signal-fire">🔥 HIGH</span>' : '';

            // 刀2 复验 47bcb4d §五 #1：回测校准状态角标。
            // 此前「calibrated_ok（有回测背书）」与「表中无此类型/豁免未回测」在 API 上同形，
            // HIGH 卡无法自证「高确定性」是否有经验支撑。此处按 status.state 显式区分：
            //   已校准背书 → 绿标；已回测但降权 → 黄标；未校准/未回测 → 灰标。
            var calibBadge = '';
            var cs = o.calibration_status;
            if (cs && cs.state) {
                var csNote = cs.note || '';
                if (cs.state === 'calibrated_ok') {
                    calibBadge = '<span class="signal-calib signal-calib-ok" title="' + escapeHtml(csNote) + '">✔ 已校准背书</span>';
                } else if (cs.state === 'decayed') {
                    calibBadge = '<span class="signal-calib signal-calib-decay" title="' + escapeHtml(csNote) + '">↓ 已降权</span>';
                } else {
                    calibBadge = '<span class="signal-calib signal-calib-none" title="' + escapeHtml(csNote) + '">未校准</span>';
                }
            }

            // P1-2：事件驱动直通徽章（AI 不认可但规则保留）
            // 刀4（2026-09-26 审计·P1-B）：v1/v2 富化现在统一带 ai_endorsed 标记，
            // 与 _ai_downgraded 互斥渲染（downgraded 已含"直通"语义，避免双徽章重复）。
            var bypassBadge = (o._ai_downgraded || o._ai_filter_bypassed)
                ? '<span class="signal-bypass" title="' + escapeHtml(o._ai_filter_reason || '事件驱动信号，按规则直通保留，AI 未背书') + '">⚡ 事件驱动直通</span>'
                : (o.ai_endorsed === false
                    ? '<span class="signal-bypass" title="AI 已评审但未背书，档位已自动降一级">⚠ AI 未背书</span>'
                    : '');

            // 主因轴：从 breakdown 取贡献最高（方案 A）
            var mainReason = '';
            var bd = o.conviction_breakdown && o.conviction_breakdown.axes;
            if (bd) {
                var top = null, topC = -1;
                for (var k in bd) { if (bd[k].contribution > topC) { topC = bd[k].contribution; top = k; } }
                var labelMap = { mvrv: 'MVRV估值', funding: '资金费率', netflow: '链上净流', stable: '稳定币流', roi: 'ROI动量', catalyst: '催化情绪' };
                if (top) mainReason = '主因：' + (labelMap[top] || top);
            }

            // ── 多信号原由区块（合并卡片才有）──
            var multiSignalHtml = '';
            if (isMerged) {
                multiSignalHtml = '<div class="signal-multi-block">' +
                    '<div class="signal-multi-title">📊 全部信号原由（' + allSignals.length + '个）</div>';
                allSignals.forEach(function (s, idx) {
                    var sSt = SIGNAL_TYPE_LABEL[s.signal_type] || { label: (s.signal_type || '信号'), cls: 'st-other' };
                    var sDir = s.direction === 'long' ? '多' : s.direction === 'short' ? '空' : '中性';
                    var sDirCls = s.direction === 'long' ? 'signal-dir-long' : s.direction === 'short' ? 'signal-dir-short' : '';
                    var sScore = s.conviction_score != null ? s.conviction_score : '?';
                    var sKm = s.key_metric ? '<span class="signal-multi-km">' + escapeHtml(s.key_metric) + '</span>' : '';
                    multiSignalHtml += '<div class="signal-multi-item">' +
                        '<div class="signal-multi-header">' +
                        '<span class="signal-multi-idx">' + (idx + 1) + '</span>' +
                        '<span class="signal-type ' + sSt.cls + '">' + escapeHtml(sSt.label) + '</span>' +
                        '<span class="signal-dir ' + sDirCls + '">' + sDir + '</span>' +
                        sKm +
                        '<span class="signal-multi-score">conv ' + sScore + '</span>' +
                        '</div>' +
                        (s.trigger_logic ? '<div class="signal-multi-logic">' + escapeHtml(s.trigger_logic) + '</div>' : '') +
                        '</div>';
                });
                multiSignalHtml += '</div>';
            }

            // ── 催化剂事件列表（从 all_signals 中找 catalyst 类型）──
            var catalystHtml = '';
            var catSignal = allSignals.find(function (s) {
                return s.signal_type === 'catalyst' && s.catalyst_events && s.catalyst_events.length;
            });
            if (catSignal) {
                catalystHtml = '<div class="signal-catalyst-events">' +
                    '<div class="signal-catalyst-title">📰 关键催化事件</div>' +
                    catSignal.catalyst_events.map(function (ev) {
                        var dirIcon = ev.direction === 'bullish' ? '🟢' : (ev.direction === 'bearish' ? '🔴' : '⚪');
                        var strengthLabel = ev.strength === 'strong' ? '强' : (ev.strength === 'medium' ? '中' : '弱');
                        var fullTitle = ev.title_cn || ev.title || '';
                        var title = fullTitle.length > 70 ? fullTitle.substring(0, 70) + '...' : fullTitle;
                        var sourceTag = ev.source ? '<span class="signal-cat-source">' + escapeHtml(ev.source) + '</span>' : '';
                        var titleHtml = ev.source_url
                            ? '<a class="signal-cat-title" href="' + escapeHtml(ev.source_url) + '" target="_blank" title="' + escapeHtml(fullTitle) + '">' + escapeHtml(title) + ' ↗</a>'
                            : '<span class="signal-cat-title" title="' + escapeHtml(fullTitle) + '">' + escapeHtml(title) + '</span>';
                        return '<div class="signal-catalyst-item">' +
                            '<span class="signal-cat-dir">' + dirIcon + '</span>' +
                            '<span class="signal-cat-date">' + (ev.event_date || '') + '</span>' +
                            '<span class="signal-cat-strength">[' + strengthLabel + ']</span>' +
                            sourceTag +
                            titleHtml +
                            '</div>';
                    }).join('') +
                    '</div>';
            }

            // FEAT-AI-HIGHLIGHT: AI 推荐理由摘要（兼容 V1 + V2）
            var aiReasonHtml = '';
            var aiV2 = o.ai_analysis_v2;
            var aiV1 = o.ai_analysis;

            // V2 优先：有六维评分卡
            if (aiV2 && !aiV2.error) {
                var v2Score = aiV2.overall_score || 0;
                var v2Conf = aiV2.confidence || 'MED';
                var v2ConfCls = v2Conf === 'HIGH' ? 'ai-conf-high' : v2Conf === 'LOW' ? 'ai-conf-low' : 'ai-conf-med';
                var v2Reason = aiV2.reason_summary || '';
                var v2Dir = aiV2.direction || 'neutral';
                var v2DirLabel = v2Dir === 'long' ? '看多' : v2Dir === 'short' ? '看空' : '中性';

                // 六维评分卡 mini 版
                var sc = aiV2.score_card || {};
                var dims = [
                    { key: 'valuation', label: '估值' },
                    { key: 'technical', label: '技术' },
                    { key: 'onchain', label: '链上' },
                    { key: 'fundamental', label: '基本面' },
                    { key: 'sentiment', label: '情绪' },
                    { key: 'catalyst', label: '催化' },
                ];
                var scMiniHtml = '';
                var scCount = 0;
                dims.forEach(function (d) {
                    var dim = sc[d.key];
                    if (!dim || dim.score == null) return;
                    scCount++;
                    var s = Number(dim.score);
                    var colorCls = s >= 75 ? 'sc-color-high' : s >= 60 ? 'sc-color-mid-high' : s >= 45 ? 'sc-color-mid' : s >= 30 ? 'sc-color-mid-low' : 'sc-color-low';
                    scMiniHtml += '<div class="ai-sc-mini-item">' +
                        '<span class="ai-sc-mini-label">' + d.label + '</span>' +
                        '<div class="ai-sc-mini-bar"><div class="ai-sc-mini-bar-fill ' + colorCls + '" style="width:' + Math.min(100, Math.max(0, s)) + '%"></div></div>' +
                        '<span class="ai-sc-mini-score">' + Math.round(s) + '</span>' +
                        '</div>';
                });

                if (scCount >= 3) {
                    aiReasonHtml = '<div class="signal-ai-reason" onclick="event.stopPropagation();openSignalDetail(' + (o.asset_id || 0) + ')">' +
                        '<span class="ai-reason-icon">🤖</span>' +
                        '<span class="ai-reason-label">AI V2</span>' +
                        '<span class="ai-reason-conf ' + v2ConfCls + '">' + v2Conf + '</span>' +
                        '<span style="color:#60a5fa;font-weight:700;margin-left:4px">' + v2Score + '分</span>' +
                        '<span style="color:#9ca3af;margin-left:6px">|</span>' +
                        '<span class="ai-reason-text">' + escapeHtml(v2Reason) + '</span>' +
                        // P1-1（2026-09-18 审计）：展示 AI 分析时刻，可追溯
                        (aiV2.analysis_ts ? '<span class="ai-reason-ts">' + new Date(aiV2.analysis_ts * 1000).toLocaleString('zh-CN', { hour12: false }) + '</span>' : '') +
                        '<span class="ai-reason-more">查看详情 →</span>' +
                        '</div>' +
                        '<div class="ai-scorecard-mini" onclick="event.stopPropagation();openSignalDetail(' + (o.asset_id || 0) + ')">' +
                        scMiniHtml +
                        '</div>';
                } else {
                    // 评分维度不足3个，退化为简单显示
                    aiReasonHtml = '<div class="signal-ai-reason" onclick="event.stopPropagation();openSignalDetail(' + (o.asset_id || 0) + ')">' +
                        '<span class="ai-reason-icon">🤖</span>' +
                        '<span class="ai-reason-label">AI推荐</span>' +
                        '<span class="ai-reason-conf ' + v2ConfCls + '">' + v2Conf + '</span>' +
                        '<span class="ai-reason-text">' + escapeHtml(v2Reason) + '</span>' +
                        '<span class="ai-reason-more">查看详情 →</span>' +
                        '</div>';
                }
            }
            // V1 兼容
            else if (aiV1 && !aiV1.error) {
                var aiScore = aiV1.ai_score || 0;
                var aiConf = aiV1.confidence || 'MED';
                var aiConfCls = aiConf === 'HIGH' ? 'ai-conf-high' : aiConf === 'LOW' ? 'ai-conf-low' : 'ai-conf-med';
                var reason = aiV1.reason_summary || '';
                aiReasonHtml = '<div class="signal-ai-reason" onclick="event.stopPropagation();openSignalDetail(' + (o.asset_id || 0) + ')">' +
                    '<span class="ai-reason-icon">🤖</span>' +
                    '<span class="ai-reason-label">AI推荐</span>' +
                    '<span class="ai-reason-conf ' + aiConfCls + '">' + aiConf + '</span>' +
                    '<span class="ai-reason-text">' + escapeHtml(reason) + '</span>' +
                    '<span class="ai-reason-more">查看详情 →</span>' +
                    '</div>';
            }

            // 点击打开详情（仅当有 asset_id 时可点击）
            var itemClickable = o.asset_id ? ' signal-item-clickable' : '';
            var itemOnclick = o.asset_id
                ? ' onclick="openSignalDetail(' + o.asset_id + ')"'
                : '';

            return '<div class="signal-item ' + cls + itemClickable + '"' + itemOnclick + '>' +
                '<div class="signal-bar"></div>' +
                '<div class="signal-body">' +
                '<div class="signal-top">' +
                typeBadges +
                horizonBadge +
                '<span class="signal-target">' + escapeHtml(o.target || '') + '</span>' +
                '<span class="signal-badge ' + badgeCls + '">' + confLabel + '</span>' +
                (dirLabel ? '<span class="signal-dir ' + dirCls + '">' + dirLabel + '</span>' : '') +
                km +
                '<span class="signal-score">conv ' + score + '</span>' +
                fireBadge +
                calibBadge +
                bypassBadge +
                resonanceBadge +
                '</div>' +
                (o.trigger_logic ? '<div class="signal-logic">' + escapeHtml(o.trigger_logic) + '</div>' : '') +
                scoreBar +
                decayBar +
                strengthLine +
                eventStrengthLine +
                valFilterNote +
                demoteLine +
                aiReasonHtml +
                (mainReason ? '<div class="signal-reason">' + mainReason + '</div>' : '') +
                multiSignalHtml +
                catalystHtml +
                (o.action_hint ? '<div class="signal-action">🎯 ' + escapeHtml(o.action_hint) + '</div>' : '') +
                (o.invalidation ? '<div class="signal-invalid">⚠️ 失效条件：' + escapeHtml(o.invalidation) + '</div>' : '') +
                (dims ? '<div class="signal-dims">关联维度：' + escapeHtml(dims) + '</div>' : '') +
                '</div>' +
                '</div>';
        }

        // ── FEAT-AI-HIGHLIGHT: 信号详情弹窗 ──
        var _currentDetailAssetId = null;

        function openSignalDetail (assetId) {
            if (!assetId) return;
            _currentDetailAssetId = assetId;
            var modal = document.getElementById('signal-detail-modal');
            var body = document.getElementById('signal-detail-body');
            modal.classList.add('show');
            body.innerHTML = '<div class="sd-loading">加载中...</div>';
            _loadSignalDetail(assetId, false);
        }

        function closeSignalDetail () {
            var modal = document.getElementById('signal-detail-modal');
            modal.classList.remove('show');
            _currentDetailAssetId = null;
        }

        function refreshSignalDetailAi () {
            if (!_currentDetailAssetId) return;
            var body = document.getElementById('signal-detail-body');
            body.innerHTML = '<div class="sd-loading">AI 重新分析中，请稍候...</div>';
            _loadSignalDetail(_currentDetailAssetId, true);
        }

        function _loadSignalDetail (assetId, forceAi) {
            var url = '/api/assets/' + assetId + '/signal-detail';
            if (forceAi) url += '?force_ai=1';
            fetch(url)
                .then(function (r) { return r.json(); })
                .then(function (resp) {
                    if (!resp || !resp.ok) {
                        _renderDetailError((resp && resp.error) || '加载失败');
                        return;
                    }
                    _renderSignalDetail(resp.data);
                })
                .catch(function (e) {
                    _renderDetailError('加载失败：' + e.message);
                });
        }

        function _renderDetailError (msg) {
            var body = document.getElementById('signal-detail-body');
            body.innerHTML = '<div class="sd-error">❌ ' + escapeHtml(msg) + '</div>';
        }

        function _renderSignalDetail (data) {
            var basic = data.basic || {};
            var signals = data.signals || [];
            var ai = data.ai_analysis || null;
            var holders = data.holders || {};
            var unlocks = data.unlocks_summary || {};
            var catalysts = data.catalysts || [];
            var kolList = data.kol_onchain || [];
            var social = data.social || null;

            // 头部
            document.getElementById('sd-symbol').textContent = basic.symbol || '—';
            document.getElementById('sd-name').textContent = basic.name || '';
            document.getElementById('sd-sector').textContent = basic.sector || '未分类';

            var body = document.getElementById('signal-detail-body');
            var html = '';

            // 基础信息
            var chg24 = basic.change_24h;
            var chg7d = basic.change_7d;
            var chg24Cls = chg24 > 0 ? 'up' : chg24 < 0 ? 'down' : '';
            var chg7Cls = chg7d > 0 ? 'up' : chg7d < 0 ? 'down' : '';
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">基础信息</div>' +
                '<div class="sd-basic-grid">' +
                _sdBasicItem('现价', basic.price != null ? '$' + basic.price.toLocaleString() : '—') +
                _sdBasicItem('市值', basic.market_cap != null ? '$' + _fmtNum(basic.market_cap) : '—') +
                _sdBasicItem('FDV', basic.fdv != null ? '$' + _fmtNum(basic.fdv) : '—') +
                _sdBasicItem('24h成交额', basic.volume_24h != null ? '$' + _fmtNum(basic.volume_24h) : '—') +
                _sdBasicItem('24h涨跌', (chg24 != null ? (chg24 > 0 ? '+' : '') + chg24.toFixed(2) + '%' : '—'), chg24Cls) +
                _sdBasicItem('7d涨跌', (chg7d != null ? (chg7d > 0 ? '+' : '') + chg7d.toFixed(2) + '%' : '—'), chg7Cls) +
                '</div>' +
                '</div>';

            // AI 分析（V2 优先，兼容 V1）
            var aiV2 = data.ai_analysis_v2 || null;
            var aiV1 = data.ai_analysis || null;

            html += '<div class="sd-section">';
            if (aiV2 && !aiV2.error) {
                // ===== V2：六维评分卡 + 投资逻辑 =====
                var v2Conf = aiV2.confidence || 'MED';
                var v2ConfCls = v2Conf === 'HIGH' ? 'ai-conf-high' : v2Conf === 'LOW' ? 'ai-conf-low' : 'ai-conf-med';
                var v2Dir = aiV2.direction || 'neutral';
                var v2DirLabel = v2Dir === 'long' ? '看多' : v2Dir === 'short' ? '看空' : '中性';
                var v2Hz = aiV2.suggested_horizon || 'medium';
                var v2HzLabel = v2Hz === 'short' ? '短期' : v2Hz === 'long' ? '长期' : '中期';
                var v2Score = aiV2.overall_score || 0;

                // 六维评分卡
                var sc = aiV2.score_card || {};
                var dimDefs = [
                    { key: 'valuation', label: '估值', icon: '📊' },
                    { key: 'technical', label: '技术面', icon: '📈' },
                    { key: 'onchain', label: '链上', icon: '⛓️' },
                    { key: 'fundamental', label: '基本面', icon: '🏢' },
                    { key: 'sentiment', label: '情绪面', icon: '😊' },
                    { key: 'catalyst', label: '催化剂', icon: '🚀' },
                ];
                var scHtml = '<div class="sd-scorecard">';
                dimDefs.forEach(function (d) {
                    var dim = sc[d.key];
                    if (!dim || dim.score == null) return;
                    var s = Number(dim.score);
                    var colorCls = s >= 75 ? 'sc-color-high' : s >= 60 ? 'sc-color-mid-high' : s >= 45 ? 'sc-color-mid' : s >= 30 ? 'sc-color-mid-low' : 'sc-color-low';
                    var scoreColor = s >= 75 ? '#22c55e' : s >= 60 ? '#84cc16' : s >= 45 ? '#eab308' : s >= 30 ? '#f97316' : '#ef4444';
                    scHtml += '<div class="sd-sc-item">' +
                        '<div class="sd-sc-header">' +
                        '<span class="sd-sc-label">' + d.icon + ' ' + d.label + '</span>' +
                        '<span class="sd-sc-score" style="color:' + scoreColor + '">' + Math.round(s) + '</span>' +
                        '</div>' +
                        '<div class="sd-sc-bar"><div class="sd-sc-bar-fill ' + colorCls + '" style="width:' + Math.min(100, Math.max(0, s)) + '%"></div></div>' +
                        (dim.comment ? '<div class="sd-sc-comment">' + escapeHtml(dim.comment) + '</div>' : '') +
                        '</div>';
                });
                scHtml += '</div>';

                // 关键驱动 + 风险提示
                var driversHtml = '';
                if (aiV2.key_drivers && aiV2.key_drivers.length) {
                    driversHtml = aiV2.key_drivers.map(function (f) {
                        return '<span class="sd-ai-factor">✓ ' + escapeHtml(f) + '</span>';
                    }).join('');
                }
                var risksHtml = '';
                if (aiV2.risk_warnings && aiV2.risk_warnings.length) {
                    risksHtml = aiV2.risk_warnings.map(function (r) {
                        return '<span class="sd-ai-factor risk">⚠ ' + escapeHtml(r) + '</span>';
                    }).join('');
                }

                // 投资逻辑
                var logicHtml = '';
                if (aiV2.investment_logic) {
                    logicHtml = '<div class="sd-ai-logic">' +
                        '<div class="sd-ai-logic-title">💡 投资逻辑</div>' +
                        escapeHtml(aiV2.investment_logic) +
                        '</div>';
                }

                html += '<div class="sd-section-title">🤖 AI 综合分析 V2</div>' +
                    '<div class="sd-ai-box">' +
                    // 总览：大分数字 + 标签
                    '<div class="sd-ai-overview">' +
                    '<div class="sd-ai-overall-score">' +
                    '<div class="score-num">' + v2Score + '</div>' +
                    '<div class="score-label">综合评分</div>' +
                    '</div>' +
                    '<div class="sd-ai-overall-info">' +
                    '<div style="font-size:14px;font-weight:600;margin-bottom:4px">' + escapeHtml(aiV2.reason_summary || '') + '</div>' +
                    '<div class="sd-ai-tags">' +
                    '<span class="sd-ai-tag direction-' + v2Dir + '">' + v2DirLabel + '</span>' +
                    '<span class="ai-reason-conf ' + v2ConfCls + '">置信度 ' + v2Conf + '</span>' +
                    '<span class="sd-ai-tag horizon-' + v2Hz + '">' + v2HzLabel + '持有</span>' +
                    (aiV2.should_highlight ? '<span class="sd-ai-tag direction-long">⭐ 推荐高亮</span>' : '') +
                    (aiV2.should_risk ? '<span class="sd-ai-tag direction-short">⚠️ 高危预警</span>' : '') +
                    '</div>' +
                    '</div>' +
                    '</div>' +
                    // 六维评分卡
                    scHtml +
                    // 驱动/风险
                    (driversHtml ? '<div class="sd-ai-factors" style="margin-top:12px">' + driversHtml + '</div>' : '') +
                    (risksHtml ? '<div class="sd-ai-factors" style="margin-top:8px">' + risksHtml + '</div>' : '') +
                    // 投资逻辑
                    logicHtml +
                    // 详细理由
                    (aiV2.reason_detail ? '<div class="sd-ai-reason-detail" style="margin-top:12px">' + escapeHtml(aiV2.reason_detail) + '</div>' : '') +
                    '</div>';
            } else if (aiV2 && aiV2.error) {
                html += '<div class="sd-section-title">🤖 AI 综合分析 V2</div>' +
                    '<div class="sd-error">AI 分析暂不可用：' + escapeHtml(aiV2.error) + '</div>';
            } else if (aiV1 && !aiV1.error) {
                // ===== V1 兼容 =====
                var confCls = aiV1.confidence === 'HIGH' ? 'ai-conf-high' : aiV1.confidence === 'LOW' ? 'ai-conf-low' : 'ai-conf-med';
                var dirCls = aiV1.direction || 'neutral';
                var dirLabel = dirCls === 'long' ? '看多' : dirCls === 'short' ? '看空' : '中性';
                var hzCls = aiV1.suggested_horizon === 'short' ? 'hz-short' : aiV1.suggested_horizon === 'long' ? 'hz-long' : 'hz-medium';
                var hzLabel = aiV1.suggested_horizon === 'short' ? '短期' : aiV1.suggested_horizon === 'long' ? '长期' : '中期';

                var factors = (aiV1.key_factors || []).map(function (f) {
                    return '<span class="sd-ai-factor">✓ ' + escapeHtml(f) + '</span>';
                }).join('');
                var risks = (aiV1.risk_warnings || []).map(function (r) {
                    return '<span class="sd-ai-factor risk">⚠ ' + escapeHtml(r) + '</span>';
                }).join('');

                html += '<div class="sd-section-title">AI 综合分析</div>' +
                    '<div class="sd-ai-box">' +
                    '<div class="sd-ai-header">' +
                    '<div class="sd-ai-title"><span>🤖</span> AI 推荐理由</div>' +
                    '<div class="sd-ai-score">' +
                    '<span class="sd-ai-direction ' + dirCls + '">' + dirLabel + '</span>' +
                    '<span class="sd-ai-score-num">' + (aiV1.ai_score || 0) + '</span>' +
                    '<span class="ai-reason-conf ' + confCls + '">' + (aiV1.confidence || 'MED') + '</span>' +
                    '</div>' +
                    '</div>' +
                    '<div class="sd-ai-reason-detail">' + escapeHtml(aiV1.reason_detail || aiV1.reason_summary || '') + '</div>' +
                    (factors ? '<div class="sd-ai-factors">' + factors + '</div>' : '') +
                    (risks ? '<div class="sd-ai-factors">' + risks + '</div>' : '') +
                    '<div class="sd-ai-horizon">建议周期：<span class="sd-ai-horizon-tag ' + hzCls + '">' + hzLabel + '</span></div>' +
                    '</div>';
            } else if (aiV1 && aiV1.error) {
                html += '<div class="sd-section-title">AI 综合分析</div>' +
                    '<div class="sd-error">🤖 AI 分析暂不可用：' + escapeHtml(aiV1.error) + '</div>';
            } else {
                html += '<div class="sd-section-title">AI 综合分析</div>' +
                    '<div class="sd-empty">暂无 AI 分析结果</div>';
            }
            html += '</div>';

            // 信号列表
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">触发信号（' + signals.length + '）</div>';
            if (signals.length === 0) {
                html += '<div class="sd-empty">暂无信号</div>';
            } else {
                html += '<div class="sd-signal-list">';
                signals.forEach(function (s) {
                    var typeLabel = SIGNAL_TYPE_LABEL[s.signal_type]
                        ? SIGNAL_TYPE_LABEL[s.signal_type].label
                        : (s.signal_type || '信号');
                    var score = s.conviction_score != null ? s.conviction_score : '—';
                    html += '<div class="sd-signal-item ' + (s.direction || 'neutral') + '">' +
                        '<span class="sd-signal-type">' + escapeHtml(typeLabel) + '</span>' +
                        '<span class="sd-signal-title">' + escapeHtml(s.trigger_logic || s.title || '') + '</span>' +
                        '<span class="sd-signal-score">' + score + ' 分</span>' +
                        '</div>';
                });
                html += '</div>';
            }
            html += '</div>';

            // 链上持仓
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">链上持仓</div>' +
                '<div class="sd-basic-grid">' +
                _sdBasicItem('持仓地址数', holders.holder_count != null ? holders.holder_count.toLocaleString() : '—') +
                _sdBasicItem('前5持仓占比', holders.top_5_pct != null ? holders.top_5_pct.toFixed(2) + '%' : '—') +
                _sdBasicItem('前10持仓占比', holders.top_10_pct != null ? holders.top_10_pct.toFixed(2) + '%' : '—') +
                _sdBasicItem('前25持仓占比', holders.top_25_pct != null ? holders.top_25_pct.toFixed(2) + '%' : '—') +
                '</div>' +
                '</div>';

            // 解锁数据
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">解锁数据</div>';
            if (unlocks.total_upcoming || unlocks.next_unlock) {
                html += '<div class="sd-basic-grid">' +
                    _sdBasicItem('即将解锁总数', unlocks.total_upcoming != null ? _fmtNum(unlocks.total_upcoming) + ' 枚' : '—') +
                    _sdBasicItem('占总供应量', unlocks.pct_of_supply != null ? unlocks.pct_of_supply.toFixed(2) + '%' : '—') +
                    _sdBasicItem('下次解锁时间', unlocks.next_unlock_date || '—') +
                    _sdBasicItem('下次解锁量', unlocks.next_unlock_amount != null ? _fmtNum(unlocks.next_unlock_amount) + ' 枚' : '—') +
                    '</div>';
            } else {
                html += '<div class="sd-empty">近期无解锁数据</div>';
            }
            html += '</div>';

            // 催化剂
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">近期催化剂（' + catalysts.length + '）</div>';
            if (catalysts.length === 0) {
                html += '<div class="sd-empty">近期无催化剂事件</div>';
            } else {
                html += '<div class="sd-catalyst-list">';
                catalysts.slice(0, 10).forEach(function (c) {
                    var stCls = c.strength || 'low';
                    var stLabel = stCls === 'high' ? '强' : stCls === 'medium' ? '中' : '弱';
                    var title = c.title_cn || c.title || '';
                    html += '<div class="sd-catalyst-item">' +
                        '<span class="sd-cat-date">' + (c.event_date || '') + '</span>' +
                        '<span class="sd-cat-title">' + escapeHtml(title.length > 80 ? title.substring(0, 80) + '...' : title) + '</span>' +
                        '<span class="sd-cat-strength ' + stCls + '">' + stLabel + '</span>' +
                        '</div>';
                });
                html += '</div>';
            }
            html += '</div>';

            // KOL 链上异动
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">KOL 链上异动（' + kolList.length + '）</div>';
            if (kolList.length === 0) {
                html += '<div class="sd-empty">近期无 KOL 链上异动</div>';
            } else {
                html += '<div class="sd-kol-list">';
                kolList.slice(0, 10).forEach(function (k) {
                    var isOut = k.sub_type && k.sub_type.indexOf('卖出') >= 0;
                    html += '<div class="sd-kol-item">' +
                        '<span class="sd-kol-name">' + escapeHtml(k.kol_name || 'KOL') + '</span>' +
                        '<span class="sd-kol-subtype">' + escapeHtml(k.sub_type || '') + '</span>' +
                        '<span class="sd-kol-value ' + (isOut ? 'outflow' : '') + '">' + escapeHtml(k.value_change || '') + '</span>' +
                        '</div>';
                });
                html += '</div>';
            }
            html += '</div>';

            // 社交热度
            html += '<div class="sd-section">' +
                '<div class="sd-section-title">社交热度</div>';
            if (social) {
                html += '<div class="sd-basic-grid">' +
                    _sdBasicItem('社交热度指数', social.heat_score != null ? social.heat_score.toFixed(1) : '—') +
                    _sdBasicItem('24h讨论量', social.discussion_24h != null ? social.discussion_24h.toLocaleString() : '—') +
                    _sdBasicItem('热度变化', social.heat_change_24h != null ? (social.heat_change_24h > 0 ? '+' : '') + social.heat_change_24h.toFixed(2) + '%' : '—',
                        social.heat_change_24h > 0 ? 'up' : social.heat_change_24h < 0 ? 'down' : '') +
                    _sdBasicItem('情绪倾向', social.sentiment || '—') +
                    '</div>';
            } else {
                html += '<div class="sd-empty">暂无社交热度数据</div>';
            }
            html += '</div>';

            body.innerHTML = html;
        }

        function _sdBasicItem (label, value, valueCls) {
            return '<div class="sd-basic-item">' +
                '<div class="sd-basic-label">' + label + '</div>' +
                '<div class="sd-basic-value ' + (valueCls || '') + '">' + value + '</div>' +
                '</div>';
        }

        function _fmtNum (n) {
            if (n == null) return '—';
            if (n >= 1e9) return (n / 1e9).toFixed(2) + 'B';
            if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M';
            if (n >= 1e3) return (n / 1e3).toFixed(2) + 'K';
            return Number(n).toFixed(2);
        }

        // ESC 关闭弹窗
        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape') closeSignalDetail();
        });

        // ── 催化剂事件板块渲染 ──
        const CAT_VISIBLE = 10;  // 默认显示前 10 条
        var catalystAllEvents = [];
        var catalystExpanded = false;

        function renderCatalystSection (catData) {
            const section = document.getElementById('catalyst-section');
            const list = document.getElementById('catalyst-list');
            const count = document.getElementById('catalyst-count');
            const moreWrap = document.getElementById('catalyst-more-wrap');

            const events = catData.catalyst_events || [];
            const total = catData.total || 0;
            const windowDays = catData.window_days || 14;

            if (!events.length) {
                section.style.display = 'none';
                return;
            }
            section.style.display = 'block';
            catalystAllEvents = events;
            catalystExpanded = false;

            count.textContent = total + ' 条 · 近' + windowDays + '天';

            renderCatalystList();

            if (events.length > CAT_VISIBLE) {
                moreWrap.style.display = 'block';
                document.getElementById('catalyst-more-btn').textContent = '查看更多（还有 ' + (events.length - CAT_VISIBLE) + ' 条）';
            } else {
                moreWrap.style.display = 'none';
            }
        }

        function renderCatalystList () {
            const list = document.getElementById('catalyst-list');
            const showCount = catalystExpanded ? catalystAllEvents.length : CAT_VISIBLE;
            const events = catalystAllEvents.slice(0, showCount);

            const CAT_CN = {
                regulation: '政策监管',
                listing: '上线交易',
                delisting: '退市下架',
                tech_upgrade: '技术升级',
                partnership: '合作生态',
                funding: '融资动态',
                market_update: '市场动态',
                burn: '销毁',
                other: '其他',
            };

            list.innerHTML = events.map(function (ev) {
                const dirIcon = ev.direction === 'bullish' ? '🟢' : (ev.direction === 'bearish' ? '🔴' : '⚪');
                const strengthCls = 'cat-strength-' + (ev.strength || 'weak');
                const strengthLabel = ev.strength === 'strong' ? '强' : (ev.strength === 'medium' ? '中' : '弱');
                const catCn = CAT_CN[ev.category] || ev.category || '其他';
                const dateShort = (ev.event_date || '').slice(5);  // MM-DD

                // P2R-R2：类别徽章与隔离区全站点同源（与首页最新催化剂事件、决策台一致）
                const assets = ev.related_assets || [];
                const assetTags = window.P2
                    ? P2.renderRelatedAssets(assets, { max: 8, tagClass: 'cat-asset-tag', showNativeBadge: true }).html
                    : assets.slice(0, 8).map(a => '<span class="cat-asset-tag">' + escapeHtml(a.symbol || '') + '</span>').join('');

                // 标题（优先中文，兜底英文；带链接）
                const displayTitle = ev.title_cn || ev.title || '';
                const titleHtml = ev.source_url
                    ? '<a class="cat-title" href="' + escapeHtml(ev.source_url) + '" target="_blank" title="' + escapeHtml(ev.title) + '">' + escapeHtml(displayTitle) + ' ↗</a>'
                    : '<span class="cat-title" title="' + escapeHtml(ev.title) + '">' + escapeHtml(displayTitle) + '</span>';

                // 摘要（AI 生成）
                const summaryHtml = ev.summary
                    ? '<div class="cat-summary">' + escapeHtml(ev.summary) + '</div>'
                    : '';

                return '<div class="cat-item ' + strengthCls + '">' +
                    '<div class="cat-head">' +
                    '<span class="cat-dir">' + dirIcon + '</span>' +
                    '<span class="cat-date">' + dateShort + '</span>' +
                    '<span class="cat-strength">' + strengthLabel + '</span>' +
                    '<span class="cat-category">' + catCn + '</span>' +
                    titleHtml +
                    '</div>' +
                    summaryHtml +
                    '<div class="cat-assets">' +
                    '<span class="cat-assets-label">🏷️ 关联代币</span>' +
                    '<div class="cat-asset-list">' + assetTags + '</div>' +
                    '</div>' +
                    '</div>';
            }).join('');
        }

        function toggleCatalystMore () {
            catalystExpanded = !catalystExpanded;
            const btn = document.getElementById('catalyst-more-btn');
            if (catalystExpanded) {
                btn.textContent = '收起';
            } else {
                const remain = catalystAllEvents.length - CAT_VISIBLE;
                btn.textContent = '查看更多（还有 ' + remain + ' 条）';
            }
            renderCatalystList();
            // 滚动到按钮位置
            if (!catalystExpanded) {
                document.getElementById('catalyst-section').scrollIntoView({ behavior: 'smooth', block: 'start' });
            }
        }

        // ── 链上异动板块渲染 ──
        const OA_VISIBLE = 8;  // 默认显示前 8 条
        var oaAllItems = [];
        var oaExpanded = false;

        function renderOnchainSection (oaData) {
            const section = document.getElementById('onchain-section');
            const list = document.getElementById('onchain-list');
            const count = document.getElementById('onchain-count');
            const moreWrap = document.getElementById('onchain-more-wrap');

            const items = oaData.anomalies || [];
            const total = oaData.total || 0;
            const hours = oaData.hours || 24;
            const nKols = oaData.n_kols || 0;

            if (!items.length) {
                section.style.display = 'none';
                return;
            }
            section.style.display = 'block';
            oaAllItems = items;
            oaExpanded = false;

            count.textContent = total + ' 条 · ' + hours + 'h · ' + nKols + ' 位分析师';

            renderOnchainList();

            if (items.length > OA_VISIBLE) {
                moreWrap.style.display = 'block';
                document.getElementById('onchain-more-btn').textContent = '查看更多（还有 ' + (items.length - OA_VISIBLE) + ' 条）';
            } else {
                moreWrap.style.display = 'none';
            }
        }

        function renderOnchainList () {
            const list = document.getElementById('onchain-list');
            const showCount = oaExpanded ? oaAllItems.length : OA_VISIBLE;
            const items = oaAllItems.slice(0, showCount);

            const TYPE_CN = {
                exchange_flow: '交易所流',
                whale_move: '巨鲸转账',
                smart_money: '聪明钱',
                liquidation: '爆仓清算',
                accumulation: '吸筹',
                distribution: '派发',
            };

            list.innerHTML = items.map(function (it) {
                // 方向判断：流入/流出/吸筹/派发/爆仓
                const evtDir = (it.event_direction || it.direction || '').toLowerCase();
                let dirCls = '';
                let dirIcon = '';
                let dirLabel = '';
                if (evtDir.indexOf('inflow') >= 0 || evtDir === 'long' || evtDir === 'bullish') {
                    dirCls = 'oa-dir-in';
                    dirIcon = '▼';
                    dirLabel = '流入';
                } else if (evtDir.indexOf('outflow') >= 0 || evtDir === 'short' || evtDir === 'bearish') {
                    dirCls = 'oa-dir-out';
                    dirIcon = '▲';
                    dirLabel = '流出';
                } else if (evtDir === 'accumulation') {
                    dirCls = 'oa-dir-accum';
                    dirIcon = '▲';
                    dirLabel = '吸筹';
                } else if (evtDir === 'distribution') {
                    dirCls = 'oa-dir-dist';
                    dirIcon = '▼';
                    dirLabel = '派发';
                } else if (evtDir.indexOf('liquidat') >= 0 || it.event_type === 'liquidation') {
                    dirCls = 'oa-dir-liquid';
                    dirIcon = '✕';
                    dirLabel = '爆仓';
                } else {
                    dirCls = 'oa-dir-neutral';
                    dirIcon = '◆';
                    dirLabel = '异动';
                }

                // 金额格式化
                let usdStr = '-';
                if (it.event_usd_value && it.event_usd_value > 0) {
                    if (it.event_usd_value >= 1e9) usdStr = '$' + (it.event_usd_value / 1e9).toFixed(1) + 'B';
                    else if (it.event_usd_value >= 1e6) usdStr = '$' + (it.event_usd_value / 1e6).toFixed(1) + 'M';
                    else if (it.event_usd_value >= 1e3) usdStr = '$' + (it.event_usd_value / 1e3).toFixed(0) + 'K';
                    else usdStr = '$' + it.event_usd_value.toFixed(0);
                }

                const typeCn = TYPE_CN[it.event_type] || it.event_type || '异动';
                const symbol = it.symbol || '';

                // 标签行：异动类型 + 交易所 + 地址标签
                const tags = [];
                tags.push('<span class="oa-tag oa-tag-type">' + typeCn + '</span>');
                if (it.event_exchange) {
                    tags.push('<span class="oa-tag">交易所：' + escapeHtml(it.event_exchange) + '</span>');
                }
                if (it.address_label) {
                    tags.push('<span class="oa-tag">' + escapeHtml(it.address_label) + '</span>');
                }

                // 时间（相对）
                let timeStr = '';
                if (it.created_at) {
                    const d = new Date(it.created_at);
                    const now = new Date();
                    const diff = (now - d) / 1000 / 60;
                    if (diff < 60) timeStr = Math.floor(diff) + '分钟前';
                    else if (diff < 1440) timeStr = Math.floor(diff / 60) + '小时前';
                    else timeStr = Math.floor(diff / 1440) + '天前';
                }

                // KOL 名
                const kolHtml = '<span class="oa-kol" title="' + escapeHtml(it.kol_name || '') + '">' +
                    escapeHtml(it.kol_name || '') + '</span>';

                return '<div class="oa-item ' + dirCls + '">' +
                    '<div class="oa-main">' +
                    '<div class="oa-dir">' + dirIcon + '</div>' +
                    '<div class="oa-symbol">' + escapeHtml(symbol) + '</div>' +
                    '<div class="oa-direction">' + dirLabel + '</div>' +
                    '<div class="oa-amount">' + usdStr + '</div>' +
                    '<div class="oa-spacer"></div>' +
                    kolHtml +
                    '</div>' +
                    '<div class="oa-tags">' + tags.join('') + '</div>' +
                    '<div class="oa-meta">' +
                    '<span class="oa-time">' + timeStr + '</span>' +
                    (it.post_url ? '<a class="oa-link" href="' + escapeHtml(it.post_url) + '" target="_blank">查看原文 ↗</a>' : '') +
                    '</div>' +
                    '</div>';
            }).join('');
        }

        function toggleOnchainMore () {
            oaExpanded = !oaExpanded;
            const btn = document.getElementById('onchain-more-btn');
            if (oaExpanded) {
                btn.textContent = '收起';
            } else {
                const remain = oaAllItems.length - OA_VISIBLE;
                btn.textContent = '查看更多（还有 ' + remain + ' 条）';
            }
            renderOnchainList();
            if (!oaExpanded) {
                document.getElementById('onchain-section').scrollIntoView({ behavior: 'smooth', block: 'start' });
            }
        }

        // 链上估值温度计
        const THERMO_LEVEL_LABELS = {
            extreme_hot: '极度高估',
            hot: '高估',
            warm: '偏热',
            neutral: '中性',
            cool: '偏冷',
            cold: '底部冰冻'
        };

        async function loadOnchainThermometer () {
            const grid = document.getElementById('thermo-grid');
            const dateEl = document.getElementById('thermo-date');
            const noteEl = document.getElementById('thermo-note');
            const section = document.getElementById('thermometer-section');
            if (!grid || !section) return;

            try {
                const data = await fetchJSON('/api/market/onchain-thermometer?limit=10');
                if (!data.ok) {
                    section.style.display = 'none';
                    return;
                }
                section.style.display = 'block';
                dateEl.textContent = '数据日期: ' + (data.metric_date || '—');

                const tokens = data.tokens || [];
                if (tokens.length === 0) {
                    grid.innerHTML = '<div class="thermo-empty">暂无数据</div>';
                    return;
                }

                grid.innerHTML = tokens.map(function (t) {
                    const temp = t.temperature != null ? t.temperature : 50;
                    const level = t.level || 'neutral';
                    const label = THERMO_LEVEL_LABELS[level] || '中性';
                    const mvrv = t.mvrv_value != null ? t.mvrv_value.toFixed(2) : '—';
                    const roiPct = t.roi_1yr_pct != null ? t.roi_1yr_pct.toFixed(0) : '—';
                    const adrPct = t.adr_pct != null ? t.adr_pct.toFixed(0) : '—';
                    const txPct = t.tx_pct != null ? t.tx_pct.toFixed(0) : '—';

                    return '<div class="thermo-card thermo-' + level + '" title="' +
                        'MVRV: ' + mvrv + 'x\n1年ROI分位: ' + roiPct + '%\n活跃地址分位: ' + adrPct + '%\n交易数分位: ' + txPct + '%' +
                        '">' +
                        '<div class="thermo-symbol">' + escapeHtml(t.symbol || '?') + '</div>' +
                        '<div class="thermo-mcap">' + escapeHtml(t.market_cap_display || '') + '</div>' +
                        '<div class="thermo-bar"><div class="thermo-fill" style="width:' + Math.min(100, Math.max(0, temp)) + '%"></div></div>' +
                        '<div class="thermo-temp">' + (t.temperature != null ? t.temperature.toFixed(1) : '—') + '</div>' +
                        '<div class="thermo-level">' + label + '</div>' +
                        '<div class="thermo-metrics">' +
                        '<span>MVRV <b>' + mvrv + '</b></span>' +
                        '<span>ROI <b>' + roiPct + '</b></span>' +
                        '</div>' +
                        '</div>';
                }).join('');

                if (data.data_note) {
                    noteEl.textContent = data.data_note;
                    noteEl.style.display = 'block';
                } else {
                    noteEl.style.display = 'none';
                }
            } catch (e) {
                section.style.display = 'none';
            }
        }

        const HOT_PAGE_SIZE = 5;
        let hotAllTokens = [];
        let hotShowingAll = false;

        async function loadHotTokens () {
            const btn = document.getElementById('hot-refresh-btn');
            const content = document.getElementById('hot-tokens-content');
            btn.classList.add('loading');
            btn.textContent = '加载中...';
            hotShowingAll = false;

            const tierParam = hotTier && hotTier !== 'all' ? '&tier=' + hotTier : '';
            let url;
            if (hotFilter === 'gainers') url = '/api/market/gainers?limit=30' + tierParam;
            else if (hotFilter === 'volume') url = '/api/market/volume?limit=30' + tierParam;
            else url = '/api/market/hot?limit=30' + tierParam;

            try {
                const data = await fetchJSON(url);
                if (!data.ok) {
                    content.innerHTML = '<div style="text-align:center;padding:20px;color:#ef5350;font-size:13px">加载失败：' + escapeHtml(data.error || '未知错误') + '<br><button type="button" onclick=\"loadHotTokens()\" style=\"margin-top:8px;padding:6px 14px;background:#ef5350;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px\">重试</button></div>';
                    return;
                }

                const tokens = data.results || data.tokens || [];
                if (!tokens || tokens.length === 0) {
                    content.innerHTML = '<div class="hot-tokens-loading">暂无数据</div>';
                    return;
                }

                hotAllTokens = tokens;
                renderHotTokens(tokens.slice(0, HOT_PAGE_SIZE), data.source_stats);

                const updated = document.getElementById('hot-updated');
                const now = new Date();
                updated.textContent = '更新于 ' + now.toLocaleTimeString('zh-CN');
            } catch (e) {
                content.innerHTML = '<div style="text-align:center;padding:20px;color:#ef5350;font-size:13px">网络错误：' + escapeHtml(e.message) + '<br><button type="button" onclick=\"loadHotTokens()\" style=\"margin-top:8px;padding:6px 14px;background:#ef5350;color:#fff;border:none;border-radius:6px;cursor:pointer;font-size:12px\">重试</button></div>';
            } finally {
                btn.classList.remove('loading');
                btn.textContent = '刷新';
            }
        }

        function renderHotTokens (tokens, sourceStats) {
            const content = document.getElementById('hot-tokens-content');
            let html = '';

            // 数据源统计
            if (sourceStats) {
                const s = sourceStats;
                html += '<div class="hot-source-stats">';
                html += '<span>Binance: ' + s.binance + ' 个</span>';
                html += '<span>CMC: ' + s.cmc + ' 个</span>';
                html += '<span class="stat-both">双源共识: ' + s.both + ' 个</span>';
                html += '</div>';
            }

            html += '<table class="hot-tokens-table"><thead><tr>';
            html += '<th style="width:40px">#</th>';
            html += '<th>代币 / 项目</th>';
            html += '<th style="width:90px">赛道</th>';
            html += '<th>链 / 合约地址</th>';
            html += '<th class="right">价格</th>';
            html += '<th class="right">24h 涨跌</th>';
            html += '<th class="right">24h 交易量</th>';
            html += '<th class="center">共识</th>';
            if (hotFilter === 'score') html += '<th class="center">综合评分</th>';
            html += '</tr></thead><tbody>';

            tokens.forEach((t, i) => {
                const rank = i + 1;
                let rankBadge = '';
                if (rank === 1) rankBadge = '<span class="hot-badge rank-1">1</span>';
                else if (rank === 2) rankBadge = '<span class="hot-badge rank-2">2</span>';
                else if (rank === 3) rankBadge = '<span class="hot-badge rank-3">3</span>';

                const change = t.change_24h || 0;
                const changeCls = change >= 0 ? 'change-up' : 'change-down';
                const changeSign = change >= 0 ? '+' : '';

                const vol = t.volume_24h || 0;
                const volStr = vol >= 1e6 ? '$' + (vol / 1e6).toFixed(1) + 'M' : vol >= 1e3 ? '$' + (vol / 1e3).toFixed(1) + 'K' : '$' + vol.toFixed(0);

                const price = t.price || 0;
                const priceStr = price < 0.01 ? price.toFixed(6) : price < 1 ? price.toFixed(4) : price.toFixed(2);

                // 共识度
                const consensus = t.consensus || '1/3';
                const consNum = t.source_count || 1;
                let consCls = 'consensus-1';
                if (consNum >= 3) consCls = 'consensus-3';
                else if (consNum >= 2) consCls = 'consensus-2';

                // 来源图标
                let srcIcons = '';
                const srcs = t.sources || [];
                const allSrcs = ['binance', 'cmc'];
                allSrcs.forEach(s => {
                    const active = srcs.includes(s);
                    const label = s === 'binance' ? 'B' : 'C';
                    srcIcons += '<span class="source-icon' + (active ? ' active' : '') + '">' + label + '</span>';
                });

                const name = t.name || '';
                const contract = t.contract || '';
                const chain = t.chain || '';
                const contractShort = contract
                    ? contract.substring(0, 6) + '...' + contract.substring(contract.length - 4)
                    : '-';

                let contractCell = '';
                if (contract) {
                    contractCell =
                        (chain ? '<span class="chain-badge">' + escapeHtml(chain) + '</span>' : '') +
                        '<span class="contract-addr" data-addr="' + escapeHtml(contract) + '" onclick="copyContract(this)" title="点击复制">' + escapeHtml(contractShort) + '</span>';
                } else {
                    contractCell = '<span class="no-contract">-</span>';
                }

                html += '<tr>';
                html += '<td>' + rankBadge + rank + '</td>';
                html += '<td><strong>' + (t.symbol || '?') + '</strong>' + (name ? '<br><span class="token-name">' + name + '</span>' : '') + '</td>';
                html += '<td><span class="sector-tag sector-' + (t.sector || 'other') + '">' + (SECTOR_LABELS[t.sector] || t.sector || '其他') + '</span></td>';
                html += '<td>' + contractCell + '</td>';
                html += '<td class="right">$' + priceStr + '</td>';
                html += '<td class="right ' + changeCls + '">' + changeSign + change.toFixed(1) + '%</td>';
                html += '<td class="right">' + volStr + '</td>';
                html += '<td class="center"><div class="source-icons">' + srcIcons + '</div><span class="consensus-badge ' + consCls + '">' + consensus + '</span></td>';
                if (hotFilter === 'score') {
                    const score = t.composite_score || t.score || 0;
                    let scoreCls = score >= 60 ? 'score-high' : score >= 40 ? 'score-mid' : 'score-low';
                    html += '<td class="center score-cell ' + scoreCls + '">' + score.toFixed(0) + '</td>';
                }
                html += '</tr>';
            });
            html += '</tbody></table>';

            // 加载更多按钮
            if (!hotShowingAll && hotAllTokens.length > HOT_PAGE_SIZE) {
                html += '<div class="hot-load-more-wrap">';
                html += '<button type="button" class="hot-load-more" onclick="showAllHotTokens()">加载更多（剩余 ' + (hotAllTokens.length - HOT_PAGE_SIZE) + ' 个）</button>';
                html += '</div>';
            }

            content.innerHTML = html;
        }

        function showAllHotTokens () {
            hotShowingAll = true;
            renderHotTokens(hotAllTokens, null);
        }

        // ── 一键投研（新标签页） ──
        function openResearchNotebook () {
            if (!selectedAssetId) {
                alert('请先搜索并选择一个代币');
                return;
            }
            window.open('/research/' + selectedAssetId, '_blank');
        }

        // ── 投研列表页 ──
        // ── 催化剂决策概览入口（与 /catalyst 同源口径） ──
        var _catalystPortalLoaded = false;

        function _catTxt (v, fallback) {
            return (v === null || v === undefined || v === '') ? (fallback === undefined ? '—' : fallback) : v;
        }

        function _catPct (v, digits) {
            if (v === null || v === undefined || !isFinite(Number(v))) return '—';
            return Number(v).toFixed(digits == null ? 1 : digits) + '%';
        }

        function _catStateCn (state) {
            var map = {
                confirmed: '价格已充分反应（别追高）',
                weak: '价格弱反应（可继续跟踪）',
                divergent: '走势背离（别接飞刀）',
                pending: '价格尚未反应'
            };
            return map[state] || '';
        }

        function _catHeadline (r) {
            var t = r.catalyst_title_cn || r.catalyst_title || '（无原文标题）';
            return /作者[：:]/.test(t) ? (r.catalyst_title || t) : t;
        }

        function _catFetchJson (url) {
            return fetch(url).then(function (r) { return r.json(); }).catch(function () { return null; });
        }

        function loadCatalystOverview () {
            if (_catalystPortalLoaded) return;
            _catalystPortalLoaded = true;
            Promise.all([
                _catFetchJson('/api/catalyst/overview'),
                _catFetchJson('/api/catalyst/performance'),
                _catFetchJson('/api/catalyst/signals?status=open&tier=A,B&hours=0&limit=3&group_by_event=1')
            ]).then(function (res) {
                var ov = res[0] && res[0].ok ? res[0].overview : null;
                var pf = res[1] && res[1].ok ? res[1].performance : null;
                var sg = res[2] && res[2].ok ? res[2] : null;
                var g = (pf && pf.global) || {};
                var cov = (pf && pf.coverage) || {};
                var o = ov || {};

                document.getElementById('cat-portal-headline').textContent = ov
                    ? ('重点关注 ' + _catTxt(o.tier_open && o.tier_open.A, 0) + ' · 可跟踪 ' + _catTxt(o.tier_open && o.tier_open.B, 0)
                        + ' —— ' + _catTxt(o.actionable_events, 0) + ' 个不同事件值得看')
                    : '概览数据暂时不可用，请进入决策台查看';

                var fresh = o.slow_latest_run ? String(o.slow_latest_run).replace('T', ' ').slice(0, 16) + ' UTC' : '未知';
                var sub = '决策管道更新：' + fresh + ' · 信源 ' + _catTxt(o.source_count_7d, '—') + ' 个';
                if (cov.latest_base_time) {
                    sub += ' · 历史后验覆盖至 ' + String(cov.latest_base_time).slice(0, 10);
                }
                var gapEvents = Number(cov.gap_events || 0);
                if (gapEvents > 0) {
                    sub += ' · 未结算缺口 ' + gapEvents.toLocaleString() + ' 个事件';
                }
                document.getElementById('cat-portal-sub').textContent = sub;

                // P1-8：后验覆盖边界与缺口前置到统计卡，避免历史命中率被误读为最新战绩
                var covBanner = document.getElementById('cat-coverage-banner');
                if (covBanner) {
                    if (gapEvents > 0) {
                        covBanner.style.display = '';
                        covBanner.textContent = '⚠️ 后验覆盖至 '
                            + (cov.latest_base_time ? String(cov.latest_base_time).slice(0, 10) : '未知')
                            + '，未结算缺口 ' + gapEvents.toLocaleString()
                            + ' 个事件；上方 72h 历史命中率仅基于已结算样本，不代表最新信号表现。';
                    } else {
                        covBanner.style.display = 'none';
                    }
                }

                document.getElementById('cat-stat-active').textContent = _catTxt(o.actionable_open, '—');
                document.getElementById('cat-stat-active-ev').textContent = _catTxt(o.actionable_events, '—');
                document.getElementById('cat-stat-watch').textContent = _catTxt(o.watch_open, '—');
                document.getElementById('cat-stat-watch-ev').textContent = _catTxt(o.watch_events, '—');
                document.getElementById('cat-stat-new').textContent = _catTxt(o.new_24h, '—');
                document.getElementById('cat-stat-avg').textContent = _catTxt(o.avg_score, '—');
                document.getElementById('cat-stat-hit72').textContent = g.hit72 != null ? _catPct(g.hit72 * 100) : '—';
                document.getElementById('cat-stat-perf-n').textContent = g.n72 != null ? Number(g.n72).toLocaleString() : '—';
                document.getElementById('cat-stat-avg72').textContent = g.avg72 != null
                    ? (Number(g.avg72) >= 0 ? '+' : '') + Number(g.avg72).toFixed(2) + '%' : '—';

                var listEl = document.getElementById('cat-portal-list');
                var rows = (sg && sg.data) || [];
                if (!rows.length) {
                    listEl.innerHTML = '<div style="color:#6b7280;text-align:center;padding:24px 0">当前无可动作事件，可进入决策台查看观察池</div>';
                } else {
                    listEl.innerHTML = rows.map(function (r) {
                        var syms = (r.symbols && r.symbols.length) ? r.symbols.join(' · ') : (r.symbol || '未知标的');
                        var tier = r.tier || 'C';
                        var tierCn = tier === 'A' ? '重点关注' : tier === 'B' ? '可跟踪' : '仅观察';
                        var state = _catStateCn(r.resonance_state);
                        var b = r.bench;
                        var bench = b && b.hit72 != null
                            ? ('同类型 72h 命中 ' + _catPct(b.hit72 * 100) + ' / 均超额 ' + (b.avg72 >= 0 ? '+' : '') + Number(b.avg72).toFixed(2) + '%（n=' + b.n + '）')
                            : '同类型历史样本不足';
                        var meta = [state, r.signal_count > 1 ? ('影响 ' + r.signal_count + ' 条信号对') : '', bench]
                            .filter(Boolean).map(function (x) { return '<span>' + escapeHtml(x) + '</span>'; }).join('');
                        return '<div class="cat-portal-row tier-' + escapeHtml(tier) + '">'
                            + '<div class="cat-portal-row-main">'
                            + '<div class="cat-portal-row-top">'
                            + '<span class="cat-portal-badge ' + escapeHtml(tier) + '">' + escapeHtml(tier + ' · ' + tierCn) + '</span>'
                            + '<span class="cat-portal-symbols">' + escapeHtml(syms) + '</span>'
                            + '</div>'
                            + '<div class="cat-portal-row-title">' + escapeHtml(_catHeadline(r)) + '</div>'
                            + '<div class="cat-portal-row-meta">' + meta + '</div>'
                            + '</div>'
                            + '<div class="cat-portal-row-score"><b>' + _catTxt(r.composite_score, '—') + '</b>质量分'
                            + '<div style="margin-top:6px"><a href="/catalyst/trace?catalyst_id=' + encodeURIComponent(r.catalyst_id) + '" style="color:#93c5fd;font-size:11px;text-decoration:none">7 步链路 ↗</a></div>'
                            + '</div></div>';
                    }).join('');
                }

                var note = '口径：一条信号 = 一个（事件 × 资产）对；历史事件基准不等于当前信号的实测结果。';
                if (cov.open_signals_with_outcome != null) {
                    note += ' 当前 open 信号已结算 ' + cov.open_signals_with_outcome + ' 条';
                    if (cov.gap_events != null) note += '，后验缺口 ' + Number(cov.gap_events).toLocaleString() + ' 个事件';
                }
                document.getElementById('cat-portal-note').textContent = note;
            });
        }

        // ── 模块懒加载 + 智能定时刷新 ──
        // 首屏只加载催化剂和变化榜，其余模块滚动到视口内才加载
        // 模块不可见时暂停定时刷新，节省服务器资源和带宽
        (function () {
            applyDiffColorScheme();

            // 模块配置：section ID → 加载函数列表 + 刷新间隔(ms) + 是否已加载
            const MODULES = [
                {
                    id: 'overview',
                    loaders: [function () { loadMarketOverview(false); }],
                    refreshInterval: 3 * 60 * 1000,
                    loaded: false,
                    timer: null,
                    visible: false
                },
                {
                    id: 'market',
                    loaders: [
                        function () { loadDailyDiff(false); },
                        function () { loadSectorHeatmap(); },
                        function () { loadHotTokens(); },
                        function () { loadOnchainThermometer(); }
                    ],
                    refreshInterval: 5 * 60 * 1000,
                    loaded: false,
                    timer: null,
                    visible: false
                },
                {
                    id: 'backtest',
                    loaders: [function () { loadBacktest(); }],
                    refreshInterval: 10 * 60 * 1000,
                    loaded: false,
                    timer: null,
                    visible: false
                },
                {
                    id: 'tasks',
                    loaders: [
                        function () { loadTaskDefs(); },
                        function () { loadTasks(); },
                        function () { loadTaskProgress(); }
                    ],
                    refreshInterval: 30 * 1000,  // 任务进度刷新较快
                    loaded: false,
                    timer: null,
                    visible: false
                }
            ];

            // daily-diff 独立刷新（10分钟），单独管理
            let dailyDiffTimer = null;
            let dailyDiffLoaded = false;

            function startModuleRefresh (mod) {
                if (mod.timer) return;
                // 按每个模块自己的间隔刷新（纳入可暂停注册表，后台标签页不轮询）
                mod.timer = pausableInterval(function () {
                    if (mod.visible) {
                        mod.loaders.forEach(function (fn) { fn(); });
                    }
                }, mod.refreshInterval);
            }

            function loadModule (mod, force) {
                if (mod.loaded && !force) return;
                mod.loaded = true;
                mod.visible = true;
                // B4：进入加载时即显示骨架屏（不等滚动/接口返回）
                const skelUrls = {
                    overview: '/api/market/overview', market: '/api/daily-diff',
                    backtest: '/api/market/backtest', catalyst: '/api/catalyst/overview',
                    tasks: '/api/task_defs'
                };
                if (window.P2 && P2.renderSkeletonFor && skelUrls[mod.id]) {
                    P2.renderSkeletonFor(skelUrls[mod.id]);
                }
                mod.loaders.forEach(function (fn) {
                    try { fn(); } catch (e) { console.error('lazy load error:', mod.id, e); }
                });
                startModuleRefresh(mod);
            }

            // 供导航点击复用，受 mod.loaded 保护；force=true 供失败态重试入口使用
            window.__loadWorkbenchModule = function (id, force) {
                const mod = MODULES.find(function (m) { return m.id === id; });
                if (mod) loadModule(mod, force === true);
            };

            // B4：板块失败态重试入口（按 URL 反查所属模块）
            window.__retrySection = function (url) {
                const hit = window.P2 && P2.sectionFor ? P2.sectionFor(url) : null;
                const target = hit ? hit[1] : '';
                const map = {
                    'overview-grid': 'overview', 'overview-summary': 'overview',
                    'catalyst-list': 'catalyst', 'cat-portal-list': 'catalyst',
                    'top-catalyst-list': 'topcat', 'daily-diff-content': 'market',
                    'sector-heatmap-content': 'market', 'hot-tokens-content': 'market',
                    'watchlist-content': 'unlock', 'backtest-container': 'backtest',
                    'p2-visit-brief': 'brief'
                };
                const modId = map[target];
                if (modId === 'topcat' && typeof window.loadTopCatalysts === 'function') {
                    if (window.P2) P2.resetSectionWatch('top-catalyst-list');
                    window.loadTopCatalysts(true);
                } else if (modId === 'brief' && typeof window.loadOverviewBrief === 'function') {
                    window.loadOverviewBrief(true);
                } else if (modId) {
                    window.__loadWorkbenchModule(modId, true);
                } else {
                    location.reload();
                }
            };

            // 从后台切回时补一次已加载且处于视口内模块的最新数据
            // visibilitychange 通常先于 IntersectionObserver 回调触发，故用几何判断而非 mod.visible
            _visibilityResumeHooks.push(function () {
                MODULES.forEach(function (mod) {
                    if (!mod.loaded) return;
                    const el = document.getElementById(mod.id);
                    const rect = el ? el.getBoundingClientRect() : null;
                    const inView = !!(rect && rect.bottom > 0 && rect.top < window.innerHeight);
                    mod.visible = inView;
                    if (!inView) return;
                    mod.loaders.forEach(function (fn) {
                        try { fn(); } catch (e) { console.error('visibility reload error:', mod.id, e); }
                    });
                });
            });

            // 用 IntersectionObserver 监听各模块
            if (!('IntersectionObserver' in window)) {
                // 不支持 IO 就降级：全部直接加载（兼容老浏览器）
                MODULES.forEach(function (mod) {
                    mod.visible = true;
                    loadModule(mod);
                });
                return;
            }

            const observer = new IntersectionObserver(function (entries) {
                entries.forEach(function (entry) {
                    const mod = MODULES.find(function (m) { return m.id === entry.target.id; });
                    if (!mod) return;

                    mod.visible = entry.isIntersecting;

                    // 第一次进入视口：触发加载
                    if (entry.isIntersecting && !mod.loaded) {
                        loadModule(mod);
                    }
                });
            }, {
                rootMargin: '200px 0px',  // 提前 200px 开始加载，减少用户等待
                threshold: 0.01
            });

            MODULES.forEach(function (mod) {
                const el = document.getElementById(mod.id);
                if (el) observer.observe(el);
            });

            // daily-diff 单独处理（在 market section 里但刷新间隔不同）
            // market 加载时会触发 loadDailyDiff，这里单独管理它的 10 分钟刷新
            const origLoadDailyDiff = loadDailyDiff;
            loadDailyDiff = function (isRefresh) {
                origLoadDailyDiff(isRefresh);
                if (!dailyDiffLoaded) {
                    dailyDiffLoaded = true;
                    const reloadDailyDiff = function () {
                        const marketMod = MODULES.find(function (m) { return m.id === 'market'; });
                        if (marketMod && marketMod.visible) {
                            origLoadDailyDiff(false);
                        }
                    };
                    dailyDiffTimer = pausableInterval(reloadDailyDiff, 10 * 60 * 1000);
                    _visibilityResumeHooks.push(reloadDailyDiff);
                }
            };

            // 链上温度计单独处理（10分钟刷新，不跟 market 的 5 分钟走）
            const origLoadThermometer = loadOnchainThermometer;
            let thermoTimer = null;
            let thermoLoaded = false;
            loadOnchainThermometer = function () {
                origLoadThermometer();
                if (!thermoLoaded) {
                    thermoLoaded = true;
                    const reloadThermometer = function () {
                        const marketMod = MODULES.find(function (m) { return m.id === 'market'; });
                        if (marketMod && marketMod.visible) {
                            origLoadThermometer();
                        }
                    };
                    thermoTimer = pausableInterval(reloadThermometer, 10 * 60 * 1000);
                    _visibilityResumeHooks.push(reloadThermometer);
                }
            };
        })();

        // ── 导航滚动高亮（IntersectionObserver） ──
        (function () {
            var sections = ['assets', 'overview', 'market', 'unlock', 'backtest', 'catalyst', 'tasks'];
            var tabs = document.querySelectorAll('.top-nav .nav-tab[data-section]');
            if (!('IntersectionObserver' in window) || tabs.length === 0) return;

            // 点击导航时立即触发对应模块加载（不等滚动动画）
            tabs.forEach(function (tab) {
                tab.addEventListener('click', function (e) {
                    var section = tab.getAttribute('data-section');
                    // MODULES 覆盖的模块统一走 loadModule（受 mod.loaded 保护，避免与懒加载重复触发）
                    var moduleIds = ['overview', 'market', 'backtest', 'tasks'];
                    if (moduleIds.indexOf(section) !== -1 && window.__loadWorkbenchModule) {
                        setTimeout(function () {
                            try { window.__loadWorkbenchModule(section); } catch (err) { }
                        }, 100);
                    } else if (section === 'catalyst') {
                        setTimeout(function () {
                            try { loadCatalystOverview(); } catch (err) { }
                        }, 100);
                    }
                });
            });

            var observer = new IntersectionObserver(function (entries) {
                entries.forEach(function (entry) {
                    if (entry.isIntersecting) {
                        var id = entry.target.id;
                        tabs.forEach(function (tab) {
                            tab.classList.toggle('active', tab.getAttribute('data-section') === id);
                        });
                        // 滚动到催化剂模块时触发加载
                        if (id === 'catalyst') {
                            loadCatalystOverview();
                        }
                    }
                });
            }, { rootMargin: '-30% 0px -60% 0px', threshold: 0 });

            sections.forEach(function (id) {
                var el = document.getElementById(id);
                if (el) observer.observe(el);
            });
        })();

        // ── 调度实时日志侧栏 ──
        var _scheduler = {
            latestTs: 0,
            paused: false,
            autoScroll: true,
            pollInterval: 5000,
            backoff: 1,
            maxLines: 500,
            timer: null,
            container: null,
            statusDot: null,
            emptyEl: null,
            seenKeys: new Set()
        };

        function initSchedulerFeed () {
            if (!_opsToken) return;
            _scheduler.container = document.getElementById('sb-log-container');
            _scheduler.statusDot = document.getElementById('sb-status-dot');
            if (!_scheduler.container) return;

            _scheduler.emptyEl = _scheduler.container.querySelector('.sb-log-empty');
            fetchSchedulerFeed();
        }

        function fetchSchedulerFeed () {
            if (!_opsToken) return;
            if (_scheduler.paused) {
                _scheduler.timer = setTimeout(fetchSchedulerFeed, _scheduler.pollInterval);
                return;
            }

            var url = '/api/scheduler/feed?limit=200';
            if (_scheduler.latestTs > 0) {
                url += '&since_ts=' + _scheduler.latestTs;
            }

            fetch(url, { headers: opsHeaders() })
                .then(function (r) {
                    if (r.status === 403) return null;
                    if (r.status === 429) {
                        return r.json().then(function (body) {
                            var wait = (body && body.retry_after ? body.retry_after * 1000 : _scheduler.pollInterval);
                            _scheduler.backoff = Math.min(_scheduler.backoff * 2, 8);
                            _scheduler.timer = setTimeout(fetchSchedulerFeed, Math.max(wait, _scheduler.pollInterval * _scheduler.backoff));
                            return null;
                        }).catch(function () { return null; });
                    }
                    if (!r.ok) throw new Error('HTTP ' + r.status);
                    return r.json();
                })
                .then(function (data) {
                    if (data && data.ok && data.logs) {
                        _scheduler.backoff = 1;
                        setSchedulerStatus(true);
                        appendSchedulerLogs(data.logs);
                        if (data.latest_ts && data.latest_ts > _scheduler.latestTs) {
                            _scheduler.latestTs = data.latest_ts;
                        }
                    }
                    _scheduler.timer = setTimeout(fetchSchedulerFeed, _scheduler.pollInterval);
                })
                .catch(function () {
                    setSchedulerStatus(false);
                    _scheduler.backoff = Math.min(_scheduler.backoff * 2, 8);
                    _scheduler.timer = setTimeout(fetchSchedulerFeed, _scheduler.pollInterval * _scheduler.backoff);
                });
        }

        function setSchedulerStatus (connected) {
            if (!_scheduler.statusDot) return;
            _scheduler.statusDot.classList.toggle('connected', connected);
            _scheduler.statusDot.classList.toggle('disconnected', !connected);
        }

        function appendSchedulerLogs (logs) {
            if (!logs || logs.length === 0) return;
            if (_scheduler.emptyEl) {
                _scheduler.emptyEl.style.display = 'none';
            }

            // 按时间正序追加（旧→新）
            logs.sort(function (a, b) { return a.created_at - b.created_at; });

            var frag = document.createDocumentFragment();
            var added = 0;
            logs.forEach(function (log) {
                var key = log.task_id + ':' + log.line_no;
                if (_scheduler.seenKeys.has(key)) return;
                _scheduler.seenKeys.add(key);
                var line = document.createElement('div');
                line.className = 'sb-log-line';
                var time = new Date(log.created_at * 1000);
                var timeStr = time.toLocaleTimeString('zh-CN', { hour12: false });
                var statusClass = 'status-' + (log.status || 'pending');
                line.innerHTML = '<span class="sb-log-time">[' + timeStr + ']</span> '
                    + '<span class="sb-log-task ' + statusClass + '">[' + escapeHtml(log.task_name || log.task_id) + ']</span> '
                    + '<span class="sb-log-content">' + escapeHtml(log.content || '') + '</span>';
                frag.appendChild(line);
                added++;
            });

            if (added === 0) return;

            _scheduler.container.appendChild(frag);

            // 裁剪到 maxLines
            var children = _scheduler.container.children;
            var extra = children.length - _scheduler.maxLines;
            if (extra > 0) {
                for (var i = 0; i < extra; i++) {
                    if (children[i] === _scheduler.emptyEl) continue;
                    _scheduler.container.removeChild(children[i]);
                    i--;
                    extra--;
                }
            }

            // 自动滚动
            if (_scheduler.autoScroll) {
                _scheduler.container.scrollTop = _scheduler.container.scrollHeight;
            }
        }

        function escapeHtml (str) {
            var div = document.createElement('div');
            div.appendChild(document.createTextNode(str));
            return div.innerHTML;
        }

        function toggleSchedulerPause () {
            _scheduler.paused = !_scheduler.paused;
            var btn = document.getElementById('sb-pause-btn');
            if (btn) btn.textContent = _scheduler.paused ? '继续' : '暂停';
        }

        function clearSchedulerLog () {
            if (!_scheduler.container) return;
            _scheduler.container.innerHTML = '<div class="sb-log-empty">等待日志...</div>';
            _scheduler.emptyEl = _scheduler.container.querySelector('.sb-log-empty');
            _scheduler.latestTs = 0;
        }

        function toggleSchedulerAutoScroll () {
            _scheduler.autoScroll = !_scheduler.autoScroll;
            var btn = document.getElementById('sb-autoscroll-btn');
            if (btn) btn.classList.toggle('active', _scheduler.autoScroll);
        }

        // ── 交易所地址验证栏 ──────────────────────────────────
        const _walletSidebar = {
            currentChain: '',
            pendingList: [],
            hasMore: true,
            loadingMore: false,
            totalCount: 0,
            lastStats: null,
            explorerMap: {
                eth: 'https://etherscan.io/address/',
                bsc: 'https://bscscan.com/address/',
                arbitrum: 'https://arbiscan.io/address/',
                base: 'https://basescan.org/address/',
                optimism: 'https://optimistic.etherscan.io/address/',
                polygon: 'https://polygonscan.com/address/',
                avalanche: 'https://snowtrace.io/address/',
                solana: 'https://solscan.io/account/',
                tron: 'https://tronscan.org/#/address/',
            },
            exchangeColors: {
                'Binance': '#f3ba2f',
                'Coinbase': '#0052ff',
                'OKX': '#37b8f2',
                'Kraken': '#5741d9',
                'Bybit': '#f7a600',
                'KuCoin': '#23af91',
                'Gate.io': '#2354e6',
                'Bitget': '#34a3ff',
                'Huobi': '#1e88e5',
                'MEXC': '#00b272',
            }
        };

        function getExplorerUrl (chain, address) {
            const base = _walletSidebar.explorerMap[chain] || 'https://debank.com/profile/';
            return base + address;
        }

        function truncateAddr (addr, chain) {
            if (!addr) return '';
            if (chain === 'solana' || chain === 'tron') {
                if (addr.length <= 12) return addr;
                return addr.slice(0, 6) + '...' + addr.slice(-4);
            }
            if (addr.length <= 14) return addr;
            return addr.slice(0, 8) + '...' + addr.slice(-6);
        }

        function applyWalletStats (stats) {
            const p = document.getElementById('ws-pending-count');
            const h = document.getElementById('ws-high-count');
            if (p) p.textContent = stats.totals.medium;
            if (h) h.textContent = stats.totals.high;

            // 生成链筛选按钮
            const filterEl = document.getElementById('ws-chain-filter');
            if (filterEl) {
                const chains = Object.keys(stats.by_chain).filter(c => stats.by_chain[c].medium > 0).sort();
                let html = `<button type="button" class="${_walletSidebar.currentChain === '' ? 'active' : ''}" data-chain="">全部 (${stats.totals.medium})</button>`;
                for (const c of chains) {
                    const n = stats.by_chain[c].medium;
                    html += `<button type="button" class="${_walletSidebar.currentChain === c ? 'active' : ''}" data-chain="${c}">${c.toUpperCase()} (${n})</button>`;
                }
                filterEl.innerHTML = html;
                filterEl.querySelectorAll('button').forEach(btn => {
                    btn.addEventListener('click', () => {
                        _walletSidebar.currentChain = btn.dataset.chain;
                        loadWalletPendingList(true); // 重置并重新加载
                    });
                });
            }
        }

        async function loadWalletStats () {
            if (!_opsToken) return;
            // 兼容保留：直接从 pending 接口取 stats（减少一次独立请求）
            // 如果已有缓存就用缓存
            if (_walletSidebar.lastStats) {
                applyWalletStats(_walletSidebar.lastStats);
                return;
            }
            try {
                const r = await fetch('/api/exchange-wallets/pending?limit=1', { headers: opsHeaders() });
                const j = await r.json();
                if (r.status === 403 || j.code === 'OPS_AUTH_REQUIRED') return;
                if (!j.ok) throw new Error(j.error);
                if (j.stats) {
                    _walletSidebar.lastStats = j.stats;
                    applyWalletStats(j.stats);
                }
            } catch (e) {
                console.error('load wallet stats error:', e);
            }
        }

        async function loadWalletPendingList (reset) {
            const listEl = document.getElementById('ws-wallet-list');
            if (!listEl) return;

            if (reset) {
                _walletSidebar.pendingList = [];
                _walletSidebar.hasMore = true;
            }

            if (_walletSidebar.loadingMore) return;
            _walletSidebar.loadingMore = true;

            const isFirst = _walletSidebar.pendingList.length === 0;
            if (isFirst) {
                listEl.innerHTML = '<div class="wallet-empty"><div class="emoji">⏳</div>加载中...</div>';
            }

            try {
                const params = new URLSearchParams();
                if (_walletSidebar.currentChain) params.set('chain', _walletSidebar.currentChain);
                params.set('limit', 50);
                params.set('offset', _walletSidebar.pendingList.length);
                const r = await fetch('/api/exchange-wallets/pending?' + params.toString(), { headers: opsHeaders() });
                const j = await r.json();
                if (r.status === 403 || j.code === 'OPS_AUTH_REQUIRED') return;
                if (!j.ok) throw new Error(j.error);

                // 应用统计数据（一次请求拿列表+统计）
                if (j.stats) {
                    _walletSidebar.lastStats = j.stats;
                    applyWalletStats(j.stats);
                }

                const newItems = j.data || [];
                if (isFirst) {
                    _walletSidebar.pendingList = newItems;
                } else {
                    _walletSidebar.pendingList = _walletSidebar.pendingList.concat(newItems);
                }
                _walletSidebar.hasMore = _walletSidebar.pendingList.length < j.total;
                _walletSidebar.totalCount = j.total;

                renderWalletList();
            } catch (e) {
                console.error('load wallet list error:', e);
                if (isFirst) {
                    listEl.innerHTML = `<div class="wallet-empty"><div class="emoji">❌</div>加载失败<br>${e.message || e}</div>`;
                }
            } finally {
                _walletSidebar.loadingMore = false;
            }
        }

        function renderWalletList () {
            const listEl = document.getElementById('ws-wallet-list');
            if (!listEl) return;
            const items = _walletSidebar.pendingList;
            if (!items || items.length === 0) {
                listEl.innerHTML = '<div class="wallet-empty"><div class="emoji">✅</div>暂无待验证地址</div>';
                return;
            }

            let html = '';
            for (const w of items) {
                const color = _walletSidebar.exchangeColors[w.exchange_name] || '#4ea1ff';
                const explorerUrl = getExplorerUrl(w.chain, w.address);
                const shortAddr = truncateAddr(w.address, w.chain);
                const source = w.source ? w.source.replace('auto_', '').replace(';manual_verified', '') : '';
                html += `
                <div class="wallet-item" data-id="${w.wallet_id}">
                    <div class="wi-top">
                        <span class="wi-exchange" style="color:${color}">${w.exchange_name}</span>
                        <span class="wi-chain">${w.chain}</span>
                    </div>
                    <div class="wi-address">
                        <a href="${explorerUrl}" target="_blank" rel="noopener" title="${w.address}">${shortAddr}</a>
                    </div>
                    <div class="wi-actions">
                        <button type="button" class="btn-approve" onclick="verifyWallet(${w.wallet_id}, 'approve')">✅ 验证通过</button>
                        <button type="button" class="btn-reject" onclick="verifyWallet(${w.wallet_id}, 'reject')">❌ 非交易所</button>
                    </div>
                </div>`;
            }

            // 加载更多 / 计数
            const total = _walletSidebar.totalCount || items.length;
            if (_walletSidebar.hasMore) {
                html += `<div class="wallet-load-more"><button type="button" onclick="loadWalletPendingList()">加载更多 (${items.length} / ${total})</button></div>`;
            } else if (items.length > 50) {
                html += `<div class="wallet-load-more" style="opacity:.6">已显示全部 ${items.length} 条</div>`;
            }
            listEl.innerHTML = html;
        }

        function verifyWallet (walletId, action) {
            const itemEl = document.querySelector(`.wallet-item[data-id="${walletId}"]`);
            if (!itemEl) return;

            // approve 走弹窗编辑后提交（可以修改交易所名称和标签
            if (action === 'approve') {
                openWalletVerifyModal(walletId);
                return;
            }

            // reject 直接执行删除（无需弹窗
            _doVerifyWallet(walletId, 'reject', null, null, itemEl);
        }

        // 打开验证编辑弹窗
        function openWalletVerifyModal (walletId) {
            const wallet = _walletSidebar.pendingList.find(w => w.wallet_id === walletId);
            if (!wallet) return;

            const modal = document.getElementById('wallet-verify-modal');
            if (!modal) return;

            document.getElementById('wvm-address').textContent = wallet.address;
            document.getElementById('wvm-chain').textContent = wallet.chain.toUpperCase();
            document.getElementById('wvm-exchange-name').value = wallet.exchange_name || '';
            document.getElementById('wvm-label').value = wallet.label || '';

            // 重置确认按钮状态（防止上次提交后残留"提交中"）
            const confirmBtn = modal.querySelector('.wvm-btn-confirm');
            if (confirmBtn) {
                confirmBtn.textContent = '确认通过';
                confirmBtn.style.opacity = '';
                confirmBtn.disabled = false;
                confirmBtn._originalText = null;
            }

            // 存当前 walletId
            modal._walletId = walletId;
            modal.style.display = 'flex';

            // 聚焦到交易所名称输入框
            setTimeout(() => {
                const input = document.getElementById('wvm-exchange-name');
                if (input) {
                    input.focus();
                    input.select();
                }
            }, 50);
        }

        function closeWalletVerifyModal () {
            const modal = document.getElementById('wallet-verify-modal');
            if (modal) {
                // 关闭前重置按钮状态，防止下次打开残留"提交中"
                const confirmBtn = modal.querySelector('.wvm-btn-confirm');
                if (confirmBtn) {
                    confirmBtn.textContent = '确认通过';
                    confirmBtn.style.opacity = '';
                    confirmBtn.disabled = false;
                    confirmBtn._originalText = null;
                }
                modal.style.display = 'none';
                modal._walletId = null;
            }
        }

        async function submitWalletVerify () {
            const modal = document.getElementById('wallet-verify-modal');
            if (!modal || !modal._walletId) return;

            const walletId = modal._walletId;
            const exchangeName = document.getElementById('wvm-exchange-name').value.trim();
            const label = document.getElementById('wvm-label').value.trim();

            if (!exchangeName) {
                alert('请输入交易所名称');
                return;
            }

            const itemEl = document.querySelector(`.wallet-item[data-id="${walletId}"]`);
            const confirmBtn = document.querySelector('#wallet-verify-modal .wvm-btn-confirm');
            if (confirmBtn) {
                confirmBtn._originalText = confirmBtn.textContent;
                confirmBtn.textContent = '提交中...';
                confirmBtn.style.opacity = '0.6';
                confirmBtn.disabled = true;
            }

            try {
                const r = await fetch('/api/exchange-wallets/verify', {
                    method: 'POST',
                    headers: opsHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify({
                        wallet_id: walletId,
                        action: 'approve',
                        exchange_name: exchangeName,
                        label: label
                    })
                });
                const j = await r.json();
                if (!j.ok) throw new Error(j.error || '操作失败');

                closeWalletVerifyModal();

                // 复用原 verify 的成功处理逻辑
                if (j.changed === false) {
                    if (itemEl) {
                        const btnEl = itemEl.querySelector('.btn-approve');
                        if (btnEl) {
                            btnEl.textContent = '✅ 验证通过';
                            btnEl.style.opacity = '';
                        }
                        itemEl.style.pointerEvents = '';
                        itemEl.style.transition = 'background 0.3s';
                        itemEl.style.background = 'rgba(245, 158, 11, 0.1)';
                        setTimeout(() => {
                            if (itemEl) itemEl.style.background = '';
                        }, 800);
                    }
                    return;
                }

                if (itemEl) {
                    itemEl.classList.add('removing');
                    setTimeout(() => {
                        if (itemEl.parentNode) itemEl.parentNode.removeChild(itemEl);
                    }, 200);
                }

                _walletSidebar.pendingList = _walletSidebar.pendingList.filter(w => w.wallet_id !== walletId);
                if (_walletSidebar.totalCount) _walletSidebar.totalCount--;

                const wallet = _walletSidebar.pendingList.find(w => w.wallet_id === walletId) ||
                    { chain: itemEl?.querySelector('.wi-chain')?.textContent };
                if (_walletSidebar.lastStats) {
                    _walletSidebar.lastStats.totals.medium = Math.max(0, _walletSidebar.lastStats.totals.medium - 1);
                    _walletSidebar.lastStats.totals.high = (_walletSidebar.lastStats.totals.high || 0) + 1;
                    const chainKey = wallet.chain || itemEl?.querySelector('.wi-chain')?.textContent;
                    if (chainKey && _walletSidebar.lastStats.by_chain[chainKey]) {
                        _walletSidebar.lastStats.by_chain[chainKey].medium = Math.max(0, _walletSidebar.lastStats.by_chain[chainKey].medium - 1);
                        _walletSidebar.lastStats.by_chain[chainKey].high = (_walletSidebar.lastStats.by_chain[chainKey].high || 0) + 1;
                    }
                    applyWalletStats(_walletSidebar.lastStats);
                }

                if (_walletSidebar.pendingList.length === 0) {
                    renderWalletList();
                } else {
                    renderWalletList();
                }
            } catch (e) {
                console.error('submit wallet verify error:', e);
                // 恢复按钮
                if (confirmBtn) {
                    confirmBtn.textContent = confirmBtn._originalText || '✅ 确认通过';
                    confirmBtn.style.opacity = '';
                    confirmBtn.disabled = false;
                }
                alert('验证失败：' + (e.message || e));
            }
        }

        // 内部执行 verify 的底层函数（reject 直接走这里）
        async function _doVerifyWallet (walletId, action, exchangeName, label, itemEl) {
            const btnSelector = action === 'approve' ? '.btn-approve' : '.btn-reject';
            const btnEl = itemEl ? itemEl.querySelector(btnSelector) : null;

            if (!itemEl) return;

            // 立即视觉反馈
            if (btnEl) {
                btnEl._originalText = btnEl.textContent;
                btnEl.textContent = '处理中...';
                btnEl.style.opacity = '0.6';
            }
            itemEl.style.pointerEvents = 'none';

            try {
                const body = { wallet_id: walletId, action: action };
                if (exchangeName) body.exchange_name = exchangeName;
                if (label) body.label = label;

                const r = await fetch('/api/exchange-wallets/verify', {
                    method: 'POST',
                    headers: opsHeaders({ 'Content-Type': 'application/json' }),
                    body: JSON.stringify(body)
                });
                const j = await r.json();
                if (!j.ok) throw new Error(j.error || '操作失败');

                if (j.changed === false) {
                    // 没有实际变更（可能已经处理过）
                    if (btnEl) {
                        btnEl.textContent = btnEl._originalText || (action === 'approve' ? '✅ 验证通过' : '❌ 非交易所');
                        btnEl.style.opacity = '';
                    }
                    itemEl.style.pointerEvents = '';
                    // 闪烁一下表示已处理过
                    itemEl.style.transition = 'background 0.3s';
                    itemEl.style.background = 'rgba(245, 158, 11, 0.1)';
                    setTimeout(() => {
                        if (itemEl) itemEl.style.background = '';
                    }, 800);
                    return;
                }

                if (itemEl) {
                    itemEl.classList.add('removing');
                    setTimeout(() => {
                        if (itemEl.parentNode) itemEl.parentNode.removeChild(itemEl);
                    }, 200);
                }

                // 从本地列表移除
                _walletSidebar.pendingList = _walletSidebar.pendingList.filter(w => w.wallet_id !== walletId);
                if (_walletSidebar.totalCount) _walletSidebar.totalCount--;

                // 本地更新统计（无需重新请求）
                const wallet = _walletSidebar.pendingList.find(w => w.wallet_id === walletId) ||
                    { chain: itemEl?.querySelector('.wi-chain')?.textContent };
                if (_walletSidebar.lastStats) {
                    _walletSidebar.lastStats.totals.medium = Math.max(0, _walletSidebar.lastStats.totals.medium - 1);
                    if (action === 'approve') {
                        _walletSidebar.lastStats.totals.high = (_walletSidebar.lastStats.totals.high || 0) + 1;
                    }
                    if (wallet.chain && _walletSidebar.lastStats.by_chain[wallet.chain]) {
                        _walletSidebar.lastStats.by_chain[wallet.chain].medium = Math.max(0, _walletSidebar.lastStats.by_chain[wallet.chain].medium - 1);
                        if (action === 'approve') {
                            _walletSidebar.lastStats.by_chain[wallet.chain].high = (_walletSidebar.lastStats.by_chain[wallet.chain].high || 0) + 1;
                        }
                    }
                    applyWalletStats(_walletSidebar.lastStats);
                }

                // 如果列表空了，显示空状态
                if (_walletSidebar.pendingList.length === 0) {
                    renderWalletList();
                } else {
                    // 重新渲染以更新计数
                    renderWalletList();
                }
            } catch (e) {
                console.error('verify wallet error:', e);
                // 恢复按钮状态
                if (btnEl) {
                    btnEl.textContent = (btnEl._originalText || (action === 'approve' ? '✅ 验证通过' : '❌ 非交易所'));
                    btnEl.style.opacity = '';
                }
                if (itemEl) {
                    itemEl.style.pointerEvents = '';
                    // 闪烁红色表示错误
                    itemEl.style.transition = 'background 0.3s';
                    itemEl.style.background = 'rgba(239, 68, 68, 0.15)';
                    setTimeout(() => {
                        if (itemEl) itemEl.style.background = '';
                    }, 800);
                }
                // 错误提示：在按钮下方显示文字，不用 alert（避免被拦截）
                const errMsg = document.createElement('div');
                errMsg.style.cssText = 'color:#f87171;font-size:11px;margin-top:4px;text-align:center;';
                errMsg.textContent = '失败：' + (e.message || e);
                if (itemEl) {
                    itemEl.appendChild(errMsg);
                    setTimeout(() => { if (errMsg.parentNode) errMsg.remove(); }, 3000);
                }
            }
        }

        // 页面加载完成后初始化（CCKLINE-P1R-B1：两侧运维私有栏仅在 token 解锁后初始化）
        function initWalletSidebar () {
            if (!_opsToken) return;
            // 只发一次请求：pending 接口已包含 stats 数据
            loadWalletPendingList(true);
        }

        function initOpsPrivateIfUnlocked () {
            if (!_opsToken) return;
            opsGateUnlock();
            loadTaskDefs();
            loadTasks();
            loadTaskProgress();
        }

        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', initOpsPrivateIfUnlocked);
        } else {
            initOpsPrivateIfUnlocked();
        }

        // ── AI 追溯日志模态框 ──
        var __aiTraceData = [];
        var __aiTraceSelected = null;
        var __aiTraceFilter = 'all';   // all | highlighted | high | conflict

        // P0/P1（2026-09-22 审计）：解析 AI 响应 JSON 为结构化结论，供列表徽章/结论卡/维度条使用
        // 复验盲区 2：优先用后端 sanitize+normalize 后的 parsed_response（坏 JSON 也能显示、判定与系统一致），
        // 缺失时才回退本地 JSON.parse raw（历史/离线场景）
        function _parseTraceResp (item) {
            if (item && item.parsed_response) return item.parsed_response;
            try { return JSON.parse(item && item.raw_response || '{}'); } catch (e) { return null; }
        }

        // 信号类型 → 系统方向提示（供「AI 结论 vs 系统方向冲突」标记）
        function _signalDirHint (signalTypes) {
            var s = (signalTypes || []).map(function (x) { return String(x).toLowerCase(); });
            var hint = '';
            if (s.some(function (x) { return x === 'token_unlock' || x.indexOf('unlock') >= 0; })) hint = 'short';       // 解锁抛压 → 空
            if (s.some(function (x) { return x.indexOf('distribut') >= 0; })) hint = 'short';
            if (s.some(function (x) { return x === 'whale_flow' || x.indexOf('accumulat') >= 0 || x.indexOf('outflow') >= 0; })) hint = 'long';
            if (s.some(function (x) { return x === 'etf_flow'; })) hint = 'long';
            if (s.some(function (x) { return x === 'fng_extreme'; })) hint = 'long';
            return hint;
        }

        function _isTraceConflict (item, resp) {
            if (!resp || resp.error) return false;
            var dir = (resp.direction || 'neutral').toLowerCase();
            var hint = _signalDirHint(item.signal_types);
            if (!hint) return false;
            // 系统给方向提示但模型给中性 / 方向相反 → 冲突
            if (dir === 'neutral' && hint) return true;
            return dir !== hint;
        }

        function _dirChipHtml (dir) {
            dir = (dir || '').toLowerCase();
            if (dir === 'long') return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;color:#f87171;background:rgba(220,38,38,.15)">▲ 多</span>';
            if (dir === 'short') return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;color:#4ade80;background:rgba(34,197,94,.12)">▼ 空</span>';
            return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;color:#9ca3af;background:rgba(107,114,128,.18)">◆ 中性</span>';
        }

        function _confBadgeHtml (conf) {
            conf = (conf || '').toUpperCase();
            if (conf === 'HIGH') return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:800;color:#f87171;background:rgba(220,38,38,.18)">HIGH</span>';
            if (conf === 'LOW') return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:600;color:#94a3b8;background:rgba(100,116,139,.18)">LOW</span>';
            return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;color:#fbbf24;background:rgba(245,158,11,.16)">MED</span>';
        }

        function _traceScoreChip (score) {
            if (score == null) return '';
            var color = score >= 70 ? '#f87171' : score >= 55 ? '#fbbf24' : '#9ca3af';
            return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;color:' + color + ';background:rgba(100,116,139,.15)">' + score + '分</span>';
        }

        function _traceHighlightChip (resp) {
            if (resp && resp.should_highlight) return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:800;color:#f87171;background:rgba(220,38,38,.18)">🔥 入选高亮</span>';
            return '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;color:#6b7280;background:rgba(75,85,99,.15)">未入选</span>';
        }

        function openAiTraceModal () {
            var overlay = document.getElementById('ai-trace-modal-overlay');
            if (!overlay) {
                _buildAiTraceModal();
                overlay = document.getElementById('ai-trace-modal-overlay');
            }
            overlay.classList.add('visible');
            loadAiTraceList();
        }

        function closeAiTraceModal () {
            var overlay = document.getElementById('ai-trace-modal-overlay');
            if (overlay) overlay.classList.remove('visible');
        }

        function _buildAiTraceModal () {
            var html =
                '<div class="ai-trace-modal-overlay" id="ai-trace-modal-overlay" onclick="if(event.target===this)closeAiTraceModal()">' +
                '<div class="ai-trace-modal">' +
                '<div class="ai-trace-modal-head">' +
                '<div class="ai-trace-modal-title">' +
                '🔍 AI 信号分析追溯日志' +
                '<span class="meta" id="ai-trace-meta"></span>' +
                '</div>' +
                '<button type="button" class="ai-trace-modal-close" onclick="closeAiTraceModal()">×</button>' +
                '</div>' +
                '<div class="ai-trace-modal-body">' +
                '<div class="ai-trace-filter" id="ai-trace-filter">' +
                '<span class="filter-label">筛选：</span>' +
                '<button type="button" class="filter-chip active" data-f="all" onclick="setAiTraceFilter(\'all\')">全部</button>' +
                '<button type="button" class="filter-chip" data-f="highlighted" onclick="setAiTraceFilter(\'highlighted\')">🔥 入选高亮</button>' +
                '<button type="button" class="filter-chip" data-f="high" onclick="setAiTraceFilter(\'high\')">HIGH</button>' +
                '<button type="button" class="filter-chip" data-f="conflict" onclick="setAiTraceFilter(\'conflict\')">方向冲突</button>' +
                '</div>' +
                '<div class="ai-trace-list" id="ai-trace-list">' +
                '<div class="ai-trace-list-empty">加载中...</div>' +
                '</div>' +
                '<div class="ai-trace-detail" id="ai-trace-detail">' +
                '<div class="ai-trace-detail-empty">选择左侧日志查看详情</div>' +
                '</div>' +
                '</div>' +
                '</div>' +
                '</div>';
            document.body.insertAdjacentHTML('beforeend', html);
        }

        async function loadAiTraceList () {
            var listEl = document.getElementById('ai-trace-list');
            var metaEl = document.getElementById('ai-trace-meta');
            listEl.innerHTML = '<div class="ai-trace-list-empty">加载中...</div>';

            try {
                var res = await fetch('/api/ai-trace?tag=signal_v2&limit=50');
                var data = await res.json();
                if (!data.ok) throw new Error(data.error || '加载失败');

                __aiTraceData = data.data || [];
                metaEl.textContent = ' · ' + data.date + ' · 共 ' + data.total + ' 条';

                if (__aiTraceData.length === 0) {
                    listEl.innerHTML = '<div class="ai-trace-list-empty">暂无追溯日志<br><span style="font-size:11px;">AI 信号分析运行后会在此展示</span></div>';
                    document.getElementById('ai-trace-detail').innerHTML =
                        '<div class="ai-trace-detail-empty">暂无日志</div>';
                    return;
                }
                _renderAiTraceList();

            } catch (e) {
                listEl.innerHTML = '<div class="ai-trace-list-empty">加载失败：' + e.message + '</div>';
            }
        }

        function setAiTraceFilter (f) {
            __aiTraceFilter = f;
            var chips = document.querySelectorAll('#ai-trace-filter .filter-chip');
            chips.forEach(function (c) {
                c.classList.toggle('active', c.getAttribute('data-f') === f);
            });
            _renderAiTraceList();
        }

        function _renderAiTraceList () {
            var listEl = document.getElementById('ai-trace-list');
            if (!listEl) return;
            var html = '';
            var filtered = [];
            for (var i = 0; i < __aiTraceData.length; i++) {
                var it = __aiTraceData[i];
                var r = _parseTraceResp(it);
                if (__aiTraceFilter === 'highlighted' && !(r && r.should_highlight)) continue;
                if (__aiTraceFilter === 'high' && !((r && (r.confidence || '').toUpperCase()) === 'HIGH')) continue;
                if (__aiTraceFilter === 'conflict' && !_isTraceConflict(it, r)) continue;
                filtered.push(i);
            }

            for (var fi = 0; fi < filtered.length; fi++) {
                var i = filtered[fi];
                var item = __aiTraceData[i];
                var symbol = item.symbol || (item.asset_id ? ('#' + item.asset_id) : '聚合信号');
                var signalTags = (item.signal_types || []).map(function (s) {
                    return '<span>' + _signalLabel(s) + '</span>';
                }).join('');
                var timeStr = item.ts ? item.ts.split('T')[1] || item.ts : '';
                var thinkingBadge = item.has_thinking ? '<span class="ai-trace-item-thinking">🧠 思考</span>' : '';

                // P1（2026-09-22 审计）：列表项补方向/分数/置信度/入选高亮预览
                var r = _parseTraceResp(item);
                var dir = r ? r.direction : '';
                var score = r && r.overall_score != null ? r.overall_score : null;
                var conf = r ? r.confidence : '';
                var conflict = _isTraceConflict(item, r);
                var badgeRow =
                    '<div style="margin-top:4px;display:flex;flex-wrap:wrap;gap:4px;align-items:center">' +
                    _dirChipHtml(dir) +
                    _confBadgeHtml(conf) +
                    _traceScoreChip(score) +
                    _traceHighlightChip(r) +
                    (conflict ? '<span style="display:inline-block;padding:1px 6px;border-radius:4px;font-size:10px;font-weight:700;color:#e879f9;background:rgba(217,70,239,.15)">⚠️ 方向冲突</span>' : '') +
                    '</div>';

                html +=
                    '<div class="ai-trace-list-item' + (fi === 0 ? ' active' : '') + '" ' +
                    'onclick="selectAiTraceByIndex(' + i + ')" data-idx="' + i + '" data-fi="' + fi + '">' +
                    '<div class="ai-trace-item-symbol">' + symbol + '</div>' +
                    '<div class="ai-trace-item-signals">' + signalTags + '</div>' +
                    badgeRow +
                    '<div class="ai-trace-item-ts">' +
                    '<span>' + timeStr + '</span>' +
                    thinkingBadge +
                    '</div>' +
                    '</div>';
            }
            listEl.innerHTML = html;

            // 默认选中第一条
            if (filtered.length > 0) {
                __aiTraceSelected = filtered[0];
                renderAiTraceDetail(filtered[0]);
            } else {
                __aiTraceSelected = null;
                document.getElementById('ai-trace-detail').innerHTML =
                    '<div class="ai-trace-detail-empty">当前筛选下无日志</div>';
            }
        }

        function selectAiTrace (idx) {
            selectAiTraceByIndex(idx);
        }

        function selectAiTraceByIndex (idx) {
            var items = document.querySelectorAll('.ai-trace-list-item');
            items.forEach(function (el) {
                el.classList.toggle('active', parseInt(el.getAttribute('data-idx'), 10) === idx);
            });
            __aiTraceSelected = idx;
            renderAiTraceDetail(idx);
        }

        // P1（2026-09-22 审计）：score_card 六维分数进度条
        function _dimBarsHtml (scoreCard) {
            if (!scoreCard) return '';
            var dims = [
                ['valuation', '估值'], ['technical', '技术'], ['onchain', '链上'],
                ['fundamental', '基本面'], ['sentiment', '情绪'], ['catalyst', '催化']
            ];
            var out = '';
            for (var i = 0; i < dims.length; i++) {
                var d = scoreCard[dims[i][0]];
                var s = d && typeof d.score === 'number' ? d.score : (d && d.score != null ? Number(d.score) : null);
                if (s == null) continue;
                var c = s >= 70 ? '#f87171' : s >= 55 ? '#fbbf24' : '#9ca3af';
                var comment = d && d.comment ? _escapeHtml(String(d.comment)) : '';
                out +=
                    '<div style="margin-bottom:5px">' +
                    '<div style="display:flex;justify-content:space-between;font-size:11px;color:#94a3b8;margin-bottom:2px">' +
                    '<span>' + dims[i][1] + '</span><span style="color:' + c + ';font-weight:700">' + Math.round(s) + '</span>' +
                    '</div>' +
                    '<div style="height:5px;background:rgba(71,85,105,.25);border-radius:3px;overflow:hidden">' +
                    '<div style="height:100%;width:' + Math.min(100, Math.max(0, s)) + '%;background:' + c + ';border-radius:3px"></div>' +
                    '</div>' +
                    (comment ? '<div style="font-size:10px;color:#64748b;margin-top:2px">' + comment + '</div>' : '') +
                    '</div>';
            }
            return out;
        }

        function renderAiTraceDetail (idx) {
            var detailEl = document.getElementById('ai-trace-detail');
            var item = __aiTraceData[idx];
            if (!item) {
                detailEl.innerHTML = '<div class="ai-trace-detail-empty">无数据</div>';
                return;
            }

            var symbol = item.symbol || (item.asset_id ? ('#' + item.asset_id) : '聚合信号');
            var signalLabels = (item.signal_types || []).map(function (s) { return _signalLabel(s); }).join('、');

            var html = '';
            // P0（2026-09-22 审计）：结构化结论卡（方向/分数/置信度/入选高亮/方向冲突）
            var resp = _parseTraceResp(item);
            if (resp && !resp.error) {
                var conflict = _isTraceConflict(item, resp);
                var conflictTag = conflict
                    ? '<span style="display:inline-block;margin-left:6px;padding:1px 8px;border-radius:4px;font-size:10px;font-weight:700;color:#e879f9;background:rgba(217,70,239,.15)">⚠️ AI 结论与系统方向冲突</span>'
                    : '';
                html +=
                    '<div style="background:rgba(30,41,59,.7);border:1px solid #334155;border-radius:8px;padding:12px 14px;margin-bottom:10px">' +
                    '<div style="display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:8px">' +
                    '<span style="font-size:15px;font-weight:800;color:#e2e8f0">' + symbol + '</span>' +
                    _dirChipHtml(resp.direction) +
                    _confBadgeHtml(resp.confidence) +
                    '<span style="font-size:20px;font-weight:800;color:#f87171">' + (resp.overall_score != null ? resp.overall_score : '?') + '</span>' +
                    '<span style="font-size:10px;color:#64748b">综合评分</span>' +
                    _traceHighlightChip(resp) +
                    conflictTag +
                    '</div>' +
                    (resp.reason_summary ? '<div style="font-size:12px;color:#cbd5e1;line-height:1.6;margin-bottom:6px">' + _escapeHtml(resp.reason_summary) + '</div>' : '') +
                    (resp.reason_detail ? '<div style="font-size:11px;color:#94a3b8;line-height:1.6">' + _escapeHtml(String(resp.reason_detail).slice(0, 400)) + (String(resp.reason_detail).length > 400 ? '…' : '') + '</div>' : '') +
                    '</div>';

                // P1：score_card 六维分数可视化
                var dimsHtml = _dimBarsHtml(resp.score_card);
                if (dimsHtml) {
                    html +=
                        '<div class="ai-trace-section">' +
                        '<div class="ai-trace-section-title">📊 六维评分</div>' +
                        '<div style="padding:10px 12px">' + dimsHtml + '</div>' +
                        '</div>';
                }
            }

            // 元信息
            html +=
                '<div class="ai-trace-meta-row">' +
                '<div class="ai-trace-meta-item"><strong>币种：</strong>' + symbol + '</div>' +
                '<div class="ai-trace-meta-item"><strong>信号：</strong>' + signalLabels + '</div>' +
                '<div class="ai-trace-meta-item"><strong>时间：</strong>' + (item.ts || '-') + '</div>' +
                '<div class="ai-trace-meta-item"><strong>模型：</strong>' + (item.model || '-') + '</div>' +
                '<div class="ai-trace-meta-item"><strong>响应长度：</strong>' + (item.response_len || 0) + ' 字</div>' +
                (item.has_thinking ? '<div class="ai-trace-meta-item"><strong>思考长度：</strong>' + (item.thinking_len || 0) + ' 字</div>' : '') +
                '</div>';

            // AI 响应（原始 JSON）—— P0：默认折叠为二级入口
            var responseText = item.raw_response || '';
            try {
                var respObj = JSON.parse(responseText);
                responseText = JSON.stringify(respObj, null, 2);
            } catch (e) { /* 不是 JSON 就原样显示 */ }

            html +=
                '<div class="ai-trace-section">' +
                '<div class="ai-trace-section-title">' +
                '📤 AI 原始响应' +
                '<button type="button" class="toggle-btn" onclick="this.nextElementSibling.classList.toggle(\'collapsed\');this.textContent = this.nextElementSibling.classList.contains(\'collapsed\') ? \'展开\' : \'收起\'">展开</button>' +
                '</div>' +
                '<div class="ai-trace-section-content collapsed">' + _escapeHtml(responseText) + '</div>' +
                '</div>';

            // 思考过程—— P0（2026-09-22 审计）：默认折叠（60px 摘要 + 渐隐），展开看全文
            if (item.thinking_content) {
                html +=
                    '<div class="ai-trace-section">' +
                    '<div class="ai-trace-section-title">' +
                    '🧠 思考过程' +
                    '<button type="button" class="toggle-btn" onclick="this.nextElementSibling.classList.toggle(\'collapsed\');this.textContent = this.nextElementSibling.classList.contains(\'collapsed\') ? \'展开全文\' : \'收起\'">展开全文</button>' +
                    '</div>' +
                    '<div class="ai-trace-section-content collapsed" style="color:#6ee7b7;">' + _escapeHtml(item.thinking_content) + '</div>' +
                    '</div>';
            }

            // 用户输入（prompt）- 默认展开，方便排查
            html +=
                '<div class="ai-trace-section">' +
                '<div class="ai-trace-section-title">' +
                '📥 用户输入 (User Prompt)' +
                '<button type="button" class="toggle-btn" onclick="this.nextElementSibling.classList.toggle(\'collapsed\');this.textContent = this.nextElementSibling.classList.contains(\'collapsed\') ? \'展开\' : \'收起\'">收起</button>' +
                '</div>' +
                '<div class="ai-trace-section-content">' + _escapeHtml(item.user_prompt || '') + '</div>' +
                '</div>';

            // 系统提示词
            html +=
                '<div class="ai-trace-section">' +
                '<div class="ai-trace-section-title">' +
                '⚙️ 系统提示词 (System Prompt)' +
                '<button type="button" class="toggle-btn" onclick="this.nextElementSibling.classList.toggle(\'collapsed\');this.textContent = this.nextElementSibling.classList.contains(\'collapsed\') ? \'展开\' : \'收起\'">展开</button>' +
                '</div>' +
                '<div class="ai-trace-section-content collapsed">' + _escapeHtml(item.system_prompt || '') + '</div>' +
                '</div>';

            detailEl.innerHTML = html;
        }

        function _escapeHtml (str) {
            var div = document.createElement('div');
            div.textContent = str;
            return div.innerHTML;
        }

        function _signalLabel (type) {
            var map = {
                mvrv_deep_under: 'MVRV深度低估',
                mvrv_deep_over: 'MVRV深度高估',
                mvrv_under_watch: 'MVRV低估观察',
                mvrv_over_watch: 'MVRV高估观察',
                catalyst: '催化剂驱动',
                token_unlock: '解锁抛压',
                funding: '融资落地',
                whale_flow: '链上巨鲸',
                kol_onchain: 'KOL链上',
                github_activity: '开发活跃',
                etf_flow: 'ETF资金流',
                price_surge: '价格暴涨',
                price_crash: '价格暴跌',
                price_volume_surge: '量价齐升',
                volume_surge: '成交量异动',
                sector_inflow: '赛道资金流入',
                sector_outflow: '赛道资金流出',
                narrative: '赛道流入',
                chain_inflow: '链净流入',
                fng_extreme: '恐贪极端',
                leverage_extreme: '杠杆极端',
                stablecoin_inflow: '稳定币流入',
            };
            return map[type] || type;
        }

        // ── P2 刀 3 / C1：首屏一句话概况（优先加载，复用早报 M0_tldr 单源） ──
        let _briefLoading = false;
        let _briefData = null;

        function _briefBlocks(d) {
            const ms = d.metrics || [];
            const lines = ['观测结论：' + (d.headline || '无数据')];
            if (d.tldr_bias || d.tldr_action) lines.push('倾向：' + (d.tldr_bias || '无数据') + ' / ' + (d.tldr_action || '无数据'));
            ms.forEach(m => {
                lines.push((m.label || '指标') + '：' + (m.value == null ? '无数据' : P2.fmtNumber(m.value, m.unit))
                    + '（来源 ' + (m.source || '未标注') + ' · 更新 ' + P2.shortTime(m.as_of) + ' · 覆盖 ' + (m.coverage || '未标注') + '）');
            });
            return [
                { heading: '一句话观测结论', enabled: true, lines: lines.slice(0, 3) },
                { heading: '关键数字（单源对账）', enabled: true, lines: lines.slice(3).slice(0, 6) },
                { heading: '72h 解锁 / 催化剂摘要', enabled: true, lines: [
                    '未来 72h 解锁：' + (d.unlock_72h && d.unlock_72h.value != null ? '$' + P2.fmtNumber(d.unlock_72h.value, 'USD') : '无数据')
                        + ' · ' + (d.unlock_72h && d.unlock_72h.event_count != null ? d.unlock_72h.event_count + ' 条' : '无数据'),
                    '24h 新增信号：' + (d.catalyst_digest && d.catalyst_digest.value != null ? d.catalyst_digest.value : '无数据') + ' 条'
                ] }
            ];
        }

        async function loadOverviewBrief (force) {
            const box = document.getElementById('p2-visit-brief');
            if (!box || !window.P2) return;
            if (_briefLoading && !force) return;
            _briefLoading = true;
            if (!box.querySelector('.p2-metric')) box.innerHTML = P2.skeleton(2, '首屏概况加载中');
            try {
                const resp = await fetch('/api/overview-brief' + (force ? '?refresh=1' : ''));
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                const d = await resp.json();
                if (!d.ok) throw new Error(d.error || '概况接口失败');
                _briefData = d;
                const metricsHtml = (d.metrics || []).map(m =>
                    '<div>' + '<div style="font-size:11px;color:#8a92a0;margin-bottom:2px">' + escapeHtml(m.label || '') + '</div>'
                    + P2.metricBadgeHtml(m) + '</div>'
                ).join('');
                const dec = d.decision_counters;
                const decLine = dec && dec.actionable_open != null
                    ? ' · 决策台守卫后精确计数 A/B=' + dec.actionable_open + ' / 总 open=' + dec.total_open + '（' + P2.shortTime(dec.as_of) + '）'
                    : '';
                box.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">'
                    + '<div style="font-size:13px;font-weight:700;color:#e6e8eb">📌 今日一句话概况'
                    + (d.tldr_bias ? ' <span style="font-weight:500;color:#93c5fd">· ' + escapeHtml(d.tldr_bias)
                        + (d.tldr_action ? '（' + escapeHtml(d.tldr_action) + '）' : '') + '</span>' : '')
                    + '</div>'
                    + '<button type="button" class="p2-share-btn" onclick="exportBriefPng()">📷 导出概况 PNG</button></div>'
                    + '<div class="p2-brief-headline">' + escapeHtml(d.headline || '暂无一句话结论') + '</div>'
                    + (d.ai_guard && d.ai_guard.program_rendered
                        ? '<div style="font-size:12px;color:#aab4c4;margin:-6px 0 8px">📐 程序填数解读：'
                          + escapeHtml(d.ai_guard.program_rendered_refs || d.ai_guard.program_rendered)
                          + ' <span style="color:#fbbf24">（' + escapeHtml(d.ai_guard.disclaimer) + '）</span></div>'
                          + (d.ai_guard.ref_table && d.ai_guard.ref_order
                            ? '<div class="p2-ref-table" style="margin:-2px 0 10px;font-size:11px;color:#8a92a0">'
                              + '<b>句内编号引用对照：</b>'
                              + d.ai_guard.ref_order.map(function (rid) {
                                const r = d.ai_guard.ref_table[rid];
                                if (!r) return '';
                                return '<span style="display:inline-block;margin:2px 8px 2px 0;padding:2px 6px;'
                                    + 'border:1px solid #2a3446;border-radius:4px;background:#12151b" '
                                    + 'title="来源：' + escapeHtml(P2.shortSource(r.source))
                                    + ' · 更新：' + escapeHtml(P2.shortTime(r.as_of)) + '">'
                                    + '[' + escapeHtml(rid.slice(1)) + '] ' + escapeHtml(r.label || '')
                                    + ' = <b style="color:#e6e8eb">' + escapeHtml(r.formatted || P2.fmtNumber(r.value, r.unit) || '无数据') + '</b></span>';
                              }).join('') + '</div>'
                            : '')
                        : '')
                    + '<div class="p2-brief-metrics">' + metricsHtml + '</div>'
                    + '<div class="p2-brief-meta">来源：' + escapeHtml(d.headline_source || '')
                    + ' · 结论时点：' + escapeHtml(P2.shortTime(d.headline_as_of))
                    + ' · 72h 解锁与日历/追踪同源 biz.v_unlock_event_canonical'
                    + decLine
                    + '<br>每个数字均带来源 / 更新时间 / 覆盖率 / 口径；缺测显示「无数据」，不写 0；超过 48h 自动降级标注。'
                    + (d.caliber_notes && d.caliber_notes.length ? '<br>' + escapeHtml(d.caliber_notes[2] || '') : '')
                    + '<br>AI 可能看错，不是买卖建议；价格、金额、时间均由程序填入。'
                    + '</div>';
            } catch (e) {
                box.innerHTML = P2.failureBlock('首屏一句话概况', P2.lastOk('/api/overview-brief'), 'loadOverviewBrief(true)')
                    + '<div class="p2-brief-meta">AI 可能看错，不是买卖建议；价格、金额、时间均由程序填入。</div>';
            } finally {
                _briefLoading = false;
            }
        }

        function exportBriefPng () {
            if (!_briefData) return;
            const url = P2.renderPng({
                title: 'cckline.online · 今日一句话概况',
                subtitle: '来源：' + (_briefData.headline_source || '') + ' · 结论时点：' + P2.shortTime(_briefData.headline_as_of),
                blocks: _briefBlocks(_briefData),
                footnote: '数据时间：' + _briefData.generated_at + ' · 口径：每个数字带来源/时间/覆盖率，缺测不写 0，>48h 自动降级。'
            });
            P2.downloadPng(url, 'cckline-brief-' + new Date().toISOString().slice(0, 10) + '.png');
        }

        window.loadOverviewBrief = loadOverviewBrief;
        window.exportBriefPng = exportBriefPng;
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', function () { loadOverviewBrief(false); });
        } else {
            loadOverviewBrief(false);
        }

        // ── P2 刀 3 / C2：解锁日历出图与「复制此刻链接」 ──
        function _unlockPayload () {
            const d = _watchlistData || { items: [], caliberNote: '', fetched_at: null };
            return {
                scope: 'unlock',
                generated_at: d.fetched_at,
                caliber_note: d.caliberNote,
                items: (d.items || []).slice(0, 30).map(w => ({
                    symbol: w.symbol, name: w.name || w.canonical_name,
                    unlock_date: w.unlock_date, unlock_value_usd: w.unlock_value_usd,
                    unlock_ratio_mcap: w.unlock_ratio_mcap, source_code: w.source_code,
                    approaching: w.approaching, days_left: w.days_left
                }))
            };
        }

        function _unlockPngBlocks (p) {
            const sumOn = !document.getElementById('p2-unlock-summary') || document.getElementById('p2-unlock-summary').checked;
            const itemsOn = !document.getElementById('p2-unlock-items') || document.getElementById('p2-unlock-items').checked;
            const blocks = [];
            if (sumOn) {
                const valued = (p.items || []).filter(w => w.unlock_value_usd != null);
                const total = valued.reduce((a, b) => a + Number(b.unlock_value_usd || 0), 0);
                blocks.push({
                    heading: '解锁汇总（来源 biz.v_unlock_event_canonical）',
                    lines: [
                        '展示条目：' + (p.items || []).length + ' 条 · 金额覆盖：' + valued.length + '/' + (p.items || []).length,
                        '已标金额合计：' + (valued.length ? P2.fmtNumber(total, 'USD') : '无数据')
                    ]
                });
            }
            if (itemsOn) blocks.push({
                heading: '近期解锁明细（同一次读取，展示前 12 条）',
                lines: (p.items || []).slice(0, 12).map(w =>
                    (w.unlock_date || '日期未知') + ' · ' + (w.symbol || '?') + ' ' + (w.name || '')
                    + ' · ' + (w.unlock_value_usd == null ? '无数据' : '$' + P2.fmtNumber(w.unlock_value_usd, 'USD'))
                    + (w.unlock_ratio_mcap != null ? ' · 占市值 ' + Number(w.unlock_ratio_mcap).toFixed(2) + '%' : '')
                    + ' · 来源 ' + (w.source_code || 'canonical'))
            });
            return blocks;
        }

        function exportUnlockPng () {
            if (!window.P2) return;
            if (!_watchlistData) { alert('请先等待解锁数据加载完成再出图'); return; }
            const p = _unlockPayload();
            const url = P2.renderPng({
                title: 'cckline.online · 解锁日历',
                subtitle: '来源 biz.v_unlock_event_canonical · 数据读取：' + P2.shortTime(p.generated_at),
                blocks: _unlockPngBlocks(p),
                footnote: '数据时间：' + P2.shortTime(p.generated_at) + ' · 口径：' + (p.caliber_note || 'canonical 单值口径')
                    + ' · 缺测不写 0；>48h 子源自动降级。'
            });
            P2.downloadPng(url, 'cckline-unlock-' + new Date().toISOString().slice(0, 10) + '.png');
        }

        async function copyUnlockLink () {
            if (!window.P2) return;
            if (!_watchlistData) { alert('请先等待解锁数据加载完成再复制链接'); return; }
            const p = _unlockPayload();
            try {
                const rec = await P2.saveSnapshot('unlock', p, ['/api/watchlist'], p.caliber_note, p.generated_at);
                const link = location.origin + '/?snap=' + rec.snap_id + '&scope=unlock#unlock';
                await P2.copyText(link);
                alert('已复制此刻链接（展示快照 #' + rec.snap_id + '，保留 ' + rec.retention_days + ' 天）：\n' + link);
            } catch (e) { alert('复制此刻链接失败：' + e.message); }
        }

        async function initUnlockSnapshot () {
            const q = new URLSearchParams(location.search);
            const snap = q.get('snap'), scope = q.get('scope');
            if (!snap || scope !== 'unlock' || !window.P2) return false;
            _unlockSnapshotMode = true;
            const box = document.getElementById('watchlist-content');
            const rec = await P2.loadSnapshot(snap, 'unlock');
            if (!rec.ok) {
                box.innerHTML = P2.expiredNoticeHtml(rec.message);
                return true; // 过期明确提示，绝不显示当前数值
            }
            const p = rec.payload || {};
            const rows = Array.isArray(p.items) ? p.items : [];
            box.innerHTML = '<div class="p2-expired" style="border-color:#2563eb;background:rgba(37,99,235,.1);color:#bfdbfe">'
                + '<div class="p2-expired-title">🔗 只读展示快照 #' + escapeHtml(rec.snap_id) + '</div>'
                + '生成于 ' + escapeHtml(P2.shortTime(rec.created_at)) + ' · 保留 ' + escapeHtml(rec.retention_days)
                + ' 天 · 本页只显示快照内容，不显示当前实时数值。'
                + '<br><a href="/#unlock" style="color:#93c5fd">切回实时解锁追踪 →</a></div>'
                + '<div class="watchlist-grid">' + rows.map(w =>
                    '<div class="watchlist-card"><b>' + escapeHtml(w.symbol || '') + '</b> '
                    + escapeHtml(w.name || '') + ' · ' + escapeHtml(w.unlock_date || '')
                    + ' · ' + (w.unlock_value_usd == null ? '无数据' : '$' + P2.fmtNumber(w.unlock_value_usd, 'USD'))
                    + (w.unlock_ratio_mcap != null ? ' · ' + Number(w.unlock_ratio_mcap).toFixed(2) + '%' : '')
                    + '</div>').join('') + '</div>';
            return true;
        }

        window.exportUnlockPng = exportUnlockPng;
        window.copyUnlockLink = copyUnlockLink;
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', function () { initUnlockSnapshot(); });
        } else {
            initUnlockSnapshot();
        }

        // ── P2R-R4：板块级超时看门狗（含未滚动触发的板块）+ 加载策略说明 ──
        if (window.P2 && typeof window.P2.installSectionWatchdog === 'function') {
            if (document.readyState === 'loading') {
                document.addEventListener('DOMContentLoaded', function () { window.P2.installSectionWatchdog(); });
            } else {
                window.P2.installSectionWatchdog();
            }
        }
