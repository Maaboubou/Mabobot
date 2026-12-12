/**
 * 概览值班台
 *
 * 按值班决策优先级组织：
 * 1. 顶栏：系统健康 + 5 秒实时脉搏 + 主机资源胶囊
 * 2. 分级待处理：critical 自动展开，warning/info 默认折叠
 * 3. 四联 KPI：消息吞吐 / Bot 回复 / 今日成本 / 模型调用健康
 * 4. 工作区：态势与配额、实时任务与事件时间线、复盘统计
 */
const Dashboard = {
    PULSE_INTERVAL_MS: 5000,
    PULSE_TICK_MS: 1000,

    state: {
        loading: false,
        attentionItems: [],
        attentionSummary: {},
        attentionExpanded: false,
        attentionUserToggled: false,
        timelineItems: [],
        activeItems: [],
        selectedTimelineKey: null,
        selectedEntry: null,
        confirmCancelKey: null,
        pendingCancels: new Set(),
        eventsTimer: null,
        eventsInFlight: null,
        eventsController: null,
        lastEventsAt: 0,
        lastEventsSignature: null,
        logTarget: null,
        terminalLogs: new Map(),
        renderedLogs: [],
        logTimer: null,
        logController: null,
        timelineFilter: 'all',
        lastCodexStatus: null,
        pulse: null,
        pulseTimer: null,
        pulseTickTimer: null,
        pulseInFlight: false,
        pulseFailed: false,
        lastActivityAt: null,
        sparklines: {},
        trendMode: '24h',
        timeseries: null,
        hourlyData: [],
        hourlyGeneratedAt: null,
        hourlyIndex: null,
        hourlyPinned: false,
        hourlyBound: false,
        hostBound: false,
    },

    /* ===== 加载 ===== */

    async load(options = {}) {
        if (this.state.loading) {
            this.startPulse();
            return;
        }
        this.state.loading = true;
        this.setBusy(options.quiet !== true);
        this.startPulse();
        try {
            const requests = [
                API.dashboard.getTimeseries(),
                API.dashboard.getAttention(),
                this.refreshEvents({ quiet: false }),
                API.dashboard.getCodexStatus(),
                API.dashboard.getUsage('today'),
                API.dashboard.getUsageSeries(7),
                API.system.getStatus(),
                API.system.getHealthDetails(),
                API.wechat.getStatus(),
                API.wechat.getListeners(),
            ];
            const labels = ['趋势', '待处理', '事件', 'Codex', '模型用量', '用量趋势', '资源', '运行状态', '微信', '监听'];
            const settled = await Promise.allSettled(requests);
            const value = (index, fallback) => settled[index].status === 'fulfilled' ? settled[index].value : fallback;
            const failed = settled
                .map((item, index) => item.status === 'rejected' ? labels[index] : null)
                .filter(Boolean);

            const timeseries = value(0, null);
            const attention = value(1, null);
            const codexStatus = value(3, {
                status: 'error',
                quota_message: settled[3].reason?.message || 'Codex 状态暂不可用',
            });
            const usageToday = value(4, null);
            const usageSeries = value(5, null);
            const systemStatus = value(6, null);
            const health = value(7, null);
            const wechatStatus = value(8, null);
            const listened = value(9, null);

            this.state.timeseries = timeseries;
            this.renderStatus({ systemStatus, health, wechatStatus, listened, timeseries });
            this.renderAttention(attention, failed.includes('待处理'));
            this.renderKpis({ timeseries, usageToday, usageSeries });
            this.renderTrend(timeseries);
            this.renderUsageSummary(usageToday);
            this.renderTopChats(timeseries);
            this.renderCodexStatus(codexStatus);

            this.reportFreshness(failed);
        } catch (error) {
            console.error('Failed to render dashboard:', error);
            this.reportFreshness(['渲染']);
        } finally {
            this.state.loading = false;
            this.setBusy(false);
        }
    },

    refresh() {
        return this.load();
    },

    setBusy(busy) {
        const button = document.getElementById('dashboardRefreshBtn');
        if (!button) return;
        button.disabled = !!busy;
        const icon = button.querySelector('i');
        if (icon) icon.classList.toggle('spinning', !!busy);
    },

    reportFreshness(failed) {
        const updated = document.getElementById('dashboardUpdatedAt');
        if (!updated) return;
        const stamp = UI.formatTimeOfDay(new Date());
        updated.textContent = failed.length
            ? `${stamp} · ${failed.length} 项异常`
            : `更新 ${stamp}`;
        updated.title = failed.length ? `本次未取到：${failed.join('、')}` : '全部数据已刷新';
    },

    markStale(ids) {
        ids.forEach(id => {
            const element = document.getElementById(id);
            if (!element) return;
            element.dataset.stale = 'true';
            element.title = '本区域本次刷新失败，内容可能不是最新状态';
        });
    },

    /* ===== 顶栏状态 + 主机胶囊 ===== */

    renderStatus({ systemStatus, health, wechatStatus, listened, timeseries }) {
        const verdict = document.getElementById('dashboardVerdict');
        const verdictText = document.getElementById('dashboardVerdictText');
        const verdictMeta = document.getElementById('dashboardVerdictMeta');
        const facts = document.getElementById('dashboardStatusFacts');
        if (!verdict || !verdictText || !facts) return;

        const wechatOnline = wechatStatus?.status === 'connected' || wechatStatus?.running === true;
        const status = health?.status || (health ? (health.ready ? 'ready' : 'not_ready') : null);
        const paused = typeof App !== 'undefined' && App.processingEnabled === false;
        const verdictTone = paused && health?.ready ? 'is-paused'
            : status === 'ready' ? 'is-ok' : status === 'degraded' ? 'is-warning' : status ? 'is-danger' : 'is-checking';
        const verdictCopy = {
            'is-ok': ['运行正常', 'bi-check-circle'],
            'is-paused': ['消息处理已暂停', 'bi-pause-circle'],
            'is-warning': ['部分能力降级', 'bi-exclamation-triangle'],
            'is-danger': ['核心组件异常', 'bi-x-octagon'],
            'is-checking': ['状态读取中…', 'bi-circle'],
        }[verdictTone];
        verdict.dataset.tone = verdictTone.replace('is-', '');
        verdictText.textContent = verdictCopy[0];
        verdict.querySelector('i')?.setAttribute('class', `bi ${verdictCopy[1]}`);

        const activeOperations = Number(health?.operations?.active_count || 0);
        const metaParts = [];
        if (systemStatus?.uptime) metaParts.push(`面板 ${systemStatus.uptime}`);
        if (paused) metaParts.push('控制台在线');
        else if (!wechatOnline) metaParts.push('微信未连接');
        if (activeOperations) metaParts.push(`${activeOperations} 个后台任务`);
        verdictMeta.textContent = metaParts.join(' · ') || '微信、监听与后台任务正常';

        const listenedCount = listened?.listened_chats ? Object.keys(listened.listened_chats).length : null;
        const diskPercent = Number(systemStatus?.disk_percent);
        const cpuPercent = Number(systemStatus?.cpu_percent);
        const memoryPercent = Number(systemStatus?.memory_percent);
        const lastActivity = timeseries?.last_activity_at;

        const rows = [
            {
                label: '微信',
                value: paused ? '已暂停' : wechatOnline ? '在线' : '离线',
                tone: paused ? '' : wechatOnline ? 'is-ok' : 'is-danger',
                title: paused ? '可在顶部恢复消息处理' : wechatOnline ? '微信连接正常' : '机器人当前收不到消息',
            },
            {
                label: '监听',
                value: paused || listenedCount === null ? '—' : `${UI.formatNumber(listenedCount)} 聊`,
                tone: !paused && listenedCount ? 'is-ok' : '',
                title: '正在监听的聊天数量',
            },
            {
                id: 'dashboardLastMessageFact',
                valueId: 'dashboardLastMessageValue',
                label: '最后消息',
                value: lastActivity ? this.formatLiveAge(lastActivity) : '今天还没有消息',
                title: lastActivity || '今天还没有收到消息',
            },
        ];

        if (activeOperations) {
            rows.push({
                label: '后台任务',
                value: `${UI.formatNumber(activeOperations)} 项`,
                tone: 'is-busy',
                title: `${activeOperations} 个平台托管任务正在执行`,
            });
        }

        const temperature = this.temperatureFact(systemStatus?.temperature);
        if (Number.isFinite(diskPercent) && diskPercent >= 80) {
            rows.push({
                label: '磁盘',
                value: `${diskPercent.toFixed(0)}%`,
                tone: diskPercent >= 90 ? 'is-danger' : 'is-warning',
                title: `磁盘已用 ${diskPercent.toFixed(1)}%`,
            });
        }
        if (temperature && temperature.tone) {
            rows.push(temperature);
        }
        if (Number.isFinite(memoryPercent) && memoryPercent >= 80) {
            rows.push({
                label: '内存',
                value: `${memoryPercent.toFixed(0)}%`,
                tone: memoryPercent >= 90 ? 'is-danger' : 'is-warning',
                title: '内存占用偏高',
            });
        }
        if (Number.isFinite(cpuPercent) && cpuPercent >= 80) {
            rows.push({
                label: 'CPU',
                value: `${cpuPercent.toFixed(0)}%`,
                tone: cpuPercent >= 90 ? 'is-danger' : 'is-warning',
                title: 'CPU 占用偏高',
            });
        }

        facts.innerHTML = rows.map(row => `
            <li class="${row.tone || ''}"${row.id ? ` id="${row.id}"` : ''} title="${UI.escapeHtml(row.title || '')}">
                <span>${UI.escapeHtml(row.label)}</span>
                <strong${row.valueId ? ` id="${row.valueId}"` : ''}>${UI.escapeHtml(row.value)}</strong>
            </li>
        `).join('');
        facts.removeAttribute('data-stale');
        if (lastActivity && lastActivity > (this.state.lastActivityAt || '')) {
            this.state.lastActivityAt = lastActivity;
        }

        this.renderHostSummary({ systemStatus, diskPercent, cpuPercent, memoryPercent, temperature });
    },

    renderHostSummary({ systemStatus, diskPercent, cpuPercent, memoryPercent, temperature }) {
        const wrap = document.getElementById('dashboardHostWrap');
        const btn = document.getElementById('dashboardHostBtn');
        const summary = document.getElementById('dashboardHostSummary');
        const popover = document.getElementById('dashboardHostPopover');
        if (!wrap || !btn || !summary || !popover) return;

        const details = [];
        if (Number.isFinite(diskPercent)) {
            details.push({
                label: '磁盘占用',
                value: `${diskPercent.toFixed(1)}%`,
                tone: diskPercent >= 90 ? 'is-danger' : diskPercent >= 80 ? 'is-warning' : '',
            });
        }
        if (Number.isFinite(memoryPercent)) {
            details.push({
                label: '内存占用',
                value: `${memoryPercent.toFixed(1)}%`,
                tone: memoryPercent >= 90 ? 'is-danger' : memoryPercent >= 80 ? 'is-warning' : '',
            });
        }
        if (Number.isFinite(cpuPercent)) {
            details.push({
                label: 'CPU 占用',
                value: `${cpuPercent.toFixed(1)}%`,
                tone: cpuPercent >= 90 ? 'is-danger' : cpuPercent >= 80 ? 'is-warning' : '',
            });
        }
        if (temperature) {
            details.push({
                label: '硬件温度',
                value: temperature.value,
                tone: temperature.tone,
            });
        }
        if (systemStatus?.system_uptime) {
            details.push({ label: '连续开机', value: systemStatus.system_uptime, tone: '' });
        }

        if (!details.length) {
            wrap.hidden = true;
            return;
        }
        wrap.hidden = false;

        const brief = [];
        if (Number.isFinite(diskPercent)) brief.push(`盘 ${diskPercent.toFixed(0)}%`);
        if (temperature?.hottest !== undefined) brief.push(`${temperature.hottest.toFixed(0)}°C`);
        else if (Number.isFinite(memoryPercent)) brief.push(`存 ${memoryPercent.toFixed(0)}%`);
        summary.textContent = brief.join(' · ') || '主机状态';

        const hasDanger = details.some(item => item.tone === 'is-danger');
        const hasWarning = details.some(item => item.tone === 'is-warning');
        btn.classList.toggle('is-danger', hasDanger);
        btn.classList.toggle('is-warning', !hasDanger && hasWarning);

        popover.innerHTML = `<dl>${details.map(item => `
            <dt>${UI.escapeHtml(item.label)}</dt>
            <dd class="${item.tone || ''}">${UI.escapeHtml(item.value)}</dd>
        `).join('')}</dl>`;

        this.bindHostPopover(wrap, btn, popover);
    },

    bindHostPopover(wrap, btn, popover) {
        if (this.state.hostBound) return;
        this.state.hostBound = true;
        btn.addEventListener('click', event => {
            event.stopPropagation();
            const open = popover.hidden;
            popover.hidden = !open;
            btn.setAttribute('aria-expanded', open ? 'true' : 'false');
        });
        document.addEventListener('click', event => {
            if (!popover.hidden && !wrap.contains(event.target)) {
                popover.hidden = true;
                btn.setAttribute('aria-expanded', 'false');
            }
        });
        document.addEventListener('keydown', event => {
            if (event.key === 'Escape' && !popover.hidden) {
                popover.hidden = true;
                btn.setAttribute('aria-expanded', 'false');
            }
        });
    },

    temperatureFact(temperature) {
        const sensors = Array.isArray(temperature?.sensors)
            ? temperature.sensors.filter(sensor => Number.isFinite(Number(sensor?.celsius)))
            : [];
        if (!sensors.length) return null;
        const hottest = Math.max(...sensors.map(sensor => Number(sensor.celsius)));
        const tone = hottest >= 90 ? 'is-danger' : hottest >= 75 ? 'is-warning' : '';
        const readout = sensor => `${sensor.label || '温度'} ${Number(sensor.celsius).toFixed(1)}°C`;
        return {
            label: '温度',
            value: sensors.slice(0, 2).map(readout).join(' · '),
            hottest,
            tone,
            title: sensors.map(sensor => [
                readout(sensor), sensor.sensor_name, sensor.source,
            ].filter(Boolean).join(' · ')).join(' ｜ '),
        };
    },

    /* ===== 实时脉搏 ===== */

    startPulse() {
        if (document.hidden || document.getElementById('dashboard')?.classList.contains('d-none')) return;
        this.renderPulse();
        this.refreshPulse();
        if (!this.state.pulseTimer) {
            this.state.pulseTimer = setInterval(() => this.refreshPulse(), this.PULSE_INTERVAL_MS);
            this.refreshEvents();
            if (this.state.selectedEntry) this.syncInspectorLog();
        }
        if (!this.state.pulseTickTimer) {
            this.state.pulseTickTimer = setInterval(() => {
                this.renderPulse();
                this.tickLiveTasks();
            }, this.PULSE_TICK_MS);
        }
    },

    stopPulse() {
        clearTimeout(this.state.eventsTimer);
        this.state.eventsTimer = null;
        this.state.eventsController?.abort();
        this.state.eventsController = null;
        this.state.eventsInFlight = null;
        this.stopLogPolling();
        const drawer = document.getElementById('dashboardTaskLog');
        if (drawer?.open && !document.hidden) drawer.close();
        if (this.state.pulseTimer) {
            clearInterval(this.state.pulseTimer);
            this.state.pulseTimer = null;
        }
        if (this.state.pulseTickTimer) {
            clearInterval(this.state.pulseTickTimer);
            this.state.pulseTickTimer = null;
        }
    },

    async refreshPulse() {
        if (document.hidden || this.state.pulseInFlight) return;
        const shell = document.getElementById('dashboard');
        if (shell && shell.classList.contains('d-none')) return;
        this.state.pulseInFlight = true;
        try {
            const payload = await API.dashboard.getPulse();
            if (!payload?.windows?.['5m']) {
                throw new Error(payload?.error || '脉搏数据结构不完整');
            }
            this.state.pulseFailed = false;
            this.applyPulse(payload);
        } catch (error) {
            this.state.pulseFailed = true;
            this.renderPulse();
        } finally {
            this.state.pulseInFlight = false;
        }
    },

    applyPulse(payload) {
        const previous = this.state.pulse;
        const lastActivity = payload?.last_activity_at || null;
        if (lastActivity && lastActivity > (this.state.lastActivityAt || '')) {
            this.state.lastActivityAt = lastActivity;
        }
        this.state.pulse = payload || null;
        const advanced = !!lastActivity && lastActivity !== (previous?.last_activity_at || null);
        const received = Number(payload?.windows?.['5m']?.received || 0);
        const previousReceived = Number(previous?.windows?.['5m']?.received || 0);
        if (advanced && Date.now() - this.state.lastEventsAt >= 3000) this.refreshEvents();
        this.renderPulse({ flash: advanced || received > previousReceived });
    },

    pulseWindow(minutes) {
        return this.state.pulse?.windows?.[`${minutes}m`] || null;
    },

    pulseState() {
        if (this.state.pulseFailed) return 'stale';
        if (!this.state.pulse) return 'idle';
        if (Number(this.pulseWindow(1)?.received || 0) > 0) return 'live';
        if (Number(this.pulseWindow(5)?.received || 0) > 0) return 'recent';
        return 'idle';
    },

    renderPulse({ flash = false } = {}) {
        const five = this.pulseWindow(5) || {};
        const received = Number(five.received || 0);
        const replies = Number(five.replies || 0);
        const text = !this.state.pulse
            ? (this.state.pulseFailed ? '脉搏暂不可用' : '读取脉搏…')
            : received
                ? `近 5 分 收 ${UI.formatNumber(received)} / 发 ${UI.formatNumber(replies)}`
                : this.state.lastActivityAt
                    ? `静默 · ${UI.formatRelativeTime(this.state.lastActivityAt)}`
                    : '静默 · 今日暂无消息';

        const element = document.getElementById('dashboardPulse');
        const lastMessage = document.getElementById('dashboardLastMessageValue');
        const fact = document.getElementById('dashboardLastMessageFact');
        if (fact) {
            if (this.state.pulseFailed) {
                fact.dataset.stale = 'true';
                fact.title = '脉搏刷新失败，显示的可能是旧数据';
            } else {
                fact.removeAttribute('data-stale');
                fact.title = this.state.lastActivityAt || '今天还没有收到消息';
            }
        }
        if (lastMessage) {
            const age = this.state.lastActivityAt
                ? this.formatLiveAge(this.state.lastActivityAt)
                : '今天还没有消息';
            if (lastMessage.textContent !== age) lastMessage.textContent = age;
        }
        if (element) {
            element.dataset.state = this.pulseState();
            if (this.state.pulseFailed) {
                element.dataset.stale = 'true';
            } else {
                element.removeAttribute('data-stale');
            }
        }
        const textNode = document.getElementById('dashboardPulseText');
        if (textNode && textNode.textContent !== text) textNode.textContent = text;
        if (flash) {
            this.flashPulseNode(element);
            this.flashPulseNode(fact);
        }
    },

    flashPulseNode(element) {
        if (!element) return;
        element.classList.remove('is-flash');
        void element.offsetWidth;
        element.classList.add('is-flash');
        setTimeout(() => element.classList.remove('is-flash'), 900);
    },

    formatLiveAge(value) {
        let date;
        if (value instanceof Date) {
            date = value;
        } else {
            const raw = String(value || '');
            const normalized = raw.includes('T') ? raw : raw.replace(' ', 'T');
            date = new Date(normalized);
        }
        if (Number.isNaN(date.getTime())) return UI.formatRelativeTime(value);
        const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
        if (seconds < 10) return '刚刚';
        if (seconds < 60) return `${seconds} 秒前`;
        return UI.formatRelativeTime(value);
    },

    /* ===== 分级待处理 ===== */

    renderAttention(payload, stale) {
        const band = document.getElementById('dashboardAttentionBand');
        const list = document.getElementById('dashboardAttentionList');
        if (!band || !list) return;

        if (stale) {
            this.state.attentionItems = [];
            this.state.attentionSummary = {};
            band.hidden = false;
            band.classList.remove('has-critical');
            this.markStale(['dashboardAttentionBand']);
            list.hidden = false;
            list.innerHTML = '<li class="dashboard-attention-empty">本次未能读取待处理事项，稍后会自动重试。</li>';
            const count = document.getElementById('dashboardAttentionCount');
            const summary = document.getElementById('dashboardAttentionSummary');
            const toggle = document.getElementById('dashboardAttentionToggle');
            if (count) count.textContent = '—';
            if (summary) summary.textContent = '';
            if (toggle) toggle.hidden = true;
            return;
        }

        this.state.attentionItems = payload?.items || [];
        this.state.attentionSummary = payload?.summary || {};
        if (!this.state.attentionUserToggled && Number(this.state.attentionSummary?.critical || 0) > 0) {
            this.state.attentionExpanded = true;
        }
        this.applyAttention();
    },

    applyAttention() {
        const band = document.getElementById('dashboardAttentionBand');
        const list = document.getElementById('dashboardAttentionList');
        const count = document.getElementById('dashboardAttentionCount');
        const summaryEl = document.getElementById('dashboardAttentionSummary');
        const toggle = document.getElementById('dashboardAttentionToggle');
        const items = this.state.attentionItems;
        const summary = this.state.attentionSummary;

        if (!band || !list) return;
        if (!items.length) {
            band.hidden = true;
            band.classList.remove('has-critical');
            list.innerHTML = '';
            list.hidden = true;
            return;
        }
        band.hidden = false;
        const hasCritical = Number(summary.critical || 0) > 0;
        band.classList.toggle('has-critical', hasCritical);

        if (count) {
            count.textContent = UI.formatNumber(summary.total || items.length);
            count.classList.toggle('is-critical', hasCritical);
            count.classList.toggle('is-warning', !hasCritical && Number(summary.warning || 0) > 0);
        }
        if (summaryEl) {
            summaryEl.textContent = [
                [summary.critical, '严重'], [summary.warning, '警告'], [summary.info, '提示'],
            ]
                .filter(([value]) => Number(value) > 0)
                .map(([value, label]) => `${label} ${UI.formatNumber(value)}`)
                .join(' · ');
        }

        const expanded = this.state.attentionExpanded;
        if (toggle) {
            toggle.hidden = false;
            toggle.setAttribute('aria-expanded', expanded ? 'true' : 'false');
            toggle.innerHTML = expanded
                ? '收起<i class="bi bi-chevron-up" aria-hidden="true"></i>'
                : '展开<i class="bi bi-chevron-down" aria-hidden="true"></i>';
        }
        list.hidden = !expanded;
        if (!expanded) {
            this.state.attentionVisible = [];
            list.innerHTML = '';
            return;
        }

        this.state.attentionVisible = items;
        list.innerHTML = items.map((item, index) => this.attentionItemHtml(item, index)).join('');
        list.removeAttribute('data-stale');
    },

    attentionItemHtml(item, index) {
        const severity = ['critical', 'warning', 'info'].includes(item.severity) ? item.severity : 'info';
        const icons = { critical: 'bi-exclamation-octagon', warning: 'bi-exclamation-triangle', info: 'bi-info-circle' };
        const action = item.action && item.action.tab
            ? `<button type="button" class="dashboard-text-action" onclick="Dashboard.openAttention(${index})">${UI.escapeHtml(item.action.label || '查看')}</button>`
            : '';
        const at = item.at ? UI.formatRelativeTime(item.at) : '';
        return `
            <li class="dashboard-attention-item is-${severity}">
                <i class="bi ${icons[severity]}" aria-hidden="true"></i>
                <div class="dashboard-attention-copy">
                    <strong>${UI.escapeHtml(item.title || '')}</strong>
                    ${item.detail ? `<p>${UI.escapeHtml(item.detail)}</p>` : ''}
                </div>
                ${at ? `<span class="dashboard-attention-time">${UI.escapeHtml(at)}</span>` : ''}
                ${action}
            </li>
        `;
    },

    openAttention(index) {
        const item = (this.state.attentionVisible || [])[index];
        if (item?.action) this.navigate(item.action);
    },

    toggleAttention() {
        this.state.attentionUserToggled = true;
        this.state.attentionExpanded = !this.state.attentionExpanded;
        this.applyAttention();
    },

    navigate(action) {
        if (!action || !action.tab) return;
        const path = action.path || UI.routes?.[action.tab] || '/';
        return UI.switchTab(action.tab, { path });
    },

    /* ===== 四联 KPI ===== */

    renderKpis({ timeseries, usageToday, usageSeries }) {
        const today = timeseries?.today;
        const yesterday = timeseries?.yesterday;
        const sameTime = timeseries?.yesterday_same_time;
        const daily = timeseries?.daily || [];
        const metrics = usageToday?.data?.totals || {};
        const series = usageSeries?.data || [];

        const setText = (id, text, { className = null, title = null } = {}) => {
            const element = document.getElementById(id);
            if (!element) return;
            element.textContent = text;
            element.removeAttribute('data-stale');
            if (className !== null) element.className = className;
            if (title !== null) element.title = title;
        };

        if (!timeseries) this.markStale(['statTodayMessages', 'statAiReplies', 'sparkMessages']);
        if (!usageToday) this.markStale(['dashboardCost', 'dashboardModelHealth']);

        setText('statTodayMessages', today ? UI.formatNumber(today.received) : '—');
        setText('statAiReplies', today ? UI.formatNumber(today.replies) : '—');
        setText('statActiveUsersPill', today ? UI.formatNumber(today.chats) : '—');

        if (!today) {
            setText('statTodayMessagesMeta', '暂不可用', { className: '' });
            setText('statAiRepliesMeta', '暂不可用', { className: '' });
        } else {
            if (sameTime && Number.isFinite(Number(sameTime.received))) {
                const prev = Number(sameTime.received);
                const curr = Number(today.received || 0);
                if (prev > 0) {
                    const pct = Math.round(((curr - prev) / prev) * 100);
                    const sign = pct > 0 ? '+' : '';
                    setText('statTodayMessagesMeta', `较昨同时 ${sign}${pct}%`, {
                        className: pct > 0 ? 'is-up' : pct < 0 ? 'is-down' : '',
                        title: `昨日同时段 ${UI.formatNumber(prev)} 条 · 昨日全天 ${UI.formatNumber(yesterday?.received || 0)} 条`,
                    });
                } else {
                    setText('statTodayMessagesMeta', `昨日全天 ${UI.formatNumber(yesterday?.received || 0)}`, { className: '' });
                }
            } else {
                setText('statTodayMessagesMeta', yesterday ? `昨日全天 ${UI.formatNumber(yesterday.received)}` : '昨日数据暂不可用', { className: '' });
            }

            const rate = today.received ? Math.round((Number(today.replies || 0) / Number(today.received)) * 100) : 0;
            const chats = UI.formatNumber(today.chats || 0);
            setText('statAiRepliesMeta', today.received
                ? `回复率 ${rate}% · ${chats} 聊`
                : `${chats} 个活跃聊`, {
                title: yesterday ? `昨日全天回复 ${UI.formatNumber(yesterday.replies)} 条` : '',
            });
        }

        const apiCosts = metrics.api_costs !== undefined ? metrics.api_costs : metrics.costs;
        const hasApiCost = Object.values(apiCosts || {}).some(v => Number(v) > 0);
        const subCosts = metrics.subscription_costs || {};
        const hasSubCost = Object.values(subCosts).some(v => Number(v) > 0);
        const totalCostFormatted = this.formatCosts(metrics.costs);
        const isFreeOnly = totalCostFormatted === '—'
            && Number(metrics.free_calls || 0) > 0
            && !Number(metrics.unknown_cost_calls || 0);
        const costText = isFreeOnly ? '¥0' : totalCostFormatted;
        const averageCost = this.averageDailyCost(series, 'costs');
        setText('dashboardCost', costText);
        const costMetaParts = [];
        if (averageCost) costMetaParts.push(`7 日均 ${averageCost}`);
        if (hasApiCost && hasSubCost) {
            costMetaParts.push(`含 API ${this.formatCosts(apiCosts)}`);
        } else if (hasSubCost && !hasApiCost) {
            costMetaParts.push('订阅折算');
        } else if (isFreeOnly) {
            costMetaParts.push('免费额度');
        }
        setText('dashboardCostMeta', !usageToday ? '暂不可用'
            : costMetaParts.length ? costMetaParts.join(' · ') : '今日暂无用量');

        // 第 4 格：模型调用健康
        if (!usageToday?.data?.totals) {
            setText('dashboardModelHealth', '—', { className: '' });
            setText('dashboardModelHealthMeta', '暂不可用');
            this.renderHealthBar(0, 0, null);
        } else {
            const calls = Number(metrics.calls || 0);
            const failures = Number(metrics.failures || 0);
            const durationCalls = Number(metrics.duration_calls || 0);
            const avgDuration = durationCalls ? Number(metrics.duration_total || 0) / durationCalls : 0;
            const okRate = calls ? ((calls - failures) / calls) * 100 : null;
            const healthTone = okRate === null ? '' : okRate < 90 ? 'is-danger' : okRate < 98 ? 'is-warning' : 'is-ok';

            setText('dashboardModelHealth', okRate === null ? '—' : `${okRate.toFixed(okRate === 100 ? 0 : 1)}%`, { className: healthTone });
            const metaParts = [`${UI.formatNumber(calls)} 次`];
            if (failures) metaParts.push(`失败 ${UI.formatNumber(failures)}`);
            if (avgDuration) metaParts.push(`均 ${avgDuration.toFixed(1)}s`);
            setText('dashboardModelHealthMeta', metaParts.join(' · '));
            this.renderHealthBar(calls, failures, metrics.tokens);
        }

        const currentDate = String(timeseries?.generated_at || '').slice(0, 10)
            || new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' });
        this.renderSparkline('sparkMessages', daily.map(day => ({
            date: day.date, value: day.received, text: `收到消息 ${UI.formatNumber(day.received)} 条`,
        })), currentDate);
        this.renderSparkline('sparkReplies', daily.map(day => ({
            date: day.date, value: day.replies, text: `Bot发送 ${UI.formatNumber(day.replies)} 条`,
        })), currentDate);
        this.renderSparkline('sparkCost', series.map(day => {
            const totalLabel = Object.entries(day.costs || {}).filter(([, a]) => Number(a) > 0).map(([code, amount]) =>
                `${code} ${UI.formatNumber(amount, { maximumFractionDigits: 8 })}`).join(' + ') || '0';
            const apiLabel = Object.entries(day.api_costs || {}).filter(([, a]) => Number(a) > 0).map(([code, amount]) =>
                `${code} ${UI.formatNumber(amount, { maximumFractionDigits: 8 })}`).join(' + ');
            const subLabel = Object.entries(day.subscription_costs || {}).filter(([, a]) => Number(a) > 0).map(([code, amount]) =>
                `${code} ${UI.formatNumber(amount, { maximumFractionDigits: 8 })}`).join(' + ');
            const extra = [];
            if (apiLabel && subLabel) {
                extra.push(`含 API ${apiLabel}`);
                extra.push(`订阅折算 ${subLabel}`);
            } else if (subLabel && !apiLabel) {
                extra.push('订阅折算');
            }
            return {
                date: day.date,
                value: this.costTotal(day.costs),
                text: `成本 ${totalLabel}${extra.length ? ` · ${extra.join(' · ')}` : ''}`,
            };
        }), currentDate);
    },

    renderHealthBar(calls, failures, tokens) {
        const bar = document.getElementById('dashboardHealthBar');
        const label = document.getElementById('dashboardHealthTokens');
        if (!bar) return;
        const okEl = bar.querySelector('.dashboard-health-ok');
        const failEl = bar.querySelector('.dashboard-health-fail');
        if (okEl && failEl) {
            if (!calls) {
                okEl.style.width = '0%';
                failEl.style.width = '0%';
            } else {
                const failPct = Math.min(100, Math.max(0, (failures / calls) * 100));
                const okPct = Math.max(0, 100 - failPct);
                okEl.style.width = `${okPct}%`;
                failEl.style.width = `${failPct}%`;
            }
        }
        if (label) {
            label.textContent = tokens != null ? `今日 Token ${this.formatTokens(tokens)}` : '今日 Token —';
        }
    },

    renderSparkline(elementId, data, currentDate) {
        const svg = document.getElementById(elementId);
        if (!svg) return;
        const container = svg.closest('.dashboard-spark-chart');
        if (!container) return;
        this.hideSparkTip(elementId);
        const chart = this.state.sparklines[elementId] ||= {};
        Object.assign(chart, { data: data || [], currentDate, index: null, pinned: false });
        this.bindSparkline(elementId, container);
        const series = chart.data.map(day => Math.max(0, Number(day.value) || 0));
        container.tabIndex = series.length ? 0 : -1;
        if (!series.length) {
            svg.innerHTML = '';
            svg.classList.add('is-empty');
            return;
        }
        svg.classList.remove('is-empty');
        const width = 120;
        const height = 32;
        const pad = 3;
        const max = Math.max(...series);
        const avg = series.reduce((sum, v) => sum + v, 0) / series.length;
        const step = series.length > 1 ? (width - pad * 2) / (series.length - 1) : 0;
        const points = series.map((value, index) => {
            const x = pad + index * step;
            const y = height - pad - (max ? (value / max) * (height - pad * 2) : 0);
            return [Math.round(x * 10) / 10, Math.round(y * 10) / 10];
        });
        chart.points = points;
        const line = points.map(point => point.join(',')).join(' ');
        const first = points[0];
        const last = points[points.length - 1];
        const area = `${first[0]},${height - pad} ${line} ${last[0]},${height - pad}`;
        const avgY = Math.round((height - pad - (max ? (avg / max) * (height - pad * 2) : 0)) * 10) / 10;
        svg.innerHTML = `
            ${max ? `<line class="dashboard-spark-avg" x1="${pad}" y1="${avgY}" x2="${width - pad}" y2="${avgY}"></line>` : ''}
            <polygon class="dashboard-spark-area" points="${area}"></polygon>
            <polyline class="dashboard-spark-line" points="${line}"></polyline>
            <circle class="dashboard-spark-dot" cx="${last[0]}" cy="${last[1]}" r="2"></circle>
            <circle class="dashboard-spark-active" cx="${last[0]}" cy="${last[1]}" r="2.5" hidden></circle>
        `;
    },

    bindSparkline(elementId, container) {
        if (container.dataset.readoutBound) return;
        container.dataset.readoutBound = 'true';
        const indexAt = event => {
            const total = this.state.sparklines[elementId]?.data.length || 0;
            const rect = container.getBoundingClientRect();
            if (!total || !rect.width) return null;
            const ratio = ((event.clientX - rect.left) / rect.width * 120 - 3) / 114;
            return Math.max(0, Math.min(total - 1, Math.round(ratio * (total - 1))));
        };
        container.addEventListener('mousemove', event => {
            if (this.state.sparklines[elementId]?.pinned) return;
            const index = indexAt(event);
            if (index !== null) this.showSparkTip(elementId, index);
        });
        container.addEventListener('mouseleave', () => {
            if (!this.state.sparklines[elementId]?.pinned) this.hideSparkTip(elementId);
        });
        container.addEventListener('click', event => {
            const index = indexAt(event);
            if (index === null) return;
            const chart = this.state.sparklines[elementId];
            if (chart.pinned && chart.index === index) this.hideSparkTip(elementId);
            else this.showSparkTip(elementId, index, true);
        });
        container.addEventListener('focus', () => {
            const total = this.state.sparklines[elementId]?.data.length || 0;
            if (total) this.showSparkTip(elementId, total - 1);
        });
        container.addEventListener('blur', () => this.hideSparkTip(elementId));
        container.addEventListener('keydown', event => {
            const chart = this.state.sparklines[elementId];
            const total = chart?.data.length || 0;
            if (!total) return;
            if (event.key === 'Escape') {
                this.hideSparkTip(elementId);
                return;
            }
            let index = chart.index ?? total - 1;
            if (event.key === 'ArrowLeft') index--;
            else if (event.key === 'ArrowRight') index++;
            else if (event.key === 'Home') index = 0;
            else if (event.key === 'End') index = total - 1;
            else return;
            event.preventDefault();
            this.showSparkTip(elementId, Math.max(0, Math.min(total - 1, index)), true);
        });
        document.addEventListener('click', event => {
            if (!container.contains(event.target)) this.hideSparkTip(elementId);
        });
    },

    showSparkTip(elementId, index, pinned = false) {
        const chart = this.state.sparklines[elementId];
        const day = chart?.data[index];
        const svg = document.getElementById(elementId);
        const container = svg?.closest('.dashboard-spark-chart');
        const tip = document.getElementById(`${elementId}Tip`);
        const point = chart?.points?.[index];
        if (!day || !container || !tip || !point) return;
        Object.keys(this.state.sparklines).filter(id => id !== elementId)
            .forEach(id => this.hideSparkTip(id));
        tip.innerHTML = `<strong>${UI.escapeHtml(day.date || '日期未知')}</strong>
            <span>${UI.escapeHtml(day.text)}</span>${day.date === chart.currentDate ? '<span>截至当前</span>' : ''}`;
        tip.hidden = false;
        tip.classList.toggle('is-pinned', !!pinned);
        const half = tip.offsetWidth / 2;
        const center = point[0] / 120 * container.clientWidth;
        tip.style.left = `${Math.max(half, Math.min(center, container.clientWidth - half))}px`;
        const dot = svg.querySelector('.dashboard-spark-active');
        dot.setAttribute('cx', point[0]);
        dot.setAttribute('cy', point[1]);
        dot.removeAttribute('hidden');
        Object.assign(chart, { index, pinned });
    },

    hideSparkTip(elementId) {
        const tip = document.getElementById(`${elementId}Tip`);
        if (tip) tip.hidden = true;
        document.getElementById(elementId)?.querySelector('.dashboard-spark-active')?.setAttribute('hidden', '');
        const chart = this.state.sparklines[elementId];
        if (chart) Object.assign(chart, { index: null, pinned: false });
    },

    formatCosts(costs) {
        const symbols = { USD: '$', CNY: '¥', RMB: '¥', EUR: '€', GBP: '£', JPY: '¥' };
        const entries = Object.entries(costs || {}).filter(([, value]) => Number(value) > 0);
        if (!entries.length) return '—';
        return entries.slice(0, 2).map(([code, value]) => {
            const amount = Number(value);
            const text = amount >= 100 ? amount.toFixed(0) : amount.toFixed(amount >= 1 ? 2 : 3);
            const symbol = symbols[String(code).toUpperCase()];
            return symbol ? `${symbol}${text}` : `${code} ${text}`;
        }).join(' + ');
    },

    costTotal(costs) {
        return Object.values(costs || {}).reduce((sum, value) => sum + (Number(value) || 0), 0);
    },

    averageDailyCost(series, field = 'costs') {
        const totals = {};
        let days = 0;
        (series || []).forEach(day => {
            const source = (day[field] !== undefined ? day[field] : day.costs) || {};
            const present = Object.entries(source).filter(([, value]) => Number(value) > 0);
            if (!present.length) return;
            days += 1;
            present.forEach(([code, value]) => {
                totals[code] = (totals[code] || 0) + Number(value);
            });
        });
        if (!days) return '';
        const [code, total] = Object.entries(totals).sort((a, b) => b[1] - a[1])[0];
        return this.formatCosts({ [code]: total / days });
    },

    formatTokens(value) {
        const tokens = Number(value) || 0;
        if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
        if (tokens >= 1000) return `${(tokens / 1000).toFixed(1)}K`;
        return UI.formatNumber(tokens);
    },

    /* ===== 活动趋势主图（24h / 7d 分组双柱 + Y 轴刻度 + 插件胶囊） ===== */

    setTrendMode(mode) {
        if (!['24h', '7d'].includes(mode) || this.state.trendMode === mode) return;
        this.state.trendMode = mode;
        document.querySelectorAll('#dashboardTrendToggle button').forEach(btn => {
            btn.classList.toggle('is-active', btn.dataset.mode === mode);
        });
        this.hideHourTip();
        if (this.state.timeseries) {
            this.renderTrend(this.state.timeseries);
        }
    },

    renderTrend(timeseries) {
        if (this.state.trendMode === '7d') {
            this.renderDailyTrend(timeseries);
        } else {
            this.renderHourly(timeseries);
        }
    },

    niceScaleMax(rawMax) {
        if (rawMax <= 0) return 4;
        const exp = Math.pow(10, Math.floor(Math.log10(rawMax)));
        const frac = rawMax / exp;
        const niceFrac = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 5 ? 5 : 10;
        const nice = niceFrac * exp;
        return Math.max(2, Math.ceil(nice / 2) * 2);
    },

    renderDailyTrend(timeseries) {
        const container = document.getElementById('dashboardHourlyChart');
        const note = document.getElementById('dashboardTrendNote');
        const capsules = document.getElementById('dashboardPluginCapsules');
        if (!container) return;
        if (note) note.textContent = '按自然日统计（近 7 天）';
        if (capsules) capsules.innerHTML = '';

        const daily = timeseries?.daily || [];
        this.state.hourlyData = daily;
        this.state.hourlyGeneratedAt = timeseries?.generated_at || null;
        this.state.hourlyIndex = null;
        this.state.hourlyPinned = false;

        if (!daily.length) {
            container.dataset.stale = 'true';
            container.innerHTML = '<div class="dashboard-empty">近 7 天的聊天记录暂不可用。</div>';
            const summary = document.getElementById('dashboardHourlySummary');
            if (summary) summary.textContent = '';
            return;
        }

        const rawMax = Math.max(1, ...daily.flatMap(d => [Number(d.received) || 0, Number(d.replies) || 0]));
        const max = this.niceScaleMax(rawMax);
        const half = Math.round(max / 2);

        container.innerHTML = `
            <div class="dashboard-hourly-canvas">
                <div class="dashboard-hourly-yaxis" aria-hidden="true">
                    <span>${UI.formatNumber(max)}</span>
                    <span>${UI.formatNumber(half)}</span>
                    <span>0</span>
                </div>
                <div class="dashboard-hourly-plot">
                    <div class="dashboard-hourly-gridlines" aria-hidden="true"><span></span><span></span><span></span></div>
                    <div class="dashboard-hourly-bars is-daily" id="dashboardHourlyBars">${daily.map((day, index) => {
                        const received = Math.max(0, Number(day.received) || 0);
                        const replies = Math.max(0, Number(day.replies) || 0);
                        const receivedHeight = (received / max) * 100;
                        const repliesHeight = (replies / max) * 100;
                        const label = String(day.date || '').slice(5);
                        return `<div class="dashboard-hour" data-hour-index="${index}">
                            <div class="dashboard-hour-track">
                                <span class="dashboard-hour-bar is-received" style="height:${receivedHeight}%"></span>
                                <span class="dashboard-hour-bar is-replies" style="height:${repliesHeight}%"></span>
                            </div>
                            <small>${UI.escapeHtml(label)}</small>
                        </div>`;
                    }).join('')}</div>
                </div>
            </div>
            <div class="dashboard-hour-tip" id="dashboardHourlyTip" role="status" hidden></div>
        `;
        this.bindHourly();

        const summary = document.getElementById('dashboardHourlySummary');
        if (summary) {
            const total = daily.reduce((s, d) => s + (Number(d.received) || 0), 0);
            const replies = daily.reduce((s, d) => s + (Number(d.replies) || 0), 0);
            const busiest = daily.reduce((best, d) => (Number(d.received) || 0) > (Number(best.received) || 0) ? d : best, daily[0]);
            summary.textContent = total || replies
                ? `7 日收到 ${UI.formatNumber(total)} · Bot发送 ${UI.formatNumber(replies)}${total ? ` · 峰值 ${String(busiest.date || '').slice(5)}` : ''}`
                : '近 7 天没有消息';
        }
        container.removeAttribute('data-stale');
    },

    renderHourly(timeseries) {
        const container = document.getElementById('dashboardHourlyChart');
        const note = document.getElementById('dashboardTrendNote');
        if (!container) return;
        if (note) note.textContent = '按整点统计，含当前小时';

        const hourly = timeseries?.hourly || [];
        const selectedHour = (this.state.hourlyData || [])[this.state.hourlyIndex]?.at;
        const pinned = this.state.hourlyPinned;
        this.state.hourlyData = hourly;
        this.state.hourlyGeneratedAt = timeseries?.generated_at || null;
        this.state.hourlyIndex = null;
        this.state.hourlyPinned = false;

        this.renderPluginCapsules(hourly);

        if (!hourly.length) {
            container.dataset.stale = 'true';
            container.innerHTML = '<div class="dashboard-empty">最近 24 小时的聊天记录暂不可用。</div>';
            const summary = document.getElementById('dashboardHourlySummary');
            if (summary) summary.textContent = '';
            return;
        }

        const rawMax = Math.max(1, ...hourly.flatMap(hour => [Number(hour.received) || 0, Number(hour.replies) || 0]));
        const max = this.niceScaleMax(rawMax);
        const half = Math.round(max / 2);

        container.innerHTML = `
            <div class="dashboard-hourly-canvas">
                <div class="dashboard-hourly-yaxis" aria-hidden="true">
                    <span>${UI.formatNumber(max)}</span>
                    <span>${UI.formatNumber(half)}</span>
                    <span>0</span>
                </div>
                <div class="dashboard-hourly-plot">
                    <div class="dashboard-hourly-gridlines" aria-hidden="true"><span></span><span></span><span></span></div>
                    <div class="dashboard-hourly-bars" id="dashboardHourlyBars">${hourly.map((hour, index) => {
                        const received = Math.max(0, Number(hour.received) || 0);
                        const replies = Math.max(0, Number(hour.replies) || 0);
                        const receivedHeight = (received / max) * 100;
                        const repliesHeight = (replies / max) * 100;
                        const isDayStart = index > 0 && String(hour.at || '').endsWith('T00');
                        const label = index % 3 === 0 ? `${hour.at.slice(11)}:00` : '';
                        return `<div class="dashboard-hour${isDayStart ? ' is-day-start' : ''}" data-hour-index="${index}">
                            <div class="dashboard-hour-track${replies > received ? ' has-more-replies' : ''}">
                                <span class="dashboard-hour-bar is-received" style="height:${receivedHeight}%"></span>
                                <span class="dashboard-hour-bar is-replies" style="height:${repliesHeight}%"></span>
                            </div>
                            <small>${label}</small>
                        </div>`;
                    }).join('')}</div>
                </div>
            </div>
            <div class="dashboard-hour-tip" id="dashboardHourlyTip" role="status" hidden></div>
        `;
        this.bindHourly();

        const summary = document.getElementById('dashboardHourlySummary');
        if (summary) {
            const total = hourly.reduce((sum, hour) => sum + (Number(hour.received) || 0), 0);
            const replies = hourly.reduce((sum, hour) => sum + (Number(hour.replies) || 0), 0);
            const busiest = hourly.reduce(
                (best, hour) => (Number(hour.received) || 0) > (Number(best.received) || 0) ? hour : best,
                hourly[0],
            );
            summary.textContent = total || replies
                ? `收到 ${UI.formatNumber(total)} · Bot发送 ${UI.formatNumber(replies)}${total ? ` · 峰值 ${busiest.at.slice(11)}:00` : ''}`
                : '最近 24 小时没有消息';
        }
        container.removeAttribute('data-stale');
        const selectedIndex = hourly.findIndex(hour => hour.at === selectedHour);
        if (selectedIndex >= 0) this.showHourTip(selectedIndex, { pinned });
    },

    renderPluginCapsules(hourly) {
        const container = document.getElementById('dashboardPluginCapsules');
        if (!container) return;
        const totals = {};
        (hourly || []).forEach(hour => {
            (Array.isArray(hour.plugin_triggers) ? hour.plugin_triggers : []).forEach(plugin => {
                const count = Number(plugin?.count || 0);
                if (!count) return;
                const key = plugin.plugin_id || plugin.name;
                const prev = totals[key] || { name: plugin.name || plugin.plugin_id, count: 0 };
                prev.count += count;
                totals[key] = prev;
            });
        });
        const top = Object.values(totals).sort((a, b) => b.count - a.count).slice(0, 3);
        container.innerHTML = top.length
            ? top.map(item => `<span class="dashboard-plugin-pill" title="近 24h 插件触发次数">${UI.escapeHtml(item.name)} <b>${UI.formatNumber(item.count)}</b></span>`).join('')
            : '';
    },

    bindHourly() {
        const container = document.getElementById('dashboardHourlyChart');
        if (!container || this.state.hourlyBound) return;
        this.state.hourlyBound = true;

        const indexAt = event => {
            const bars = document.getElementById('dashboardHourlyBars');
            const total = (this.state.hourlyData || []).length;
            if (!bars || !total) return null;
            const rect = bars.getBoundingClientRect();
            if (!rect.width) return null;
            const ratio = (event.clientX - rect.left) / rect.width;
            return Math.max(0, Math.min(total - 1, Math.floor(ratio * total)));
        };

        container.addEventListener('mousemove', event => {
            if (event.target.closest('#dashboardHourlyTip')) return;
            if (this.state.hourlyPinned) return;
            const index = indexAt(event);
            if (index !== null && index !== this.state.hourlyIndex) this.showHourTip(index);
        });
        container.addEventListener('mouseleave', () => {
            if (!this.state.hourlyPinned) this.hideHourTip();
        });
        container.addEventListener('click', event => {
            if (event.target.closest('#dashboardHourlyTip')) return;
            const index = indexAt(event);
            if (index === null) return;
            if (this.state.hourlyPinned && index === this.state.hourlyIndex) this.hideHourTip();
            else this.showHourTip(index, { pinned: true });
        });
        container.addEventListener('focus', () => {
            const total = (this.state.hourlyData || []).length;
            if (total) this.showHourTip(this.state.hourlyIndex ?? total - 1);
        });
        container.addEventListener('blur', () => {
            if (!this.state.hourlyPinned) this.hideHourTip();
        });
        container.addEventListener('keydown', event => {
            const total = (this.state.hourlyData || []).length;
            if (!total) return;
            const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
            let index = this.state.hourlyIndex;
            if (step) index = (index === null ? total - 1 : index) + step;
            else if (event.key === 'Home') index = 0;
            else if (event.key === 'End') index = total - 1;
            else return;
            event.preventDefault();
            this.showHourTip(Math.max(0, Math.min(total - 1, index)), { pinned: true });
        });
        document.addEventListener('click', event => {
            if (this.state.hourlyPinned && !container.contains(event.target)) this.hideHourTip();
        });
    },

    showHourTip(index, { pinned = false } = {}) {
        const item = (this.state.hourlyData || [])[index];
        const container = document.getElementById('dashboardHourlyChart');
        const tip = document.getElementById('dashboardHourlyTip');
        const cell = container?.querySelector(`.dashboard-hour[data-hour-index="${index}"]`);
        if (!item || !tip || !cell || !container) return;

        const received = Math.max(0, Number(item.received) || 0);
        const replies = Math.max(0, Number(item.replies) || 0);

        if (this.state.trendMode === '7d' && item.date) {
            tip.innerHTML = `
                <strong>${UI.escapeHtml(item.date)}</strong>
                <dl class="dashboard-hour-details">
                    <dt>收到消息：</dt><dd>${UI.formatNumber(received)}<small>条</small></dd>
                    <dt>Bot发送：</dt><dd>${UI.formatNumber(replies)}<small>条</small></dd>
                    <dt>活跃聊天：</dt><dd>${UI.formatNumber(Number(item.chats) || 0)}<small>个</small></dd>
                </dl>`;
        } else {
            const chatReplies = item.chat_replies != null && Number.isFinite(Number(item.chat_replies))
                ? Math.max(0, Number(item.chat_replies)) : null;
            const start = new Date(`${item.at}:00:00+08:00`);
            const end = new Date(start.getTime() + 60 * 60 * 1000);
            const partial = String(this.state.hourlyGeneratedAt || '').slice(0, 13) === item.at;
            const plugins = (Array.isArray(item.plugin_triggers) ? item.plugin_triggers : [])
                .filter(plugin => Number(plugin.count) > 0)
                .sort((a, b) => Number(b.count) - Number(a.count));
            const pluginReadout = plugins.map(plugin =>
                `<dt>${UI.escapeHtml(plugin.name || plugin.plugin_id)}：</dt><dd>${UI.formatNumber(plugin.count)}<small>次</small></dd>`).join('');
            tip.innerHTML = `
                <strong>${UI.escapeHtml(`${UI.formatShortDateTime(start)} – ${UI.formatShortDateTime(end)}`)}</strong>
                <dl class="dashboard-hour-details">
                    <dt>消息数：</dt><dd>${UI.formatNumber(received)}<small>条</small></dd>
                    <dt>聊天回复：</dt><dd>${chatReplies === null ? '—' : UI.formatNumber(chatReplies)}<small>条</small></dd>
                    ${pluginReadout}
                </dl>
                <small class="dashboard-hour-note">${item.plugin_triggers_available === false ? '插件统计暂不可用' : '插件按处理轮次统计'}${partial ? ' · 截至当前' : ''}</small>`;
        }

        tip.hidden = false;
        tip.classList.toggle('is-pinned', !!pinned);
        const containerRect = container.getBoundingClientRect();
        const cellRect = cell.getBoundingClientRect();
        const half = tip.offsetWidth / 2 + 4;
        const center = (cellRect.left - containerRect.left + cellRect.width / 2) / UI.layoutScale;
        tip.style.left = `${Math.min(Math.max(center, half), container.clientWidth - half)}px`;
        container.querySelectorAll('.dashboard-hour.is-active')
            .forEach(node => node.classList.remove('is-active'));
        cell.classList.add('is-active');
        this.state.hourlyIndex = index;
        this.state.hourlyPinned = !!pinned;
    },

    hideHourTip() {
        const tip = document.getElementById('dashboardHourlyTip');
        if (tip) {
            tip.hidden = true;
            tip.classList.remove('is-pinned');
            tip.removeAttribute('style');
        }
        document.querySelectorAll('#dashboardHourlyChart .dashboard-hour.is-active')
            .forEach(node => node.classList.remove('is-active'));
        this.state.hourlyIndex = null;
        this.state.hourlyPinned = false;
    },

    /* ===== 模型消耗 Top 5（次数优先） ===== */

    renderUsageSummary(usageToday) {
        const container = document.getElementById('dashboardUsageSummary');
        if (!container) return;
        const metrics = usageToday?.data?.totals;
        if (!metrics) {
            container.dataset.stale = 'true';
            container.innerHTML = '<div class="dashboard-empty">用量统计暂不可用。</div>';
            return;
        }

        let breakdown = Array.isArray(usageToday?.data?.model_breakdown)
            ? usageToday.data.model_breakdown
            : [];
        if (!breakdown.length && metrics.models) {
            breakdown = Object.entries(metrics.models)
                .sort((a, b) => Number(b[1]) - Number(a[1]))
                .map(([model, calls]) => ({
                    model,
                    calls: Number(calls) || 0,
                    failures: 0,
                    tokens: null,
                    duration_avg: null,
                    costs: {},
                }));
        }

        const top = breakdown.slice(0, 5);
        if (!top.length) {
            container.innerHTML = '<div class="dashboard-empty">今日暂无模型调用。</div>';
            container.removeAttribute('data-stale');
            return;
        }

        const totalCalls = breakdown.reduce((sum, item) => sum + (Number(item.calls) || 0), 0) || Number(metrics.calls || 0);
        const maxCalls = Math.max(1, ...top.map(item => Number(item.calls) || 0));

        container.innerHTML = `<ul class="dashboard-ranked-list">${top.map(item => {
            const calls = Number(item.calls) || 0;
            const failures = Number(item.failures) || 0;
            const share = totalCalls ? Math.round((calls / totalCalls) * 100) : 0;
            const widthPct = Math.max(4, Math.round((calls / maxCalls) * 100));
            const totalCostText = this.formatCosts(item.costs);
            const hasApiItem = Object.values(item.api_costs || {}).some(v => Number(v) > 0);
            const hasSubItem = Object.values(item.subscription_costs || {}).some(v => Number(v) > 0);
            const costText = totalCostText !== '—' && !hasApiItem && hasSubItem
                ? `折算 ${totalCostText}`
                : totalCostText;
            const metaParts = [`占比 ${share}%`];
            if (costText !== '—') metaParts.push(costText);
            if (item.tokens != null && item.tokens > 0) metaParts.push(this.formatTokens(item.tokens));
            if (item.duration_avg != null) metaParts.push(`${Number(item.duration_avg).toFixed(1)}s`);
            const failTag = failures ? ` <span class="is-error">· 失败 ${UI.formatNumber(failures)}</span>` : '';
            const title = `${item.model} · ${UI.formatNumber(calls)} 次调用${costText !== '—' ? ` · ${costText}` : ''}`;

            return `<li class="dashboard-ranked-row dashboard-model-row" title="${UI.escapeHtml(title)}">
                <div class="dashboard-ranked-top">
                    <span class="dashboard-ranked-name is-mono">${UI.escapeHtml(item.model)}</span>
                    <span class="dashboard-ranked-nums">${UI.formatNumber(calls)}<small>次</small></span>
                </div>
                <div class="dashboard-ranked-sub">
                    <div class="dashboard-bar-track" aria-hidden="true">
                        <span class="dashboard-bar-fill is-primary" style="width:${widthPct}%"></span>
                    </div>
                    <span class="dashboard-ranked-meta">${metaParts.map(p => UI.escapeHtml(p)).join(' · ')}${failTag}</span>
                </div>
            </li>`;
        }).join('')}</ul>`;
        container.removeAttribute('data-stale');
    },

    /* ===== 今日活跃聊天 ===== */

    renderTopChats(timeseries) {
        const container = document.getElementById('dashboardTopChats');
        if (!container) return;
        const chats = timeseries?.top_chats || [];
        if (!timeseries) {
            container.dataset.stale = 'true';
            container.innerHTML = '<div class="dashboard-empty">聊天活动暂不可用。</div>';
            return;
        }
        if (!chats.length) {
            container.innerHTML = '<div class="dashboard-empty">今天还没有聊天活动。</div>';
            container.removeAttribute('data-stale');
            return;
        }

        const maxReceived = Math.max(1, ...chats.map(chat => Number(chat.received) || 0));
        container.innerHTML = `<ul class="dashboard-ranked-list">${chats.map((chat, idx) => {
            const received = Number(chat.received) || 0;
            const replies = Number(chat.replies) || 0;
            const recvPct = Math.max(4, Math.round((received / maxReceived) * 100));
            const replyPct = Math.min(recvPct, Math.round((replies / maxReceived) * 100));
            const lastText = chat.last_at ? this.formatLiveAge(chat.last_at) : '今日活跃';
            const title = `${chat.chat_name || '未知聊天'} · 收到 ${UI.formatNumber(received)} · Bot发送 ${UI.formatNumber(replies)} · 点击前往聊天管理`;

            return `<li class="dashboard-ranked-row is-clickable" tabindex="0" role="button"
                data-chat-index="${idx}"
                title="${UI.escapeHtml(title)}">
                <div class="dashboard-ranked-top">
                    <span class="dashboard-rank-idx">${idx + 1}</span>
                    <span class="dashboard-ranked-name">${UI.escapeHtml(chat.chat_name || '未知聊天')}</span>
                    <span class="dashboard-ranked-nums">${UI.formatNumber(received)}<small>/ ${UI.formatNumber(replies)}</small></span>
                </div>
                <div class="dashboard-ranked-sub">
                    <div class="dashboard-bar-track" aria-hidden="true">
                        <span class="dashboard-bar-fill" style="width:${recvPct}%"></span>
                        ${replyPct ? `<span class="dashboard-bar-overlay" style="width:${replyPct}%"></span>` : ''}
                    </div>
                    <span class="dashboard-ranked-meta">${UI.escapeHtml(lastText)}</span>
                </div>
            </li>`;
        }).join('')}</ul>`;
        for (const row of container.querySelectorAll('[data-chat-index]')) {
            const { chat_name } = chats[Number(row.dataset.chatIndex)];
            const open = () => UI.switchTab('users', { chatName: chat_name });
            row.addEventListener('click', open);
            row.addEventListener('keydown', event => {
                if (!['Enter', ' '].includes(event.key)) return;
                event.preventDefault();
                open();
            });
        }
        container.removeAttribute('data-stale');
    },

    /* ===== 事件时间线（日期分组 + 异常计数） ===== */

    eventsVisible() {
        return !!this.state.pulseTimer && !document.hidden && !document.getElementById('dashboard')?.classList.contains('d-none');
    },

    refreshEvents({ quiet = true } = {}) {
        if (!this.eventsVisible()) return Promise.resolve();
        if (this.state.eventsInFlight) return quiet ? this.state.eventsInFlight.catch(() => {}) : this.state.eventsInFlight;
        clearTimeout(this.state.eventsTimer);
        const controller = new AbortController();
        this.state.eventsController = controller;
        this.state.lastEventsAt = Date.now();
        const request = API.dashboard.getEvents(40, { signal: controller.signal }).then(payload => {
            if (controller.signal.aborted) return;
            if (!Array.isArray(payload?.items)) throw new Error('事件数据暂不可用');
            this.renderTimeline(payload);
        }).catch(error => {
            if (controller.signal.aborted) return;
            const status = document.getElementById('dashboardTimelineStatus');
            if (status) status.textContent = '同步失败 · 等待重试';
            if (!this.state.lastEventsSignature) {
                document.getElementById('dashboardTimeline').innerHTML = '<div class="dashboard-empty">事件暂不可用</div>';
            }
            throw error;
        }).finally(() => {
            if (this.state.eventsController !== controller) return;
            this.state.eventsInFlight = null;
            this.state.eventsController = null;
            if (this.eventsVisible()) {
                this.state.eventsTimer = setTimeout(() => this.refreshEvents(), this.state.activeItems.length ? 5000 : 15000);
            }
        });
        this.state.eventsInFlight = request;
        return quiet ? request.catch(() => {}) : request;
    },

    renderTimeline(payload) {
        const band = document.getElementById('dashboardLiveBand');
        if (!band) return;
        const active = payload.active_items || [];
        // Old payloads lack IDs. Keep their rows usable while the backend is upgraded.
        const history = payload.items.map((item, i) => item.id ? item : { ...item, id: `${item.kind}:${item.at}:${i}` });
        document.getElementById('dashboardTimelineStatus').textContent = active.length ? '' : '当前空闲 · 实时监控中';
        const day = new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' });
        const signature = JSON.stringify([active, history, day]);
        if (signature === this.state.lastEventsSignature) return;
        this.state.lastEventsSignature = signature;
        this.state.activeItems = active;
        this.state.timelineItems = history;
        this.bindTimeline(band);
        this.updateTimelineView();
    },

    bindTimeline(band) {
        if (band.dataset.bound) return;
        band.dataset.bound = 'true';
        const timeline = document.getElementById('dashboardTimeline');
        let hideScrollbar;
        timeline.addEventListener('scroll', () => {
            timeline.classList.add('is-scrolling');
            clearTimeout(hideScrollbar);
            hideScrollbar = setTimeout(() => timeline.classList.remove('is-scrolling'), 250);
        }, { passive: true });

        const drawer = document.getElementById('dashboardTaskLog');
        const actions = event => {
            const button = event.target.closest('button[data-command]');
            if (!button || button.disabled) return;
            const {command, key} = button.dataset;
            if (command === 'filter') {
                this.state.timelineFilter = key;
                this.updateTimelineView();
            } else if (command === 'select') {
                this.state.selectedTimelineKey = key;
                if (this.inspectorMedia.matches && !drawer.open) drawer.showModal();
                this.updateTimelineView();
            } else if (command === 'close') {
                drawer.close();
            } else {
                const item = this.state.selectedEntry?.rows[0];
                if (!item || this.state.selectedTimelineKey !== key) return;
                if (command === 'module') {
                    if (drawer.open) drawer.close();
                    this.navigate(item.action);
                } else if (command === 'confirm-cancel') {
                    this.cancelTask(item);
                } else if (command === 'cancel' || command === 'keep') {
                    this.state.confirmCancelKey = command === 'cancel' ? key : null;
                    this.renderInspector();
                    document.querySelector(command === 'cancel' ? '#dashboardInspector [data-command="keep"]'
                        : '#dashboardInspector [data-command="cancel"]')?.focus({preventScroll: true});
                }
            }
        };
        band.addEventListener('click', actions);
        drawer.addEventListener('click', event => {
            if (event.target === drawer && event.clientX < drawer.getBoundingClientRect().left) drawer.close();
            else actions(event);
        });
        drawer.addEventListener('close', () => {
            this.state.confirmCancelKey = null;
            this.renderInspector();
            this.syncInspectorLog();
            if (this.inspectorMedia.matches && this.eventsVisible()) {
                band.querySelector('[data-command="select"][aria-pressed="true"]')?.focus({preventScroll: true});
            }
        });
        this.inspectorMedia = window.matchMedia('(max-width: 1199.98px)');
        const place = () => {
            const narrow = this.inspectorMedia.matches;
            const host = narrow ? drawer : document.getElementById('dashboardInspectorSlot');
            host.append(document.getElementById('dashboardInspector'));
            if (!narrow && drawer.open) drawer.close();
            this.syncInspectorLog();
        };
        this.inspectorMedia.addEventListener('change', place);
        place();
    },

    replaceList(id, html) {
        const el = document.getElementById(id);
        if (el.dashboardMarkup === html) return;
        el.dashboardMarkup = html;
        const scroll = el.scrollTop;
        const focus = el.contains(document.activeElement) ? document.activeElement.dataset : null;
        el.innerHTML = html;
        if (focus?.command) {
            const match = [...el.querySelectorAll('button')].find(b => b.dataset.command === focus.command && b.dataset.key === focus.key);
            match?.focus({ preventScroll: true });
        }
        el.scrollTop = scroll;
    },

    elapsedText(seconds) {
        const s = Math.max(0, Math.floor(seconds));
        const hours = Math.floor(s / 3600);
        if (hours) return `${hours}h ${Math.floor(s % 3600 / 60)}m ${s % 60}s`;
        return s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
    },

    tickLiveTasks() {
        document.querySelectorAll('[data-live-elapsed]').forEach(el => {
            const start = el.dataset.epoch ? Number(el.dataset.epoch) * 1000 : Date.parse(el.dataset.startedAt.replace(' ', 'T'));
            if (Number.isFinite(start)) el.textContent = this.elapsedText((Date.now() - start) / 1000);
        });
    },

    timelineButton(command, key, label, options = '') {
        return `<button type="button" class="dashboard-text-action" data-command="${command}" data-key="${UI.escapeHtml(key)}" ${options}>${UI.escapeHtml(label)}</button>`;
    },

    renderTimelineFilters() {
        const issues = this.state.timelineItems.filter(item => ['error','warning'].includes(item.level)).length;
        const chips = [['all','全部'], ['issues','异常'], ['task','任务'], ['ai','AI'], ['judge','判决'], ['system','系统']];
        this.replaceList('dashboardTimelineFilters', chips.map(([key, label]) => {
            const selected = key === this.state.timelineFilter;
            return `<button type="button" class="dashboard-filter${selected ? ' is-active' : ''}" data-command="filter"
                data-key="${key}" aria-pressed="${selected}">${label}${key === 'issues' && issues ? `<span class="dashboard-filter-badge">${issues}</span>` : ''}</button>`;
        }).join(''));
    },

    formatTimelineDayLabel(day) {
        const localDay = stamp => new Date(stamp).toLocaleDateString('en-CA', { timeZone: 'Asia/Shanghai' });
        if (day === localDay(Date.now())) return '今天';
        if (day === localDay(Date.now() - 86400000)) return '昨天';
        return day.slice(5);
    },

    isNoiseSkip(item) {
        if (['error', 'warning'].includes(item.level)) return false;
        if (item.kind === 'judge') return item.meta?.should_reply === false || item.title === '判决：跳过一次回复';
        return item.status === 'skipped' && item.level === 'info' && ['assistant', 'engine', 'codex'].includes(item.source);
    },

    eventGroups() {
        const groups = [];
        const filter = this.state.timelineFilter;
        for (const item of this.state.timelineItems) {
            const category = { llm: 'ai', codex: 'ai', plugin: 'system' }[item.kind] || item.kind;
            const visible = filter === 'issues' ? ['error', 'warning'].includes(item.level) : filter === 'all' || filter === category;
            if (!visible) continue;
            const day = String(item.at || '').slice(0, 10);
            const skip = this.isNoiseSkip(item);
            const last = groups.at(-1);
            if (skip && last?.skip && day === last.day) {
                last.rows.push(item);
                last.key = `group:${item.id}`;
            } else {
                groups.push({key: item.id, rows: [item], day, skip});
            }
        }
        return groups;
    },

    updateTimelineView() {
        const groups = this.eventGroups();
        const active = this.state.activeItems.map(item => ({key: item.id, rows: [item]}));
        const entries = [...active, ...groups];
        const previous = this.state.selectedEntry;
        const key = this.state.selectedTimelineKey;
        let selected = entries.find(entry => entry.key === key);
        if (!selected && previous) {
            // Retain an inspected task even if its terminal row is now inside a skip group.
            const containing = groups.find(g => g.rows.some(row => row.id === key));
            if (containing) selected = {key, rows: [containing.rows.find(row => row.id === key)]};
            else if (previous.rows.length > 1) {
                const oldIds = new Set(previous.rows.map(row => row.id));
                selected = groups.find(g => g.rows.some(row => oldIds.has(row.id)));
            }
        }
        selected ||= entries[0] || null;
        const changed = previous?.key !== selected?.key;
        const drawer = document.getElementById('dashboardTaskLog');
        if (!selected && drawer.open) drawer.close();
        this.state.selectedTimelineKey = selected?.key || null;
        this.state.selectedEntry = selected;
        if (changed || !selected?.rows[0].can_cancel) this.state.confirmCancelKey = null;
        document.getElementById('dashboardActivePanel').hidden = !active.length;
        document.getElementById('dashboardActiveCount').textContent = active.length;
        this.replaceList('dashboardActiveTasks', active.map(entry => this.eventRow(entry, true)).join(''));
        this.renderTimelineFilters();
        this.renderTimelineItems(groups);
        if (changed) {
            this.stopLogPolling();
            this.state.renderedLogs = [];
            document.getElementById('dashboardInspectorBody').replaceChildren();
            document.getElementById('dashboardInspectorBody').scrollTop = 0;
            document.getElementById('dashboardInspectorMeta').scrollTop = 0;
        }
        this.renderInspector();
        this.syncInspectorLog();
        this.tickLiveTasks();
    },

    sourceLabel(item) {
        return {assistant: '微信助手', scheduled: '定时任务', engine: 'AI 引擎', codex: 'Codex',
            operation: '后台操作', judge: '判决', audit: '审计', llm: '模型调用', plugin: '插件', system: '系统'}[item.source || item.kind] || '事件';
    },

    statusLabel(item) {
        const status = {queued: '排队中', preparing: '准备中', running: '进行中', background: '后台执行中',
            network_wait: '等待网络', delivering: '交付中', cancelling: '正在取消', waiting_child: '等待子任务',
            completed: '已完成', skipped: '已跳过', cancelled: '已取消', failed: '失败', timeout: '超时',
            interrupted: '已中断', blocked: '执行受阻', role_blocked: '角色受限', missed: '错过执行时间',
            delivery_failed: '交付失败', delivery_blocked: '交付受阻', no_change: '无变化', success: '成功'};
        return status[item.status] || ({error: '异常', warning: '警告', success: '成功'}[item.level]) || '';
    },

    eventSummary(item) {
        const detail = item.meta?.reason || item.detail || '';
        return [item.title, this.statusLabel(item), '已跳过'].includes(detail) ? '' : detail;
    },

    elapsedNode(item) {
        return `<time data-live-elapsed data-started-at="${UI.escapeHtml(item.started_at)}" data-epoch="${UI.escapeHtml(item.started_epoch)}" title="已运行时间">—</time>`;
    },

    eventRow(entry, active = false) {
        const e = UI.escapeHtml;
        const {rows, key} = entry;
        const item = rows[0];
        const group = rows.length > 1;
        const selected = this.state.selectedTimelineKey === key || rows.some(row => row.id === this.state.selectedTimelineKey);
        const time = (item.at || '').slice(11, 16);
        const chats = [...new Set(rows.map(row => row.chat_name).filter(Boolean))];
        const title = group ? `已跳过 ${rows.length} 次触发` : item.title;
        const chat = `${chats[0] || ''}${chats.length > 1 ? ' 等' : ''}`;
        const hasProgress = active && item.progress != null && Number.isFinite(Number(item.progress));
        const progress = hasProgress ? Math.max(0, Math.min(100, Number(item.progress))) : null;
        const summary = group ? `${(rows.at(-1).at || '').slice(11, 16)}–${time}` :
            active ? [item.stage, hasProgress ? `${progress}%` : ''].filter(Boolean).join(' · ') : this.eventSummary(item);
        const engine = group ? '' : [item.engine, item.model].filter(Boolean).join(' · ');
        const duration = !group && item.duration_seconds != null ? this.elapsedText(item.duration_seconds) : '';
        const level = ['success','warning','error'].includes(item.level) ? item.level : 'info';
        return `<button type="button" class="dashboard-event-row${active ? ' is-live' : ''}${group ? ' is-group' : ''}"
                data-command="select" data-key="${e(key)}" aria-pressed="${selected}">
            <time class="dashboard-row-time">${e(time)}</time>
            <span class="dashboard-event-point is-${active ? (item.status === 'queued' ? 'queued' : 'live') : level}"></span>
            <span class="dashboard-row-subject"><strong title="${e(title)}">${e(title)}</strong>${chat ? `<small class="dashboard-row-chat" title="${e(chat)}">${e(chat)}</small>` : ''}</span>
            <span class="dashboard-row-summary" title="${e(summary)}">${e(summary)}${hasProgress ? `<progress aria-label="执行进度" value="${progress}" max="100"></progress>` : ''}</span>
            ${engine ? `<span class="dashboard-row-engine" title="${e(engine)}">${e(engine)}</span>` : ''}
            <span class="dashboard-row-duration">${active ? this.elapsedNode(item) : e(duration)}</span>
        </button>`;
    },

    renderTimelineItems(groups) {
        let day;
        const chunks = [];
        for (const entry of groups) {
            if (day !== entry.day) {
                day = entry.day;
                chunks.push(`<li class="dashboard-timeline-group">${UI.escapeHtml(this.formatTimelineDayLabel(day))}</li>`);
            }
            chunks.push(`<li class="dashboard-timeline-item">${this.eventRow(entry)}</li>`);
        }
        this.replaceList('dashboardTimeline', chunks.length ? `<ul class="dashboard-timeline-list">${chunks.join('')}</ul>` :
            `<div class="dashboard-empty">${this.state.timelineFilter === 'issues' ? '近期没有异常事件' : '暂无相关事件'}</div>`);
    },

    selectedTask() {
        const entry = this.state.selectedEntry;
        if (entry?.rows.length !== 1) return null;
        const item = entry.rows[0];
        return ['assistant','scheduled','engine','codex','operation'].includes(item.source) ? item : null;
    },

    inspectorFields(item) {
        const e = UI.escapeHtml;
        const fields = [
            [item.started_at ? '开始时间' : '事件时间', item.started_at || item.at], ['耗时', item.duration_seconds != null ? this.elapsedText(item.duration_seconds) : ''],
            ['引擎 / 模型', [item.engine, item.model].filter(Boolean).join(' · ')], ['当前阶段', item.active ? item.stage : ''],
            ['进度', item.progress != null ? `${item.progress}%` : ''],
        ];
        const labels = {task_id: '任务 ID', execution_run_id: '引擎运行 ID', scheduled_run_id: '调度运行 ID',
            assistant_task_id: '助手任务 ID', native_request_id: 'Codex 请求 ID', operation_id: '操作 ID', total_tokens: 'Token 用量',
            cancel_requested: '已请求取消', current_item_type: '执行类型', progress_event: '进度事件', current_item_summary: '执行摘要',
            thread_id: '线程 ID', turn_id: '轮次 ID', owner: '归属', trace_id: '追踪 ID', should_reply: '参与回复', role_name: '角色'};
        for (const [key, title] of Object.entries(labels)) {
            const value = item.meta?.[key];
            if (key === 'cancel_requested' && !value || key === 'current_item_summary' && value === item.stage) continue;
            fields.push([title, typeof value === 'boolean' ? (value ? '是' : '否') : value]);
        }
        return `<dl>${fields.filter(([,v]) => v != null && v !== '').map(([k,v]) =>
            `<div><dt>${e(k)}</dt><dd>${e(v)}</dd></div>`).join('')}</dl>`;
    },

    renderInspector() {
        const entry = this.state.selectedEntry;
        const inspector = document.getElementById('dashboardInspector');
        inspector.classList.toggle('is-empty', !entry);
        if (!entry) return;
        const e = UI.escapeHtml;
        const {rows, key} = entry;
        const item = rows[0];
        const group = rows.length > 1;
        const task = this.selectedTask();
        const pending = this.state.pendingCancels.has(key);
        const confirm = this.state.confirmCancelKey === key;
        const status = group ? '' : this.statusLabel(item);
        const tone = ['success','warning','error','running'].includes(item.level) ? item.level : 'info';
        const heading = group ? `已跳过 ${rows.length} 次触发` : item.title;
        const actions = [];
        if (!group && item.action?.tab) actions.push(this.timelineButton('module', key, item.action.label || '打开模块'));
        if (!group && item.active && (item.can_cancel || pending || item.meta?.cancel_requested)) {
            actions.push(this.timelineButton('cancel', key, pending ? '处理中…' : item.meta?.cancel_requested ? '已请求取消' : '取消',
                pending || !item.can_cancel || confirm ? 'disabled' : ''));
        }
        this.replaceList('dashboardInspectorHeading', `<div class="dashboard-inspector-title"><h6>${e(heading)}</h6>
            ${status ? `<span class="dashboard-state-badge is-${tone}">${e(status)}</span>` : ''}</div>
            <div class="dashboard-inspector-context">${!group && item.chat_name ? `<span>${e(item.chat_name)}</span>` : ''}
            ${actions.length ? `<div class="dashboard-inspector-actions">${actions.join('')}</div>` : ''}</div>
            ${confirm ? `<div class="dashboard-cancel-prompt" role="group" aria-label="确认取消任务"><span>取消本次执行？</span>
            ${this.timelineButton('keep', key, '继续执行')}${this.timelineButton('confirm-cancel', key, '确认取消')}</div>` : ''}`);
        const detail = this.eventSummary(item);
        this.replaceList('dashboardInspectorMeta', group ? '' : this.inspectorFields(item)
            + (task && detail ? `<p>${e(detail)}</p>` : ''));
        document.getElementById('dashboardInspectorCaption').textContent = task ? '执行日志' : group ? '跳过明细'
            : item.kind === 'judge' ? '判决依据' : item.source === 'audit' ? '变更摘要' : '事件详情';
        if (task) return;
        document.getElementById('dashboardLogState').textContent = '';
        const body = document.getElementById('dashboardInspectorBody');
        const scroll = body.scrollTop;
        body.innerHTML = group ? rows.map(row => `<article class="dashboard-skip-entry"><header>
            <time>${e((row.at || '').slice(11,19))}</time><b>${e(this.sourceLabel(row))}</b><span>${e(row.chat_name)}</span></header>
            ${this.eventSummary(row) ? `<p>${e(this.eventSummary(row))}</p>` : ''}${row.meta?.role_name ? `<small>角色 · ${e(row.meta.role_name)}</small>` : ''}</article>`).join('')
            : `<p class="dashboard-inspector-description">${e(detail || item.detail || item.title)}</p>`;
        body.scrollTop = scroll;
    },

    async cancelTask(item) {
        if (this.state.confirmCancelKey !== item.id || this.state.pendingCancels.has(item.id)) return;
        this.state.confirmCancelKey = null;
        if (!this.state.activeItems.some(row => row.id === item.id && row.can_cancel)) return;
        this.state.pendingCancels.add(item.id);
        this.renderInspector();
        try {
            const routedJob = item.source === 'codex' && item.meta?.execution_run_id;
            await API.dashboard.cancelTask(routedJob ? 'engine' : item.source, routedJob || item.id.slice(item.source.length + 1));
            UI.showToast('已提交取消请求', 'success');
        } catch (error) {
            UI.showToast(error.message || '取消请求未成功', 'danger');
        } finally {
            await this.state.eventsInFlight?.catch(() => {});
            await this.refreshEvents();
            this.state.pendingCancels.delete(item.id);
            this.renderInspector();
        }
    },

    stopLogPolling() {
        clearTimeout(this.state.logTimer);
        this.state.logController?.abort();
        this.state.logController = null;
        this.state.logTarget = null;
    },

    syncInspectorLog() {
        const item = this.selectedTask();
        const visible = this.eventsVisible() && (!this.inspectorMedia.matches || document.getElementById('dashboardTaskLog').open);
        if (!item || !visible) {
            this.stopLogPolling();
            return;
        }
        const sources = [[item.source, item.id.slice(item.source.length + 1)]];
        if (item.source !== 'engine' && item.meta?.execution_run_id) sources.push(['engine', item.meta.execution_run_id]);
        if (item.source !== 'codex' && item.meta?.native_request_id) sources.push(['codex', item.meta.native_request_id]);
        const target = JSON.stringify([sources, item.status, !!item.active, item.active ? null : item.at]);
        if (this.state.logTarget === target) return;
        this.stopLogPolling();
        this.state.logTarget = target;
        const cached = this.state.terminalLogs.get(item.id);
        const signal = document.getElementById('dashboardLogState');
        if (!item.active && cached?.target === target) {
            this.renderLogEntries(cached.events);
            signal.textContent = '本次执行已结束';
            return;
        }
        signal.textContent = '正在读取…';
        this.refreshTaskLog(item, sources, target);
    },

    renderLogEntries(entries) {
        const previous = this.state.renderedLogs;
        const box = document.getElementById('dashboardInspectorBody');
        const append = previous.length > 0 && previous.length <= entries.length &&
            previous.every((row, i) => row.at === entries[i].at && row.text === entries[i].text && row.detail === entries[i].detail);
        if (append && previous.length === entries.length) return;
        const scroll = box.scrollTop;
        const follow = scroll + box.clientHeight >= box.scrollHeight - 12;
        const e = UI.escapeHtml;
        const html = (append ? entries.slice(previous.length) : entries).map(row =>
            `<div class="dashboard-log-row"><time title="${e(row.at)}">${e((row.at || '').slice(11,19))}</time>
            <div><strong>${e(row.text)}</strong>${row.detail ? `<p>${e(row.detail)}</p>` : ''}</div></div>`).join('');
        if (append) box.insertAdjacentHTML('beforeend', html);
        else box.innerHTML = html || '<div class="dashboard-empty">暂无执行日志</div>';
        this.state.renderedLogs = entries;
        box.scrollTop = follow ? box.scrollHeight : scroll;
    },

    async refreshTaskLog(item, sources, target) {
        const controller = new AbortController();
        this.state.logController = controller;
        const results = await Promise.allSettled(sources.map(([source, id]) =>
            API.dashboard.taskLog(source, id, {signal: controller.signal})));
        if (controller.signal.aborted || this.state.logTarget !== target) return;
        this.state.logController = null;
        const failed = results.some(result => result.status === 'rejected');
        const entries = results.flatMap(result => result.value?.events || []).sort((a,b) => String(a.at).localeCompare(String(b.at)));
        if (entries.length || !failed) this.renderLogEntries(entries);
        const signal = document.getElementById('dashboardLogState');
        // The owner can finish just before its final engine attempt settles.
        // Cache only a settled snapshot of every linked log.
        const activeStatuses = ['queued','starting','preparing','running','background','network_wait','delivering','cancelling','waiting_child'];
        if (item.active || results.some(result => activeStatuses.includes(result.value?.status))) {
            signal.textContent = failed ? '部分日志暂不可用 · 等待重试' : '每 3 秒同步';
            this.state.logTimer = setTimeout(() => this.refreshTaskLog(item, sources, target), 3000);
        } else {
            signal.textContent = failed ? '部分日志暂不可用' : '本次执行已结束';
            if (!failed) {
                const cache = this.state.terminalLogs;
                cache.set(item.id, {target, events: entries});
                if (cache.size > 80) cache.delete(cache.keys().next().value);
            }
        }
    },


    /* ===== AI 引擎与 Codex 配额（右栏独立卡片） ===== */

    localizeCodexQuotaMessage(message) {
        const text = String(message || '');
        const exactLabels = {
            'Codex runtime did not return account rate limits': 'Codex 运行时未返回账户限额',
            'Latest rollout file does not contain rate_limits yet': '最新 rollout 文件尚未包含 rate_limits',
            'Read from latest Codex rollout rate_limits': '已从最新 Codex rollout 文件读取 rate_limits',
            'Live refresh failed; showing last successful live usage': '实时刷新失败，正在显示最近一次成功获取的实时用量',
            'Live refresh failed; showing cached rollout data': '实时刷新失败，正在显示缓存的 rollout 数据',
            'Failed to fetch': '网络请求失败',
        };
        if (exactLabels[text]) return exactLabels[text];
        if (text.startsWith('No rollout files found under ')) {
            return `未在以下目录找到 rollout 文件：${text.slice('No rollout files found under '.length)}`;
        }
        if (text.startsWith('Failed to read rollout file: ')) {
            return `读取 rollout 文件失败：${text.slice('Failed to read rollout file: '.length)}`;
        }
        return text;
    },

    renderCodexStatus(data) {
        const container = document.getElementById('codexStatusOutput');
        if (!container) return;

        const incomingTime = Date.parse(data?.updated_at || '') || 0;
        const savedTime = Date.parse(this.state.lastCodexStatus?.updated_at || '') || 0;
        const newerUsageForSameContext = data?.context_key
            && data.context_key === this.state.lastCodexStatus?.context_key
            && data?.quota_supported && data?.quota_available
            && (Date.parse(data.rate_limit_updated_at || '') || 0)
                > (Date.parse(this.state.lastCodexStatus?.rate_limit_updated_at || '') || 0);
        if (incomingTime && savedTime > incomingTime) {
            if (!newerUsageForSameContext) return;
            data = { ...data, updated_at: this.state.lastCodexStatus.updated_at };
        }
        this.state.lastCodexStatus = data;

        const configured = !!data?.profile_available;
        const quotaSupported = !!data?.quota_supported;
        const quotaAvailable = quotaSupported && !!data?.quota_available;
        const snapshot = !!data?.served_from_snapshot;
        const statusClass = !configured || data?.status === 'error' ? 'is-danger'
            : data?.status === 'warning' ? 'is-warning'
            : snapshot || !quotaAvailable ? 'is-muted' : 'is-ok';
        const statusText = data?.status === 'error' ? '状态暂不可用'
            : !configured ? (data?.profile_id ? '配置待检查' : '未配置')
            : !quotaSupported ? (data?.status === 'warning' ? '配置待检查' : '已配置 · 额度未接入')
            : data?.status === 'warning' ? '额度暂不可用'
            : quotaAvailable ? (snapshot ? '快照数据' : '实时额度') : '额度待刷新';
        const updatedAt = data?.rate_limit_updated_at ? UI.formatShortDateTime(data.rate_limit_updated_at) : '';
        container.title = updatedAt ? `额度读取于 ${updatedAt}` : '尚无额度读取时间';
        container.tabIndex = 0;
        container.setAttribute('aria-label', container.title);
        const quotaMessage = this.localizeCodexQuotaMessage(data?.quota_message || '配置状态暂不可用。');
        const bothLimits = data?.rate_limits?.primary && data?.rate_limits?.secondary;
        const primaryLimit = quotaAvailable ? this.renderCodexLimit(data?.rate_limits?.primary, bothLimits ? '主要限额' : '账户限额', snapshot) : '';
        const secondaryLimit = quotaAvailable ? this.renderCodexLimit(data?.rate_limits?.secondary, bothLimits ? '次要限额' : '', snapshot) : '';

        const limits = primaryLimit || secondaryLimit;
        const abnormal = data?.status === 'error' || data?.status === 'warning';
        container.innerHTML = `
            ${limits ? `<div class="dashboard-codex-limits">${primaryLimit}${secondaryLimit}</div>` : ''}
            <div class="dashboard-codex-foot">
                <span class="dashboard-inline-state ${statusClass}" title="${UI.escapeHtml(quotaMessage)}">${UI.escapeHtml(statusText)}</span>
                ${updatedAt ? `<span>读取于 ${UI.escapeHtml(updatedAt)}</span>` : ''}
            </div>
        `;
        container.removeAttribute('data-stale');
    },

    renderCodexLimit(limit, label, snapshot = false) {
        if (!limit || typeof limit.used_percent !== 'number') return '';

        const used = Math.max(0, Math.min(100, limit.used_percent));
        const rawRemaining = typeof limit.remaining_percent === 'number' ? limit.remaining_percent : 100 - used;
        const remaining = Math.max(0, Math.min(100, rawRemaining));
        const tone = remaining <= 10 ? 'is-danger' : remaining <= 30 ? 'is-warning' : 'is-ok';
        const resetTime = limit.resets_at ? new Date(limit.resets_at * 1000) : null;
        const resetText = resetTime && !Number.isNaN(resetTime.getTime()) && resetTime.getTime() > Date.now()
            ? `${UI.formatShortDateTime(resetTime)} 重置` : '';
        const pctText = `${remaining.toFixed(remaining % 1 === 0 ? 0 : 1)}%`;

        return `
            <article class="dashboard-codex-limit ${tone}">
                <div class="dashboard-codex-limit-head">
                    <span class="dashboard-codex-limit-label">
                        <span>${UI.escapeHtml(label || '限额')}</span>
                        <strong>${pctText}</strong>
                        <small>${snapshot ? '上次读取剩余' : '剩余'}</small>
                    </span>
                    <span class="dashboard-codex-reset">${resetText ? UI.escapeHtml(resetText) : ''}</span>
                </div>
                <div class="dashboard-codex-bar" aria-hidden="true">
                    <span style="width:${remaining}%"></span>
                </div>
            </article>
        `;
    },

    async refreshCodexUsage() {
        const button = document.getElementById('refreshCodexUsageBtn');
        const container = document.getElementById('codexStatusOutput');
        try {
            if (button) {
                button.disabled = true;
                button.innerHTML = '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span>';
            }
            if (container) {
                container.innerHTML = `
                    <div class="dashboard-empty">
                        <span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>正在刷新 Codex 用量…
                    </div>
                `;
            }
            const data = await API.dashboard.refreshCodexStatus();
            this.renderCodexStatus(data);
        } catch (error) {
            console.error('Failed to refresh Codex usage:', error);
            this.renderCodexStatus({
                status: 'error',
                logged_in: false,
                quota_available: false,
                quota_message: error.message || '刷新 Codex 用量失败',
                updated_at: new Date().toISOString(),
            });
        } finally {
            if (button) {
                button.disabled = false;
                button.innerHTML = '<i class="bi bi-arrow-clockwise" aria-hidden="true"></i>';
            }
        }
    },
};
