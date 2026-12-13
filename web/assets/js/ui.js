/**
 * UI Module
 * Handles DOM manipulation and rendering
 */

const UI = {
    sidebarStorageKey: 'mabobot.sidebarCollapsed',
    themeStorageKey: 'mabobot.colorTheme',
    routes: {
        dashboard: '/',
        codex: '/ai-center',
        terminal: '/terminal',
        users: '/chats',
        roles: '/assistant',
        schedules: '/scheduled-tasks',
        plugins: '/plugins',
        llm: '/ai',
        media: '/ai/capabilities',
        usage: '/usage',
        logs: '/operations/logs',
        settings: '/system'
    },
    routeAliases: {
        '/codex': 'codex',
        '/dashboard': 'dashboard',
        '/codex/profiles': 'codex',
        '/codex/runs': 'codex',
        '/users': 'users',
        '/roles': 'roles',
        '/automations': 'plugins',
        '/llm': 'llm',
        '/logs': 'logs',
        '/settings': 'settings',
        '/system/providers': 'settings',
        '/system/integrations': 'settings',
        '/system/notifications': 'settings',
        '/system/runtime': 'settings',
        '/system/developer': 'settings',
        '/system/operations': 'settings',
        '/system/tools': 'settings',
        '/system/data': 'settings',
        '/system/backups': 'settings',
        '/system/storage': 'settings',
        '/system/info': 'settings',
        '/assistant/roles': 'roles',
        '/assistant/chats': 'users',
        '/assistant/judges': 'roles',
        '/ai/usage': 'usage',
        '/ai/sessions': 'codex',
        '/ai/calls': 'usage',
        '/plugins/routes': 'plugins',
        '/operations': 'logs'
    },

    // Icons mapping
    icons: {
        cpu: 'bi-cpu',
        disk: 'bi-hdd',
        time: 'bi-clock',
        check: 'bi-check-circle-fill',
        error: 'bi-x-circle-fill',
        plugin: 'bi-puzzle',
        user: 'bi-person'
    },

    // Initialize UI components
    init() {
        ConsoleNav.init();
        this.setupTheme();

        // Mobile Sidebar
        const toggleBtn = document.querySelector('.mobile-toggle');
        const overlay = document.querySelector('.mobile-overlay');
        const sidebar = document.getElementById('sidebarNavigation');
        const mobileCloseBtn = document.getElementById('sidebarMobileClose');
        const collapseBtn = document.getElementById('sidebarCollapseToggle');
        if (toggleBtn) {
            toggleBtn.addEventListener('click', () => {
                UI.toggleSidebar(!sidebar?.classList.contains('show'));
            });
        }
        if (overlay) {
            overlay.addEventListener('click', () => UI.toggleSidebar(false));
        }
        mobileCloseBtn?.addEventListener('click', () => UI.toggleSidebar(false));
        sidebar?.addEventListener('keydown', event => UI.handleMobileSidebarKeydown(event));
        const mobileSheetHandle = sidebar?.querySelector('.sidebar-brand');
        mobileSheetHandle?.addEventListener('touchstart', event => {
            const touch = event.changedTouches[0];
            UI.mobileNavTouchStart = touch ? { x: touch.clientX, y: touch.clientY } : null;
        }, { passive: true });
        mobileSheetHandle?.addEventListener('touchend', event => {
            const start = UI.mobileNavTouchStart;
            const touch = event.changedTouches[0];
            UI.mobileNavTouchStart = null;
            if (!start || !touch) return;
            const deltaX = touch.clientX - start.x;
            const deltaY = touch.clientY - start.y;
            if (deltaY > 64 && deltaY > Math.abs(deltaX) * 1.2) UI.toggleSidebar(false);
        }, { passive: true });
        this.syncMobileNavigationMode();
        window.addEventListener('resize', this.debounce(() => this.syncMobileNavigationMode(), 120));
        if (collapseBtn) {
            collapseBtn.addEventListener('click', () => UI.toggleDesktopSidebar());

            const compact = window.matchMedia('(min-width: 768px) and (max-width: 1050px)');
            const restoreSidebar = () => {
                let pref = null;
                try { pref = localStorage.getItem(this.sidebarStorageKey); }
                catch (error) { console.warn('Could not restore sidebar state:', error); }
                this.toggleDesktopSidebar(pref === null ? compact.matches : pref === 'true', false);
            };
            restoreSidebar();
            compact.addEventListener('change', restoreSidebar);
        }

        document.addEventListener('click', event => {
            const link = event.target.closest('a[data-tab], a[data-route]');
            if (!link || !ConsoleNav.plainClick(event)) return;
            event.preventDefault();
            const path = link.dataset.tab ? ConsoleNav.sidebarTarget(link) : link.getAttribute('href');
            this.switchTab(link.dataset.tab || this.getInitialTab(link.pathname), { path });
        });
        window.addEventListener('popstate', () => this.switchTab(this.getInitialTab(), { history: false }));
        window.addEventListener('beforeunload', event => {
            if (!this.pendingChanges()) return;
            event.preventDefault();
            event.returnValue = true;
        });

        // Initialize Tooltips if Bootstrap is available
        if (typeof bootstrap !== 'undefined' && bootstrap.Tooltip) {
            const tooltipTriggerList = [].slice.call(document.querySelectorAll('[data-bs-toggle="tooltip"]'));
            tooltipTriggerList.map(function (tooltipTriggerEl) {
                return new bootstrap.Tooltip(tooltipTriggerEl);
            });
        }
    },

    getSystemTheme() {
        return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    },

    getSavedTheme() {
        try {
            const value = localStorage.getItem(this.themeStorageKey);
            return ['light', 'dark'].includes(value) ? value : null;
        } catch (e) {
            console.warn('Could not restore color theme:', e);
            return null;
        }
    },

    applyTheme(theme, persist = false) {
        const nextTheme = theme === 'dark' ? 'dark' : 'light';
        document.documentElement.dataset.theme = nextTheme;
        document.documentElement.setAttribute('data-bs-theme', nextTheme);
        document.querySelector('meta[name="theme-color"]')
            ?.setAttribute('content', getComputedStyle(document.documentElement).getPropertyValue('--bg-body').trim());

        if (persist) {
            try {
                localStorage.setItem(this.themeStorageKey, nextTheme);
            } catch (e) {
                console.warn('Could not save color theme:', e);
            }
        }

        const button = document.getElementById('themeToggle');
        if (!button) return;
        const isDark = nextTheme === 'dark';
        const actionLabel = isDark ? '切换到亮色模式' : '切换到暗色模式';
        button.setAttribute('aria-label', actionLabel);
        button.setAttribute('aria-pressed', String(isDark));
        button.title = actionLabel;
        const icon = button.querySelector('i');
        if (icon) icon.className = `bi ${isDark ? 'bi-sun' : 'bi-moon-stars'}`;
        const label = button.querySelector('[data-theme-label]');
        if (label) label.textContent = isDark ? '亮色' : '暗色';
    },

    setupTheme() {
        this.applyTheme(this.getSavedTheme() || this.getSystemTheme());
        document.getElementById('themeToggle')?.addEventListener('click', () => {
            const currentTheme = document.documentElement.dataset.theme || 'light';
            this.applyTheme(currentTheme === 'dark' ? 'light' : 'dark', true);
        });

        window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', event => {
            if (!this.getSavedTheme()) this.applyTheme(event.matches ? 'dark' : 'light');
        });
    },

    // 移动端阈值必须和 style.css 的 767.98px 断点保持一致，不要在别处再写死宽度。
    isMobileViewport() {
        return window.matchMedia('(max-width: 767.98px)').matches;
    },

    // Client rects and pointer events are scaled, CSS positions and scroll offsets are not.
    get layoutScale() {
        const root = document.documentElement;
        return root.currentCSSZoom || parseFloat(getComputedStyle(root).zoom) || 1;
    },

    placeFloatingElement(element, left, top) {
        const scale = this.layoutScale;
        element.style.left = `${Math.round(left / scale)}px`;
        element.style.top = `${Math.round(top / scale)}px`;
    },

    scrollIntoView(element, options = {}) {
        element?.scrollIntoView({
            block: 'start',
            ...options,
            behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
        });
    },

    escapeHtml(text) {
        // 全站唯一的转义实现：其他模块一律委托到这里，不要各写一份。
        // 正则链而不是 DOM 版：无节点分配，且在属性（双引号/单引号）上下文同样安全。
        return String(text ?? '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    },

    /* ===== 时间与数字格式化（全站唯一实现，各模块不要另写） ===== */

    // 绝对时间：zh-CN、24 小时制、固定 Asia/Shanghai —— 换部署机器显示保持一致。
    formatDateTime(value, options = {}) {
        if (value === null || value === undefined || value === '') return '';
        const date = value instanceof Date ? value : new Date(value);
        if (Number.isNaN(date.getTime())) return String(value);
        return date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false, ...options });
    },

    // 只显示时刻（用于"更新于 14:03"这类地方）。
    formatTimeOfDay(value, options = {}) {
        if (value === null || value === undefined || value === '') return '';
        const date = value instanceof Date ? value : new Date(value);
        if (Number.isNaN(date.getTime())) return String(value);
        return date.toLocaleTimeString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false, ...options });
    },

    // 紧凑时间：MM-DD HH:mm（列表、额度重置等空间有限的位置）。
    formatShortDateTime(value) {
        return this.formatDateTime(value, { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
    },

    // 相对时间：刚刚 / 12 分钟前 / 3 小时前 / 2 天前（超过 7 天回落为日期）。
    formatRelativeTime(value, { fallback = '—' } = {}) {
        if (value === null || value === undefined || value === '') return fallback;
        const date = value instanceof Date ? value : new Date(value);
        if (Number.isNaN(date.getTime())) return fallback;
        const seconds = Math.round((Date.now() - date.getTime()) / 1000);
        if (seconds < 0) return this.formatShortDateTime(date);
        if (seconds < 60) return '刚刚';
        if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
        if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
        if (seconds < 7 * 86400) return `${Math.floor(seconds / 86400)} 天前`;
        return this.formatShortDateTime(date);
    },

    // 计数/用量：千分位；非数字回落到 fallback（默认 '—'），不再渲染出 NaN。
    formatNumber(value, { fallback = '—', ...options } = {}) {
        const number = Number(value);
        if (!Number.isFinite(number)) return fallback;
        return number.toLocaleString('zh-CN', options);
    },

    // 金额：固定两位小数，可带币种；空值回落到 fallback。
    formatMoney(value, currency = '', fallback = '—') {
        if (value === null || value === undefined || value === '') return fallback;
        const number = Number(value);
        if (!Number.isFinite(number)) return fallback;
        const text = number.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        return currency ? `${currency} ${text}` : text;
    },

    debounce(fn, delay = 300) {
        let timer = null;
        return (...args) => {
            clearTimeout(timer);
            timer = setTimeout(() => fn(...args), delay);
        };
    },

    toggleSidebar(show, options = {}) {
        const sidebar = document.getElementById('sidebarNavigation');
        const overlay = document.querySelector('.mobile-overlay');
        const toggleBtn = document.querySelector('.mobile-toggle');
        if (!sidebar || !overlay) return;
        const isMobile = this.isMobileViewport();
        const wasOpen = sidebar.classList.contains('show');
        const shouldShow = Boolean(show) && isMobile;
        if (shouldShow && !wasOpen) {
            this.mobileNavReturnFocus = document.activeElement instanceof HTMLElement
                ? document.activeElement
                : toggleBtn;
        }
        sidebar.classList.toggle('show', shouldShow);
        overlay.classList.toggle('show', shouldShow);
        document.body.classList.toggle('mobile-nav-open', shouldShow);
        sidebar.inert = isMobile && !shouldShow;
        if (isMobile) sidebar.setAttribute('aria-hidden', shouldShow ? 'false' : 'true');
        else sidebar.removeAttribute('aria-hidden');
        if (toggleBtn) {
            const actionLabel = shouldShow ? '关闭主导航' : '打开主导航';
            toggleBtn.setAttribute('aria-expanded', String(shouldShow));
            toggleBtn.setAttribute('aria-label', actionLabel);
            toggleBtn.title = actionLabel;
            toggleBtn.querySelector('[data-mobile-nav-label]')?.replaceChildren(document.createTextNode(actionLabel));
        }
        if (shouldShow) {
            window.requestAnimationFrame(() => {
                const activeLink = sidebar.querySelector('.nav-link.active');
                (activeLink || document.getElementById('sidebarMobileClose'))?.focus({ preventScroll: true });
            });
        } else if (wasOpen && options.restoreFocus !== false) {
            const returnFocus = this.mobileNavReturnFocus?.isConnected
                ? this.mobileNavReturnFocus
                : toggleBtn;
            window.requestAnimationFrame(() => returnFocus?.focus({ preventScroll: true }));
        }
    },

    syncMobileNavigationMode() {
        const sidebar = document.getElementById('sidebarNavigation');
        const overlay = document.querySelector('.mobile-overlay');
        const toggleBtn = document.querySelector('.mobile-toggle');
        if (!sidebar || !overlay) return;
        const updateTrigger = expanded => {
            if (!toggleBtn) return;
            const actionLabel = expanded ? '关闭主导航' : '打开主导航';
            toggleBtn.setAttribute('aria-expanded', String(expanded));
            toggleBtn.setAttribute('aria-label', actionLabel);
            toggleBtn.title = actionLabel;
            toggleBtn.querySelector('[data-mobile-nav-label]')?.replaceChildren(document.createTextNode(actionLabel));
        };
        const isMobile = this.isMobileViewport();
        if (!isMobile) {
            sidebar.classList.remove('show');
            overlay.classList.remove('show');
            document.body.classList.remove('mobile-nav-open');
            sidebar.inert = false;
            sidebar.removeAttribute('aria-hidden');
            updateTrigger(false);
            return;
        }
        const open = sidebar.classList.contains('show');
        sidebar.inert = !open;
        sidebar.setAttribute('aria-hidden', open ? 'false' : 'true');
        overlay.classList.toggle('show', open);
        document.body.classList.toggle('mobile-nav-open', open);
        updateTrigger(open);
    },

    handleMobileSidebarKeydown(event) {
        const sidebar = document.getElementById('sidebarNavigation');
        if (!sidebar?.classList.contains('show') || !this.isMobileViewport()) return;
        if (event.key === 'Escape') {
            event.preventDefault();
            this.toggleSidebar(false);
            return;
        }
        if (event.key !== 'Tab') return;
        const focusable = [...sidebar.querySelectorAll('a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])')]
            .filter(element => !element.hidden && element.getClientRects().length);
        if (!focusable.length) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
        }
    },

    toggleDesktopSidebar(collapsed, persist = true) {
        const sidebar = document.querySelector('.sidebar');
        const toggleBtn = document.getElementById('sidebarCollapseToggle');
        if (!sidebar || !toggleBtn) return;

        const shouldCollapse = typeof collapsed === 'boolean'
            ? collapsed
            : !sidebar.classList.contains('is-collapsed');
        sidebar.classList.toggle('is-collapsed', shouldCollapse);

        const actionLabel = shouldCollapse ? '展开侧边栏' : '折叠侧边栏';
        toggleBtn.setAttribute('aria-label', actionLabel);
        toggleBtn.setAttribute('aria-expanded', String(!shouldCollapse));
        toggleBtn.title = actionLabel;

        document.querySelectorAll('.sidebar .nav-link[data-tab]').forEach(link => {
            const label = link.querySelector('span')?.textContent?.trim();
            if (!label) return;
            link.setAttribute('aria-label', label + (link.hasAttribute('data-draft') ? '，有未保存的更改' : ''));
            if (shouldCollapse) {
                link.title = label;
            } else {
                link.removeAttribute('title');
            }
        });

        if (persist) {
            try {
                localStorage.setItem(this.sidebarStorageKey, String(shouldCollapse));
            } catch (e) {
                console.warn('Could not save sidebar state:', e);
            }
        }
    },

    normalizePath(pathname) {
        if (!pathname || pathname === '/index.html') return '/';
        const normalized = pathname.replace(/\/+$/, '');
        return normalized || '/';
    },

    getInitialTab(path = window.location.pathname) {
        const pathname = this.normalizePath(path);
        const direct = Object.entries(this.routes).find(([, path]) => path === pathname);
        if (direct) return direct[0];
        return ConsoleNav.sections.find(row => row[4] === pathname)?.[0] || this.routeAliases[pathname] || 'dashboard';
    },

    pendingChanges() {
        return Boolean(this.isChatPolicyDirty() || App.automationOrderDirty
            || document.querySelector('.sidebar [data-draft]')
            || RoutePrompts.active?.items.some(item => item.draft !== item.content)
            || document.getElementById('configModal')?._dirtyChecker?.());
    },

    async switchTab(tabId, options = {}) {
        if (!Object.hasOwn(this.routes, tabId)) tabId = 'dashboard';
        const target = options.history === false ? location.pathname + location.search + location.hash
            : options.path || this.routes[tabId];
        const url = new URL(target, location.origin);
        const routing = this.normalizePath(url.pathname) === '/plugins/routes';
        if (App.currentTab === 'plugins' && App.automationOrderDirty && !routing) {
            if (!await App.confirmDiscardAutomationDraft()) {
                if (options.history === false) history.pushState({ tab: 'plugins' }, '', '/plugins/routes');
                return false;
            }
            App.clearAutomationDraft();
        }
        this.closeCapabilityPopovers({ restoreFocus: false });
        const changed = App.currentTab !== tabId;
        document.body.classList.toggle('logs-page-active', tabId === 'logs');
        if (changed) {
            document.querySelector('.main-content').scrollTop = 0;
            if (this.isMobileViewport()) window.scrollTo({ top: 0, left: 0, behavior: 'auto' });
        }
        for (const link of document.querySelectorAll('.sidebar [data-tab]')) {
            const active = link.dataset.tab === tabId;
            link.classList.toggle('active', active);
            if (active) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
        }
        if (options.history !== false && url.href !== location.href) {
            history.pushState({ tab: tabId }, '', target);
        }
        for (const page of document.querySelectorAll('.main-content > .workspace-page')) {
            page.classList.toggle('d-none', page.id !== tabId);
        }
        if (this.isMobileViewport()) this.toggleSidebar(false);
        ConsoleNav.heading(tabId);
        this.renderCodexUpdateNotice();
        if (tabId === 'codex') ConsoleNav.selectSection(ConsoleNav.sectionFor('codex'), false);
        if (tabId === 'plugins') App.automationView = routing ? 'routes' : 'library';
        if (tabId === 'users') {
            this.chatPolicyActivePane = url.hash.slice(1) || 'assistant';
            if (options.chatName) App._pendingSelectUser = { chatName: options.chatName };
        }
        const request = this.navigationRequest = (this.navigationRequest || 0) + 1;
        await App.loadTab(tabId);
        if (request !== this.navigationRequest) return false;
        if (tabId === 'users') this.switchChatPolicyPane(this.chatPolicyActivePane);
        return true;
    },

    renderCodexUpdateNotice(upgrade) {
        if (upgrade && typeof upgrade === 'object') this.codexUpgradeStatus = upgrade;
        const notice = document.getElementById('codexUpdateNotice');
        if (!notice) return;
        const status = this.codexUpgradeStatus || {};
        const inCodex = document.getElementById('codex')?.classList.contains('d-none') === false;
        notice.hidden = !inCodex || !(status.update_available || status.operation_running);
        const label = status.operation_running ? 'Codex 更新中' : 'Codex 更新可用';
        if (notice.textContent !== label) notice.textContent = label;
        notice.setAttribute('aria-label', `${label}，打开工具与更新`);
    },

    openCodexUpdates(event) {
        if (event && (event.defaultPrevented || event.ctrlKey || event.metaKey
            || event.shiftKey || event.altKey || event.button > 0)) return;
        event?.preventDefault();
        Dashboard.navigate({ tab: 'settings', path: '/system/tools#codex' });
    },

    showLoading(elementId) {
        const el = document.getElementById(elementId);
        if (el) {
            el.innerHTML = `
                <div class="loading-wrapper">
                    <div class="spinner-custom"></div>
                    <p>正在加载数据…</p>
                </div>
            `;
        }
    },

    showLoadingOverlay(message) {
        let overlay = document.querySelector('.mobile-overlay');
        // Create full screen overlay if it's just the sidebar one or doesn't exist
        // or just reuse a new specific one

        // Remove existing if any (to avoid duplicates/conflicts)
        const old = document.getElementById('system-loading-overlay');
        if (old) old.remove();

        const div = document.createElement('div');
        div.id = 'system-loading-overlay';
        div.style.position = 'fixed';
        div.style.inset = '0';
        div.style.backgroundColor = 'rgba(var(--ink-rgb), 0.85)';
        div.style.zIndex = '9999';
        div.style.display = 'flex';
        div.style.flexDirection = 'column';
        div.style.alignItems = 'center';
        div.style.justifyContent = 'center';
        div.style.color = 'var(--text-on-dark)';
        div.style.backdropFilter = 'blur(5px)';

        div.innerHTML = `
            <div class="spinner-border text-light mb-4" style="width: 3rem; height: 3rem;" role="status"></div>
            <h4 class="fw-light">${this.escapeHtml(message || '正在加载…')}</h4>
            <div class="small text-white-50 mt-2">页面会自动重新加载。</div>
        `;

        document.body.appendChild(div);
    },

    showRestartOverlay(title = '系统重启中', statusMessage = '正在重启服务…') {
        const old = document.getElementById('system-restart-overlay');
        if (old) old.remove();

        const div = document.createElement('div');
        div.id = 'system-restart-overlay';
        div.style.cssText = `
            position:fixed; inset:0;
            background:rgba(var(--ink-rgb),0.96); z-index:10000;
            display:flex; flex-direction:column; align-items:center; justify-content:center;
            color:var(--text-on-dark); backdrop-filter:blur(8px); font-family:inherit;
        `;

        div.innerHTML = `
            <style>
                @keyframes rx-spin { to { transform: rotate(360deg); } }
                @keyframes rx-pulse { 0%,100%{opacity:.3} 50%{opacity:1} }
                @keyframes rx-dot { 0%,80%,100%{transform:scale(0);opacity:0} 40%{transform:scale(1);opacity:1} }
                .rx-ring {
                    width:80px; height:80px; border-radius:50%;
                    border:3px solid rgba(var(--primary-rgb),0.2);
                    border-top-color:var(--primary);
                    animation: rx-spin 1s linear infinite;
                    margin-bottom:32px;
                }
                .rx-dots span {
                    display:inline-block; width:8px; height:8px; border-radius:50%;
                    background:var(--primary); margin:0 4px;
                }
                .rx-dots span:nth-child(1){animation:rx-dot 1.4s ease-in-out 0s infinite}
                .rx-dots span:nth-child(2){animation:rx-dot 1.4s ease-in-out .2s infinite}
                .rx-dots span:nth-child(3){animation:rx-dot 1.4s ease-in-out .4s infinite}
                .rx-status { animation: rx-pulse 2s ease-in-out infinite; }
            </style>
            <div class="rx-ring"></div>
            <h4 style="font-weight:300;letter-spacing:.05em;margin-bottom:8px;">${this.escapeHtml(title)}</h4>
            <div class="rx-status u-text-15" style="color:var(--text-muted-on-dark); margin-bottom:24px" id="rx-status-text">${this.escapeHtml(statusMessage)}</div>
            <div class="rx-dots"><span></span><span></span><span></span></div>
            <div class="u-text-13">
                已等待 <span id="rx-elapsed">0</span> 秒 &nbsp;·&nbsp; 连接恢复后将自动刷新
            </div>
        `;

        document.body.appendChild(div);

        // Elapsed timer
        let elapsed = 0;
        this._rxTimer = setInterval(() => {
            elapsed++;
            const el = document.getElementById('rx-elapsed');
            if (el) el.textContent = elapsed;
        }, 1000);

        // Status messages cycle
        const statuses = [
            statusMessage,
            '等待服务恢复…',
            '正在重新连接…',
            '即将完成，请稍候…',
        ];
        let si = 0;
        this._rxStatusTimer = setInterval(() => {
            si = (si + 1) % statuses.length;
            const el = document.getElementById('rx-status-text');
            if (el) el.textContent = statuses[si];
        }, 4000);
    },

    hideRestartOverlay() {
        const div = document.getElementById('system-restart-overlay');
        if (div) div.remove();
        if (this._rxTimer) { clearInterval(this._rxTimer); this._rxTimer = null; }
        if (this._rxStatusTimer) { clearInterval(this._rxStatusTimer); this._rxStatusTimer = null; }
    },

    showError(message, type = 'toast') {
        if (type === 'toast') {
            this.showToast(message, 'danger');
        } else {
            const container = document.querySelector('main');
            const alert = document.createElement('div');
            alert.className = 'alert alert-danger alert-dismissible fade show mb-4';
            alert.innerHTML = `
                <strong>错误：</strong>${this.escapeHtml(message)}
                <button type="button" class="btn-close" data-bs-dismiss="alert"></button>
            `;
            container.prepend(alert);
        }
    },

    showSuccess(message) {
        this.showToast(message, 'success');
    },

    showInfo(message) {
        this.showToast(message, 'info');
    },

    showToast(message, variant = 'secondary', delay = 3500) {
        if (typeof bootstrap === 'undefined' || !bootstrap.Toast) {
            console.log(`[${variant}] ${message}`);
            return;
        }

        let container = document.getElementById('toastContainer');
        if (!container) {
            container = document.createElement('div');
            container.id = 'toastContainer';
            container.className = 'toast-container position-fixed';
            document.body.appendChild(container);
        }

        const iconMap = {
            success: 'bi-check-circle',
            danger: 'bi-exclamation-triangle',
            warning: 'bi-exclamation-circle',
            info: 'bi-info-circle',
            secondary: 'bi-bell'
        };
        const toastEl = document.createElement('div');
        toastEl.className = 'toast';
        const error = variant === 'danger';
        toastEl.setAttribute('role', error ? 'alert' : 'status');
        toastEl.setAttribute('aria-atomic', 'true');
        toastEl.innerHTML = `
            <div class="toast-body">
                <i class="bi ${iconMap[variant] || iconMap.secondary} text-${variant}" aria-hidden="true"></i>
                <span>${this.escapeHtml(message)}</span>
                <button type="button" class="btn-close" data-bs-dismiss="toast" aria-label="关闭提示"></button>
            </div>`;
        container.appendChild(toastEl);
        const toast = new bootstrap.Toast(toastEl, { delay: error ? Math.max(delay, 6500) : delay });
        toastEl.addEventListener('hidden.bs.toast', () => {
            toast.dispose();
            toastEl.remove();
        }, { once: true });
        toast.show();
    },

    confirm(message, options = {}) {
        // 顺序展示，避免第二次请求移除现有模态框、遗留未完成的 Promise。
        const pending = (this.confirmQueue || Promise.resolve()).then(() => this.showConfirm(message, options));
        this.confirmQueue = pending.catch(() => false);
        return pending;
    },

    showConfirm(message, options = {}) {
        if (typeof bootstrap === 'undefined' || !bootstrap.Modal) {
            return Promise.resolve(window.confirm(message));
        }

        const trigger = document.activeElement;
        const confirmText = options.confirmText || '继续';
        const cancelText = options.cancelText || '取消';
        const title = options.title || '请确认';
        const requestedVariant = options.variant || 'primary';
        const variant = ['primary', 'danger', 'warning', 'success', 'secondary'].includes(requestedVariant)
            ? requestedVariant
            : 'primary';

        const modalEl = document.createElement('div');
        modalEl.className = 'modal fade';
        modalEl.id = 'uiConfirmModal';
        modalEl.tabIndex = -1;
        modalEl.setAttribute('aria-labelledby', 'uiConfirmTitle');
        modalEl.setAttribute('aria-describedby', 'uiConfirmMessage');
        modalEl.innerHTML = `
            <div class="modal-dialog modal-dialog-centered">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title" id="uiConfirmTitle">${this.escapeHtml(title)}</h5>
                        <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="关闭"></button>
                    </div>
                    <div class="modal-body">
                        <div id="uiConfirmMessage" style="white-space:pre-wrap;">${this.escapeHtml(message)}</div>
                    </div>
                    <div class="modal-footer">
                        <button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">${this.escapeHtml(cancelText)}</button>
                        <button type="button" class="btn btn-${variant}" id="uiConfirmAccept">${this.escapeHtml(confirmText)}</button>
                    </div>
                </div>
            </div>
        `;
        document.body.appendChild(modalEl);

        return new Promise(resolve => {
            let accepted = false;
            const modal = new bootstrap.Modal(modalEl);
            modalEl.addEventListener('shown.bs.modal', () => {
                modalEl.querySelector('.modal-footer [data-bs-dismiss="modal"]').focus();
            }, { once: true });
            modalEl.querySelector('#uiConfirmAccept').addEventListener('click', () => {
                accepted = true;
                if (modal._isTransitioning) {
                    modalEl.addEventListener('shown.bs.modal', () => modal.hide(), { once: true });
                } else {
                    modal.hide();
                }
            });
            modalEl.addEventListener('hidden.bs.modal', () => {
                modal.dispose();
                modalEl.remove();
                if (trigger?.isConnected) trigger.focus({ preventScroll: true });
                resolve(accepted);
            }, { once: true });
            modal.show();
        });
    },

    // Components Renderers
    renderDashboard(status, components, stats, wxStatus, wxInfo) {
        // 0. Render Bot Status (WeChat)
        const botStatusEl = document.getElementById('dashboardWechatStatus');
        if (botStatusEl && wxStatus) {
            const isConnected = wxStatus.status === 'connected';
            const info = wxInfo || {};

            // Try to resolve user info keys
            const name = info.display_name || info.name || info.nickname || info.nickName || info.self_nickname || 'WeChat Bot';
            const avatar = info.bm || info.avatar || info.headImgUrl || info.mediumHeadImgUrl || '';
            const id = info.id || info.wxid || info.username || '';
            const safeAvatar = this.escapeHtml(avatar);

            const statusBadge = isConnected ?
                '<span class="badge bg-success-subtle text-success rounded-pill"><i class="bi bi-circle-fill me-1 status-dot"></i>在线</span>' :
                '<span class="badge bg-danger-subtle text-danger rounded-pill"><i class="bi bi-circle-fill me-1 status-dot"></i>离线</span>';

            botStatusEl.innerHTML = `
                <div class="mb-3">
                    ${avatar ?
                    `<img src="${safeAvatar}" class="rounded-circle shadow-sm border border-2 border-white" style="width: 80px; height: 80px; object-fit: cover;" alt="WeChat 头像">` :
                    `<div class="rounded-circle bg-light d-inline-flex align-items-center justify-content-center shadow-sm" style="width: 80px; height: 80px;"><i class="bi bi-robot fs-1 text-secondary"></i></div>`
                }
                </div>
                <h5 class="fw-bold mb-1">${isConnected ? this.escapeHtml(name) : 'WeChat 客户端'}</h5>
                ${isConnected && id ? `<div class="text-muted small font-monospace mb-2">${this.escapeHtml(id)}</div>` : ''}
                <div class="mt-2">${statusBadge}</div>
            `;
        }

        // 1. Render Compact System Status
        const statusList = document.getElementById('systemStatusList');
        if (statusList && status && status.system) {
            const cpu = Math.max(0, Math.min(100, Number(status.system.cpu?.usage_percent || 0)));
            const mem = Math.max(0, Math.min(100, Number(status.system.memory?.percent || 0)));
            const disk = Math.max(0, Math.min(100, Number(status.system.disk?.percent || 0)));
            const uptime = Math.max(0, Number(status.system.uptime || 0) / 3600).toFixed(1);

            statusList.innerHTML = `
                <div class="mb-4">
                    <div class="d-flex justify-content-between mb-1">
                        <span class="small fw-bold text-muted">CPU</span>
                        <span class="small text-primary">${cpu.toFixed(1)}%</span>
                    </div>
                    <div class="progress" style="height: 6px;">
                        <div class="progress-bar bg-primary" style="width: ${cpu}%"></div>
                    </div>
                </div>
                <div class="mb-4">
                    <div class="d-flex justify-content-between mb-1">
                        <span class="small fw-bold text-muted">内存</span>
                        <span class="small text-info">${mem.toFixed(1)}%</span>
                    </div>
                    <div class="progress" style="height: 6px;">
                        <div class="progress-bar bg-info" style="width: ${mem}%"></div>
                    </div>
                </div>
                <div class="mb-4">
                     <div class="d-flex justify-content-between mb-1">
                        <span class="small fw-bold text-muted">磁盘</span>
                        <span class="small text-warning">${disk.toFixed(1)}%</span>
                    </div>
                    <div class="progress" style="height: 6px;">
                        <div class="progress-bar bg-warning" style="width: ${disk}%"></div>
                    </div>
                </div>
                 <div class="d-flex align-items-center pt-2 border-top">
                    <i class="bi bi-clock me-2 text-muted"></i>
                    <div>
                        <div class="small text-muted fw-bold">运行时间</div>
                        <div class="h6 mb-0">${uptime} 小时</div>
                    </div>
                </div>
            `;
        }

        // 2. Render Listeners Summary (User-Centric View)
        const listenersContainer = document.getElementById('listenersSummary');
        const totalCountEl = document.getElementById('totalListenersCount');

        // Normalize stats object
        const s = stats && stats.stats ? stats.stats : (stats || {});

        if (listenersContainer && s.user_listeners_by_type) {
            const groups = s.user_listeners_by_type;
            const totalListeners = s.total_listeners || 0;
            if (totalCountEl) totalCountEl.textContent = `${totalListeners} 个活跃监听`;

            if (Object.keys(groups).length === 0) {
                listenersContainer.innerHTML = `
                    <div class="text-center py-5 text-muted">
                        <i class="bi bi-broadcast opacity-25 u-icon-32"></i>
                        <p class="mt-3">未找到活跃的消息监听。</p>
                    </div>
                 `;
            } else {
                const typeLabels = {
                    'text_message_received': { icon: 'bi-chat-text', label: '文本消息', color: 'success' },
                    'image_message_received': { icon: 'bi-image', label: '图片', color: 'warning' },
                    'file_message_received': { icon: 'bi-file-earmark', label: '文件', color: 'primary' },
                    'quote_message_received': { icon: 'bi-chat-quote', label: '引用消息', color: 'info' },
                    'quote_text_message_received': { icon: 'bi-blockquote-left', label: '文本引用', color: 'info' },
                    'quote_image_message_received': { icon: 'bi-card-image', label: '图片引用', color: 'warning' },
                    'quote_video_message_received': { icon: 'bi-camera-video-fill', label: '视频引用', color: 'danger' },
                    'friend_request_received': { icon: 'bi-person-plus', label: '好友请求', color: 'danger' },
                    'system_startup': { icon: 'bi-power', label: '系统启动', color: 'secondary' },
                    'system_shutdown': { icon: 'bi-power', label: '系统关闭', color: 'dark' },
                    'plugin_loaded': { icon: 'bi-plugin', label: '插件事件', color: 'secondary' },
                    'emotion_message_received': { icon: 'bi-emoji-smile', label: '表情消息', color: 'warning' }
                };

                const html = Object.entries(groups).map(([type, usersMap]) => {
                    const meta = typeLabels[type] || { icon: 'bi-lightning', label: type.replace(/_/g, ' '), color: 'secondary' };
                    // usersMap is { 'UserA': ['plugin1', 'plugin2'] }

                    const userItems = Object.entries(usersMap).map(([user, plugins], idx) => {
                        const collapseId = `collapse-listener-${idx}-${Math.abs(String(type).split('').reduce((sum, char) => sum + char.charCodeAt(0), 0))}`;
                        const pluginList = plugins.map(p => `<span class="badge bg-light text-secondary border me-1">${this.escapeHtml(p)}</span>`).join('');

                        return `
                            <div class="me-3 mb-3 d-inline-block text-start">
                                <button class="btn btn-outline-${meta.color} btn-sm rounded-pill px-3 position-relative"
                                        type="button"
                                        data-bs-toggle="collapse"
                                        data-bs-target="#${collapseId}"
                                        aria-expanded="false"
                                        style="border-style: dashed;">
                                    <i class="bi bi-person me-1"></i> ${this.escapeHtml(user)}
                                    <span class="position-absolute top-0 start-100 translate-middle badge rounded-pill bg-secondary u-text-10">
                                        ${plugins.length}
                                    </span>
                                </button>
                                <div class="collapse mt-2" id="${collapseId}">
                                    <div class="card card-body p-2 bg-light border-0 shadow-sm" style="min-width: 200px;">
                                        <small class="text-muted d-block mb-1">活跃插件：</small>
                                        <div>${pluginList}</div>
                                    </div>
                                </div>
                            </div>
                        `;
                    }).join('');

                    if (!userItems) return ''; // Skip empty groups if any

                    return `
                        <div class="mb-4 pb-3 border-bottom">
                             <div class="d-flex align-items-center mb-3">
                                <div class="bg-${meta.color}-subtle text-${meta.color} rounded p-2 me-3 d-flex align-items-center justify-content-center">
                                    <i class="bi ${meta.icon} fs-5"></i>
                                </div>
                                <h6 class="mb-0 fw-bold text-dark">${this.escapeHtml(meta.label)}</h6>
                             </div>
                             <div class="d-flex flex-wrap ps-5">
                                ${userItems}
                             </div>
                        </div>
                    `;
                }).join('');

                listenersContainer.innerHTML = html || '<div class="text-muted ps-4">没有活跃的用户监听。</div>';
            }
        }
    },

    updateMetric(id, value) {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    },

    renderPluginsList(plugins) {
        const capabilities = Array.isArray(plugins)
            ? plugins
            : Object.entries(plugins || {}).map(([id, info]) => ({ id, ...info }));
        return this.renderCapabilitiesList(capabilities);
    },

    renderAutomationWorkbench(capabilities, routing, state = {}) {
        const container = document.getElementById('pluginsList');
        if (!container) return;
        this.closeCapabilityPopovers({ restoreFocus: false });

        const view = state.view === 'routes' ? 'routes' : 'library';
        const summary = routing?.summary || {};
        const allEventTypes = routing?.event_types || [];
        const hideSingleEvents = Boolean(state.hideSingleEvents);
        const isMultiNodeEvent = item => {
            const decisions = Number(item.decision_count ?? item.listener_count ?? 0);
            return decisions > 1 || Number(item.blocker_count || 0) > 1;
        };
        const primaryEventTypes = allEventTypes.filter(isMultiNodeEvent);
        const secondaryEventTypes = allEventTypes.filter(item => !isMultiNodeEvent(item));
        const eventTypes = hideSingleEvents ? primaryEventTypes : allEventTypes;
        const selectedEvent = eventTypes.some(item => item.id === state.selectedEvent)
            ? state.selectedEvent
            : (eventTypes[0]?.id || allEventTypes[0]?.id || '');
        const selectedMeta = allEventTypes.find(item => item.id === selectedEvent) || {};
        const secondarySelected = secondaryEventTypes.some(item => item.id === selectedEvent);
        const routeMode = state.routeMode === 'detail' ? 'detail' : 'sort';
        const chats = routing?.chats || [];
        const context = routing?.context || {};
        const selectedChatId = context.chat_id ?? state.selectedChatId ?? null;
        const isChatPreview = selectedChatId !== null && selectedChatId !== undefined;
        const isGroupPreview = isChatPreview && context.is_group === true;
        const mentioned = state.mentioned !== false;
        const onlyEligible = Boolean(state.onlyEligible) && isChatPreview;
        const activeSimResult = state.simResult && state.simResult.event_type === selectedEvent ? state.simResult : null;
        const automations = (capabilities || []).filter(item => !item.featured);
        const runningCount = automations.filter(item => item.status === 'running').length;
        const disabledCount = automations.filter(item => item.status === 'disabled').length;
        const errorCount = automations.filter(item => item.status === 'error').length;
        const chatOptions = chats.map(chat => `
            <option value="${Number(chat.id)}" ${Number(chat.id) === Number(selectedChatId) ? 'selected' : ''}>
                ${this.escapeHtml(chat.display_name || chat.chat_name)}${chat.is_group ? ' · 群聊' : ' · 私聊'}
            </option>
        `).join('');
        const workbenchHead = `
            <section class="automation-command fade-in">
                <div class="automation-view-switch" role="tablist" aria-label="插件视图">
                    <button type="button" class="automation-view-button ${view === 'library' ? 'active' : ''}" data-automation-view="library" role="tab" aria-selected="${view === 'library'}">
                        <i class="bi bi-grid"></i><span>插件库</span>
                    </button>
                    <button type="button" class="automation-view-button ${view === 'routes' ? 'active' : ''}" data-automation-view="routes" role="tab" aria-selected="${view === 'routes'}">
                        <i class="bi bi-diagram-3"></i><span>执行顺序</span>
                    </button>
                </div>
                ${view === 'routes' ? `
                    <div class="automation-command-title">
                        <span><i class="bi bi-globe2"></i>全局规则 · 各消息类型独立排序</span>
                        <span class="is-ok"><i class="bi bi-check2"></i>${Number(summary.listener_count || 0)} 个节点已纳入中央顺序表</span>
                    </div>
                    <div class="automation-command-context">
                        <div class="automation-route-mode-switch" role="tablist" aria-label="执行顺序显示模式">
                            <button type="button" class="automation-route-mode-button ${routeMode === 'sort' ? 'active' : ''}" data-route-mode="sort" role="tab" aria-selected="${routeMode === 'sort'}">
                                <i class="bi bi-list-ol"></i><span>紧凑排序</span>
                            </button>
                            <button type="button" class="automation-route-mode-button ${routeMode === 'detail' ? 'active' : ''}" data-route-mode="detail" role="tab" aria-selected="${routeMode === 'detail'}">
                                <i class="bi bi-card-text"></i><span>查看详情</span>
                            </button>
                        </div>
                        <label class="automation-chat-control" title="只读查看该聊天会经过哪些全局节点">
                            <i class="bi bi-eye"></i>
                            <select class="form-select form-select-sm" id="automationChatPreview" aria-label="聊天执行顺序只读预览">
                                <option value="">全部聊天 · 全局结构</option>
                                ${chatOptions}
                            </select>
                        </label>
                        <label class="automation-mention-control ${isGroupPreview ? '' : 'is-disabled'}" title="${isGroupPreview ? '模拟该群聊消息是否 @ 机器人' : '选择群聊后可切换是否 @ 机器人'}">
                            <input type="checkbox" id="automationMentionToggle" ${mentioned ? 'checked' : ''} ${isGroupPreview ? '' : 'disabled'}>
                            <span>模拟群聊 @</span>
                        </label>
                    </div>
                ` : `
                    <div class="automation-library-summary" aria-label="插件运行概览">
                        <span>共 <strong>${automations.length}</strong> 个</span>
                        <span class="is-running">运行中 <strong>${runningCount}</strong></span>
                        <span class="is-disabled">已停用 <strong>${disabledCount}</strong></span>
                        ${errorCount ? `<span class="is-error">需检查 <strong>${errorCount}</strong></span>` : ''}
                    </div>
                `}
            </section>
        `;

        if (view === 'library') {
            container.innerHTML = `${workbenchHead}<div id="automationCapabilityLibrary"></div>`;
            container.querySelectorAll('[data-automation-view]').forEach(button => {
                button.addEventListener('click', () => App.setAutomationView(button.dataset.automationView));
            });
            this.renderCapabilitiesList(capabilities, 'automationCapabilityLibrary', {
                filter: state.libraryFilter,
                mappings: state.mappings,
            });
            return;
        }

        const renderEventButton = event => {
            const decisions = Number(event.decision_count ?? event.listener_count ?? 0);
            const observers = Number(event.observer_count || 0);
            const fallbacks = Number(event.fallback_count || 0);
            let subLabel;
            if (isChatPreview) {
                subLabel = `${Number(event.eligible_count)} / ${Number(event.listener_count)} 个会经过`;
            } else if (event.decision_count !== undefined) {
                const parts = [];
                if (observers) parts.push(`${observers} 观察`);
                parts.push(`${decisions} 决策`);
                if (fallbacks) parts.push(`${fallbacks} 兜底`);
                subLabel = parts.join(' · ');
            } else {
                subLabel = `${Number(event.listener_count)} 个执行节点`;
            }
            return `
                <button type="button" class="automation-event-button ${event.id === selectedEvent ? 'active' : ''}" data-event-type="${this.escapeHtml(event.id)}">
                    <span class="automation-event-icon"><i class="bi ${this.escapeHtml(event.icon)}"></i></span>
                    <span class="automation-event-copy"><strong>${this.escapeHtml(event.label)}</strong><small>${this.escapeHtml(subLabel)}</small></span>
                    ${event.blocker_count ? `<span class="automation-event-count is-blocking" title="${Number(event.blocker_count)} 个可截断节点"><i class="bi bi-sign-stop"></i>${Number(event.blocker_count)}</span>` : `<span class="automation-event-count">${Number(event.listener_count)}</span>`}
                </button>
            `;
        };
        const primaryEventButtons = primaryEventTypes.map(renderEventButton).join('');
        const secondaryEventButtons = secondaryEventTypes.map(renderEventButton).join('');
        const eventRailContent = hideSingleEvents
            ? (primaryEventButtons ? `<div class="automation-rail-primary-list">${primaryEventButtons}</div>` : '<div class="text-muted small p-3">暂无多节点竞争通道</div>')
            : `
                ${primaryEventTypes.length ? `<div class="automation-rail-group-label">多节点竞争通道 (${primaryEventTypes.length})</div><div class="automation-rail-primary-list">${primaryEventButtons}</div>` : ''}
                ${secondaryEventTypes.length ? `
                    <details class="automation-rail-secondary" ${secondarySelected || !primaryEventTypes.length ? 'open' : ''}>
                        <summary>单节点 / 仅记录通道 (${secondaryEventTypes.length})</summary>
                        <div class="automation-rail-secondary-list">${secondaryEventButtons}</div>
                    </details>
                ` : ''}
                ${!allEventTypes.length ? '<div class="text-muted small p-3">暂无消息通道</div>' : ''}
            `;

        const liveItems = routing?.routes?.[selectedEvent] || [];
        const isObserveItem = item => (item.stage || (item.propagation === 'observe' ? 'observe' : 'decision')) === 'observe';
        const observeItems = liveItems.filter(isObserveItem);
        const liveDecisionItems = liveItems.filter(item => !isObserveItem(item));
        const liveDecisionKeys = liveDecisionItems.map(item => item.listener_key);
        const draftDecisionKeys = state.draftEvent === selectedEvent && Array.isArray(state.draftKeys)
            ? state.draftKeys.filter(key => liveDecisionKeys.includes(key))
            : liveDecisionKeys;
        const missingDecisionKeys = liveDecisionKeys.filter(key => !draftDecisionKeys.includes(key));
        const orderedDecisionItems = [...draftDecisionKeys, ...missingDecisionKeys]
            .map(key => liveDecisionItems.find(item => item.listener_key === key))
            .filter(Boolean);
        const visibleObserveItems = onlyEligible ? observeItems.filter(item => item.eligible) : observeItems;
        const visibleDecisionItems = onlyEligible ? orderedDecisionItems.filter(item => item.eligible) : orderedDecisionItems;
        const hiddenDecisionCount = orderedDecisionItems.length - visibleDecisionItems.length;
        const fallbackItems = routing?.fallbacks?.[selectedEvent] || [];
        const hasSessionListener = orderedDecisionItems.some(item => (item.trigger?.kind || '') === 'session');
        const pipelineHints = this.computeAutomationPipelineHints(
            orderedDecisionItems,
            routing?.pipeline_hints?.[selectedEvent],
            Boolean(state.dirty)
        );
        const kindTagMeta = kind => {
            const map = {
                session: { label: '会话态', cls: 'is-session' },
                keyword: { label: '关键词', cls: 'is-keyword' },
                link: { label: '链接规则', cls: 'is-link' },
                dynamic: { label: '动态匹配', cls: 'is-dynamic' },
                always: { label: '旁路观察', cls: 'is-always' },
            };
            return map[kind] || null;
        };

        const observeNodesHtml = visibleObserveItems.map(item => {
            const eligible = Boolean(item.eligible);
            const highlighted = state.highlightedPlugin && state.highlightedPlugin === item.plugin_name ? ' is-highlighted' : '';
            const statusReason = !eligible ? (item.reason || '该聊天未启用') : (item.trigger?.summary || '旁路记录');
            return `
                <div class="automation-observe-item ${eligible ? '' : 'is-skipped'}${highlighted}" data-listener-key="${this.escapeHtml(item.listener_key)}" data-plugin-name="${this.escapeHtml(item.plugin_name)}">
                    <div class="automation-observe-icon"><i class="bi ${this.escapeHtml(item.icon || 'bi-eye')}"></i></div>
                    <div class="automation-observe-copy">
                        <strong>${this.escapeHtml(item.display_name || item.plugin_name)}</strong>
                        <small>${this.escapeHtml(statusReason)}</small>
                    </div>
                    <div class="automation-trace-slot"></div>
                    <button type="button" class="automation-config-button automation-observe-config" data-observe-plugin="${this.escapeHtml(item.plugin_name)}" title="打开插件设置" aria-label="打开 ${this.escapeHtml(item.display_name || item.plugin_name)} 设置"><i class="bi bi-sliders"></i></button>
                </div>
            `;
        }).join('');

        const detailRouteSteps = visibleDecisionItems.map((item, index) => {
            const eligible = Boolean(item.eligible);
            const canBlock = eligible && Boolean(item.can_block);
            const statusLabel = item.status === 'disabled' ? '已停用' : '需检查';
            const exceptionalStatus = item.status !== 'running';
            const stateClass = !eligible ? 'is-skipped' : '';
            const trigger = item.trigger || {};
            const kindTag = kindTagMeta(trigger.kind);
            const editable = Array.isArray(trigger.editable) ? trigger.editable : [];
            const triggerValues = editable.map(field => {
                const rawValue = Array.isArray(field.value) ? field.value.join('、') : String(field.value ?? '');
                return `<span class="automation-trigger-value"><strong>${this.escapeHtml(field.title)}</strong>${this.escapeHtml(rawValue || '未设置')}</span>`;
            }).join('');
            const conditions = (trigger.conditions || []).map(condition => `<li>${this.escapeHtml(condition)}</li>`).join('');
            const previewLabel = isChatPreview
                ? (eligible ? '该聊天已启用' : (item.reason || '该聊天不会经过'))
                : (item.scope_summary || '全局');
            const propagationLabel = item.propagation === 'observe'
                ? '<span><i class="bi bi-eye"></i>只观察，不拦截</span>'
                : item.can_block
                    ? '<span class="is-blocker"><i class="bi bi-sign-stop"></i>命中并消费后结束</span>'
                    : '<span class="is-pass"><i class="bi bi-arrow-down"></i>命中后继续</span>';
            const highlighted = state.highlightedPlugin && state.highlightedPlugin === item.plugin_name ? ' is-highlighted' : '';
            return `
                <div class="automation-route-step ${stateClass}${highlighted}" data-listener-key="${this.escapeHtml(item.listener_key)}" data-plugin-name="${this.escapeHtml(item.plugin_name)}">
                    <article class="automation-route-card is-detail ${canBlock ? 'can-block' : ''}">
                        <div class="automation-detail-marker" aria-hidden="true"><i class="bi bi-card-text"></i></div>
                        <div class="automation-route-rank">${String(index + 1).padStart(2, '0')}</div>
                        <div class="automation-route-icon"><i class="bi ${this.escapeHtml(item.icon || 'bi-puzzle')}"></i></div>
                        <div class="automation-route-main">
                            <div class="automation-route-title-row">
                                <h3>${this.escapeHtml(item.display_name || item.plugin_name)}</h3>
                                ${kindTag ? `<span class="automation-kind-tag ${kindTag.cls}">${this.escapeHtml(kindTag.label)}</span>` : ''}
                                ${exceptionalStatus ? `<span class="automation-route-status is-${this.escapeHtml(item.status || 'unknown')}">${statusLabel}</span>` : ''}
                            </div>
                            <div class="automation-route-id">${this.escapeHtml(item.listener_title || item.plugin_name)} · ${this.escapeHtml(item.handler_name || item.listener_key)}</div>
                            <div class="automation-route-trigger">
                                <div class="automation-trigger-head">
                                    <span><i class="bi bi-lightning-charge"></i>触发条件</span>
                                    ${editable.length ? `<button type="button" class="automation-trigger-button"><i class="bi bi-pencil-square"></i>编辑全局触发</button>` : '<small><i class="bi bi-lock"></i>插件固定</small>'}
                                </div>
                                <p>${this.escapeHtml(trigger.summary || '由插件规则判断')}</p>
                                ${triggerValues ? `<div class="automation-trigger-values">${triggerValues}</div>` : ''}
                                ${conditions ? `<ul>${conditions}</ul>` : ''}
                            </div>
                            <div class="automation-route-tags">
                                <span class="${eligible ? 'is-eligible' : 'is-muted'}"><i class="bi ${eligible ? 'bi-people' : 'bi-slash-circle'}"></i>${this.escapeHtml(previewLabel)}</span>
                                ${propagationLabel}
                            </div>
                            <div class="automation-trace-slot"></div>
                        </div>
                        <div class="automation-route-actions">
                            <button type="button" class="automation-config-button" title="打开全部插件设置"><i class="bi bi-sliders"></i></button>
                        </div>
                    </article>
                    ${index < visibleDecisionItems.length - 1 ? (canBlock ? `
                        <div class="automation-route-branch">
                            <span class="continues"><i class="bi bi-arrow-down"></i>未命中 / 未消费 → 下一插件</span>
                            <span class="stops"><i class="bi bi-sign-stop"></i>命中并消费 → 结束</span>
                        </div>
                    ` : '<div class="automation-route-connector"><i class="bi bi-arrow-down"></i></div>') : ''}
                </div>
            `;
        }).join('');

        const compactRouteSteps = visibleDecisionItems.map((item, index) => {
            const eligible = Boolean(item.eligible);
            const stateClass = !eligible ? 'is-skipped' : '';
            const trigger = item.trigger || {};
            const kindTag = kindTagMeta(trigger.kind);
            const triggerSummary = trigger.summary || '由插件规则判断';
            const previewLabel = isChatPreview
                ? (eligible ? '该聊天已启用' : (item.reason || '该聊天不会经过'))
                : (item.status === 'running' ? '运行中' : '需检查');
            const outcome = item.propagation === 'observe'
                ? '<span class="automation-compact-outcome is-observe"><i class="bi bi-eye"></i>只观察</span>'
                : item.propagation === 'stop_on_consumed'
                    ? '<span class="automation-compact-outcome is-stop"><i class="bi bi-sign-stop"></i>消费后结束</span>'
                    : '<span class="automation-compact-outcome is-continue"><i class="bi bi-arrow-down"></i>继续传递</span>';
            const highlighted = state.highlightedPlugin && state.highlightedPlugin === item.plugin_name ? ' is-highlighted' : '';
            return `
                <div class="automation-route-step automation-compact-step ${stateClass}${highlighted}" data-listener-key="${this.escapeHtml(item.listener_key)}" data-plugin-name="${this.escapeHtml(item.plugin_name)}">
                    <article class="automation-compact-row ${item.can_block ? 'can-block' : ''}">
                        <div class="automation-drag-handle" title="按住拖动调整顺序" aria-label="按住拖动调整顺序"><i class="bi bi-grip-vertical"></i></div>
                        <div class="automation-compact-rank" aria-label="当前顺序第 ${index + 1} 位">${String(index + 1).padStart(2, '0')}</div>
                        <div class="automation-compact-icon"><i class="bi ${this.escapeHtml(item.icon || 'bi-puzzle')}"></i></div>
                        <div class="automation-compact-identity">
                            <div class="automation-compact-name-row">
                                <strong>${this.escapeHtml(item.display_name || item.plugin_name)}</strong>
                                ${kindTag ? `<span class="automation-kind-tag ${kindTag.cls}">${this.escapeHtml(kindTag.label)}</span>` : ''}
                            </div>
                            <small>${this.escapeHtml(item.listener_title || item.handler_name || item.plugin_name)}</small>
                        </div>
                        <div class="automation-compact-trigger" title="${this.escapeHtml(triggerSummary)}">
                            <i class="bi bi-lightning-charge"></i><span>${this.escapeHtml(triggerSummary)}</span>
                        </div>
                        <span class="automation-compact-preview ${eligible ? 'is-enabled' : 'is-skipped'}" title="${this.escapeHtml(previewLabel)}">
                            <i class="bi ${eligible ? 'bi-check-circle' : 'bi-slash-circle'}"></i>${this.escapeHtml(previewLabel)}
                        </span>
                        ${outcome}
                        <button type="button" class="automation-config-button automation-compact-config" title="打开插件设置" aria-label="打开 ${this.escapeHtml(item.display_name || item.plugin_name)} 设置"><i class="bi bi-sliders"></i></button>
                    </article>
                    <div class="automation-trace-slot"></div>
                </div>
            `;
        }).join('');
        const routeSteps = routeMode === 'sort' ? compactRouteSteps : detailRouteSteps;

        const fallbackCardsHtml = fallbackItems.length
            ? fallbackItems.map(fb => `
                <div class="automation-fallback-card ${fb.eligible ? '' : 'is-skipped'}" data-listener-key="${this.escapeHtml(fb.listener_key)}">
                    <div class="automation-fallback-icon"><i class="bi ${this.escapeHtml(fb.icon || 'bi-stars')}"></i></div>
                    <div class="automation-fallback-copy">
                        <div class="automation-fallback-title">
                            <strong>${this.escapeHtml(fb.display_name || 'AI 助手')}</strong>
                            <span class="automation-kind-tag is-core">核心兜底</span>
                            <span class="automation-fallback-condition ${fb.eligible ? 'is-eligible' : 'is-muted'}">${this.escapeHtml(fb.condition || (fb.eligible ? '兜底可用' : (fb.reason || '未启用')))}</span>
                        </div>
                        <p>${this.escapeHtml(fb.trigger_summary || '以上插件均未截断时，由核心 AI 助手兜底处理')}</p>
                        <div class="automation-trace-slot"></div>
                    </div>
                    <button type="button" class="btn btn-surface btn-sm automation-assistant-jump">助手设置</button>
                </div>
            `).join('')
            : '<div class="automation-fallback-empty"><i class="bi bi-check2-circle"></i><span>流水线结束：核心 AI 助手不监听此类消息。</span></div>';

        const dirtyBar = state.dirty ? `
            <div class="automation-save-bar" role="status">
                <div><span class="automation-unsaved-dot"></span><strong>顺序尚未应用</strong><small>调整结果确认后才会写入全局顺序</small></div>
                <div class="automation-save-actions">
                    <button type="button" class="btn btn-surface btn-sm" id="automationUndoOrder"><i class="bi bi-arrow-counterclockwise me-1"></i>撤销</button>
                    <button type="button" class="btn btn-primary btn-sm" id="automationSaveOrder" ${state.saving ? 'disabled' : ''}>
                        ${state.saving ? '<span class="spinner-border spinner-border-sm me-1"></span>' : '<i class="bi bi-check2 me-1"></i>'}应用新顺序
                    </button>
                </div>
            </div>
        ` : '';

        container.innerHTML = `
            ${workbenchHead}
            <div class="automation-workbench-grid">
                <aside class="automation-event-rail">
                    <div class="automation-rail-heading">
                        <span>消息通道</span>
                        <label class="automation-rail-filter" title="隐藏只有一个节点且无竞争的通道">
                            <input type="checkbox" id="automationHideSingleToggle" ${hideSingleEvents ? 'checked' : ''}>
                            <span>仅多节点</span>
                        </label>
                    </div>
                    <div class="automation-event-list">${eventRailContent}</div>
                </aside>
                <main class="automation-route-panel">
                    <div class="automation-route-panel-head">
                        <div>
                            <h2><i class="bi ${this.escapeHtml(selectedMeta.icon || 'bi-diagram-3')}"></i>${this.escapeHtml(selectedMeta.label || '消息')}处理管道</h2>
                            <span class="automation-route-count">第 1 阶段 ${observeItems.length} 观察 · 第 2 阶段 ${orderedDecisionItems.length} 决策${fallbackItems.length ? ` · 第 3 阶段 ${fallbackItems.length} 兜底` : ''}</span>
                        </div>
                        <div class="automation-route-panel-actions">
                            ${isChatPreview ? `
                                <label class="automation-only-eligible-toggle" title="仅显示该聊天已授权且会生效的节点">
                                    <input type="checkbox" id="automationOnlyEligibleToggle" ${onlyEligible ? 'checked' : ''}>
                                    <span>仅看该聊天生效</span>
                                </label>
                            ` : ''}
                            ${routeMode === 'sort' ? `
                                <span class="automation-sort-hint"><i class="bi bi-grip-vertical"></i>拖动左侧把手调整顺序</span>
                            ` : `
                                <div class="automation-route-legend">
                                    <span><i class="bi bi-arrow-down is-pass"></i>放行</span>
                                    <span><i class="bi bi-sign-stop is-block"></i>截断</span>
                                    <span><i class="bi bi-slash-circle is-skip"></i>跳过</span>
                                </div>
                            `}
                        </div>
                    </div>
                    <div class="automation-preview-banner ${isChatPreview ? 'is-chat' : ''}">
                        <i class="bi ${isChatPreview ? 'bi-eye' : 'bi-globe2'}"></i>
                        ${isChatPreview
                            ? `<span><strong>只读预览：${this.escapeHtml(context.chat_display_name || context.chat_name || '当前聊天')}</strong> · ${Number(selectedMeta.eligible_count || 0)} / ${Number(selectedMeta.listener_count || 0)} 个插件节点会经过；灰色行表示该聊天未启用或不适用。调整仍会修改全局顺序。</span>`
                            : '<span><strong>全局管道视角</strong> · 选择顶部聊天可模拟具体群聊/私聊的权限，或在下方直接发送一条测试消息追踪流向。</span>'}
                    </div>
                    <div id="automationSimulatorMount"></div>
                    <div id="automationPipelineHintsMount"></div>
                    <div class="automation-pipeline">
                        <div class="automation-pipeline-entry">
                            <span class="automation-entry-badge"><i class="bi ${this.escapeHtml(selectedMeta.icon || 'bi-chat-dots')}"></i>消息入口 · 收到${this.escapeHtml(selectedMeta.label || '消息')}</span>
                            <div class="automation-entry-meta">
                                <span><i class="bi bi-chat-square-text"></i>${this.escapeHtml(isChatPreview ? (context.chat_display_name || context.chat_name || '当前聊天') : '全部聊天（全局默认）')}</span>
                                ${isGroupPreview ? `<span><i class="bi bi-at"></i>${mentioned ? '已 @ 机器人' : '未 @ 机器人'}</span>` : ''}
                                <span class="automation-entry-message-pill d-none" id="automationPipelineMessagePill"></span>
                            </div>
                        </div>
                        ${observeItems.length ? `
                            <div class="automation-stage-connector"><span>↓ 旁路观察永远最先运行</span></div>
                            <section class="automation-stage is-observe" aria-label="第 1 阶段 旁路观察">
                                <header class="automation-stage-head">
                                    <div><strong>第 1 阶段 · 旁路观察</strong><small>只记录原文或静默同步，绝不截断消息</small></div>
                                    <span class="automation-stage-badge">固定最先 · 不可拖拽</span>
                                </header>
                                <div class="automation-observe-list">
                                    ${observeNodesHtml || '<div class="automation-stage-empty">当前筛选聊天未启用任何旁路观察插件</div>'}
                                </div>
                            </section>
                        ` : ''}
                        <div class="automation-stage-connector"><span>↓ 消息进入插件决策链</span></div>
                        <section class="automation-stage is-decision" aria-label="第 2 阶段 插件决策链">
                            <header class="automation-stage-head">
                                <div>
                                    <strong>第 2 阶段 · 插件决策链</strong>
                                    <small>${orderedDecisionItems.length > 1 ? '按从上到下顺序依次判定：截断型插件命中回复后直接结束，透传型插件会继续往下传' : '当前通道仅 1 个决策节点，无需竞争排序'}</small>
                                </div>
                                <span class="automation-stage-badge is-sortable">${hiddenDecisionCount > 0 ? `已隐藏 ${hiddenDecisionCount} 个未启用节点 · ` : ''}唯一可排序区</span>
                            </header>
                            <div class="automation-route-list" id="automationRouteList">
                                ${routeSteps || `<div class="empty-state-panel"><i class="bi bi-diagram-3"></i><h3>${onlyEligible && orderedDecisionItems.length ? '该聊天暂无启用的决策插件' : '暂无决策插件'}</h3><p>${onlyEligible && orderedDecisionItems.length ? '可以取消勾选「仅看该聊天生效」查看全局决策链。' : '该消息类型目前没有业务决策插件。'}</p></div>`}
                            </div>
                        </section>
                        <div class="automation-stage-connector"><span>↓ 以上插件均未截断时</span></div>
                        <section class="automation-stage is-fallback" aria-label="第 3 阶段 AI 助手兜底">
                            <header class="automation-stage-head">
                                <div><strong>第 3 阶段 · AI 助手兜底</strong><small>仅在前两个阶段都未截断消息时，才会由核心 AI 助手接管</small></div>
                                <span class="automation-stage-badge">固定最后 · 不可拖拽</span>
                            </header>
                            ${fallbackCardsHtml}
                        </section>
                    </div>
                </main>
            </div>
            ${dirtyBar}
        `;

        this.renderAutomationSimulator(document.getElementById('automationSimulatorMount'), {
            selectedEvent,
            selectedLabel: selectedMeta.label || '消息',
            simInput: state.simInput || '',
            simSessionActive: Boolean(state.simSessionActive),
            hasSessionListener,
            simResult: activeSimResult,
            simLoading: Boolean(state.simLoading),
            simError: state.simError || '',
            isDirty: Boolean(state.dirty),
        });
        this.renderAutomationPipelineHints(document.getElementById('automationPipelineHintsMount'), pipelineHints);
        if (activeSimResult) {
            this.applyAutomationTraceBadges(container, activeSimResult);
        }

        container.querySelectorAll('[data-automation-view]').forEach(button => {
            button.addEventListener('click', () => App.setAutomationView(button.dataset.automationView));
        });
        container.querySelectorAll('[data-route-mode]').forEach(button => {
            button.addEventListener('click', () => App.setAutomationRouteMode(button.dataset.routeMode));
        });
        document.getElementById('automationChatPreview')?.addEventListener('change', event => {
            App.selectAutomationChat(event.target.value);
        });
        document.getElementById('automationMentionToggle')?.addEventListener('change', event => {
            App.toggleAutomationMentioned(event.target.checked);
        });
        document.getElementById('automationHideSingleToggle')?.addEventListener('change', event => {
            App.setAutomationRouteHideSingle(event.target.checked);
        });
        document.getElementById('automationOnlyEligibleToggle')?.addEventListener('change', event => {
            App.setAutomationOnlyEligible(event.target.checked);
        });
        container.querySelectorAll('.automation-event-button').forEach(button => {
            button.addEventListener('click', () => App.selectAutomationEvent(button.dataset.eventType));
        });
        container.querySelectorAll('.automation-observe-config').forEach(button => {
            button.addEventListener('click', () => {
                if (button.dataset.observePlugin) App.showPluginSettings(button.dataset.observePlugin);
            });
        });
        container.querySelectorAll('.automation-assistant-jump').forEach(button => {
            button.addEventListener('click', () => UI.switchTab('roles'));
        });
        document.getElementById('automationUndoOrder')?.addEventListener('click', () => App.undoAutomationOrder());
        document.getElementById('automationSaveOrder')?.addEventListener('click', () => App.saveAutomationOrder());

        const routeList = document.getElementById('automationRouteList');
        if (!routeList) return;
        routeList.querySelectorAll('.automation-route-step').forEach(step => {
            const key = step.dataset.listenerKey;
            step.querySelector('.automation-config-button')?.addEventListener('click', () => {
                const item = liveItems.find(candidate => candidate.listener_key === key);
                if (item) App.showPluginSettings(item.plugin_name);
            });
            step.querySelector('.automation-trigger-button')?.addEventListener('click', () => {
                const item = liveItems.find(candidate => candidate.listener_key === key);
                if (item) App.showPluginSettings(item.plugin_name, { focusGroup: 'trigger' });
            });
            if (routeMode !== 'sort') return;
            const handle = step.querySelector('.automation-drag-handle');
            handle?.addEventListener('pointerdown', event => {
                if (event.button !== 0 || event.isPrimary === false) return;
                event.preventDefault();

                const pointerId = event.pointerId;
                const sourceRect = step.getBoundingClientRect();
                const pointerOffsetY = event.clientY - sourceRect.top;
                const originalKeys = [...routeList.querySelectorAll('.automation-route-step')]
                    .map(item => item.dataset.listenerKey);
                const ghost = step.querySelector('.automation-compact-row')?.cloneNode(true);
                if (!ghost) return;

                ghost.classList.add('automation-drag-ghost');
                const scale = UI.layoutScale;
                ghost.style.width = `${sourceRect.width / scale}px`;
                UI.placeFloatingElement(ghost, sourceRect.left, sourceRect.top);
                document.body.appendChild(ghost);

                step.classList.add('is-dragging');
                routeList.classList.add('is-sorting');
                document.body.classList.add('automation-pointer-sorting');
                try {
                    handle.setPointerCapture(pointerId);
                } catch (_) {
                    // Pointer capture is an enhancement; document listeners keep sorting functional.
                }

                let lastPointerY = event.clientY;
                let scrollFrame = null;

                const placeAtPointer = clientY => {
                    const siblings = [...routeList.querySelectorAll('.automation-route-step:not(.is-dragging)')];
                    const before = siblings.find(item => {
                        const rect = item.getBoundingClientRect();
                        return clientY < rect.top + rect.height / 2;
                    });
                    if (before) {
                        routeList.insertBefore(step, before);
                    } else {
                        routeList.appendChild(step);
                    }
                };

                const updateGhost = clientY => {
                    const top = Math.max(
                        8,
                        Math.min(window.innerHeight - sourceRect.height - 8, clientY - pointerOffsetY)
                    );
                    ghost.style.top = `${top / scale}px`;
                };

                const autoScroll = () => {
                    const edge = Math.min(120, window.innerHeight * 0.16);
                    const distanceTop = lastPointerY;
                    const distanceBottom = window.innerHeight - lastPointerY;
                    let speed = 0;
                    if (distanceTop < edge) {
                        speed = -Math.max(5, Math.round((edge - distanceTop) * 0.24));
                    } else if (distanceBottom < edge) {
                        speed = Math.max(5, Math.round((edge - distanceBottom) * 0.24));
                    }
                    if (speed) {
                        window.scrollBy(0, speed);
                        placeAtPointer(lastPointerY);
                    }
                    scrollFrame = window.requestAnimationFrame(autoScroll);
                };

                const onPointerMove = moveEvent => {
                    if (moveEvent.pointerId !== pointerId) return;
                    moveEvent.preventDefault();
                    lastPointerY = moveEvent.clientY;
                    updateGhost(lastPointerY);
                    placeAtPointer(lastPointerY);
                };

                const restoreOriginalOrder = () => {
                    const byKey = new Map(
                        [...routeList.querySelectorAll('.automation-route-step')]
                            .map(item => [item.dataset.listenerKey, item])
                    );
                    originalKeys.forEach(originalKey => {
                        const item = byKey.get(originalKey);
                        if (item) routeList.appendChild(item);
                    });
                };

                const finish = commit => {
                    document.removeEventListener('pointermove', onPointerMove);
                    document.removeEventListener('pointerup', onPointerUp);
                    document.removeEventListener('pointercancel', onPointerCancel);
                    document.removeEventListener('keydown', onKeyDown);
                    if (scrollFrame !== null) window.cancelAnimationFrame(scrollFrame);
                    try {
                        if (handle.hasPointerCapture(pointerId)) handle.releasePointerCapture(pointerId);
                    } catch (_) {
                        // The browser may already have released capture.
                    }
                    if (!commit) restoreOriginalOrder();
                    ghost.remove();
                    step.classList.remove('is-dragging');
                    routeList.classList.remove('is-sorting');
                    document.body.classList.remove('automation-pointer-sorting');
                    App.captureAutomationOrder();
                };

                const onPointerUp = upEvent => {
                    if (upEvent.pointerId === pointerId) finish(true);
                };
                const onPointerCancel = cancelEvent => {
                    if (cancelEvent.pointerId === pointerId) finish(false);
                };
                const onKeyDown = keyEvent => {
                    if (keyEvent.key !== 'Escape') return;
                    keyEvent.preventDefault();
                    finish(false);
                };

                document.addEventListener('pointermove', onPointerMove, { passive: false });
                document.addEventListener('pointerup', onPointerUp);
                document.addEventListener('pointercancel', onPointerCancel);
                document.addEventListener('keydown', onKeyDown);
                scrollFrame = window.requestAnimationFrame(autoScroll);
            });
        });
    },

    computeAutomationPipelineHints(decisionItems = [], serverHints = null, isDraft = false) {
        if (!isDraft && Array.isArray(serverHints)) {
            return serverHints;
        }
        const hints = [];
        let beforeBlockers = 0;
        let beforeKeywordBlockers = 0;
        (decisionItems || []).forEach(item => {
            const name = String(item.display_name || item.plugin_name || '');
            const propagation = String(item.propagation || 'continue');
            const triggerKind = String(item.trigger?.kind || '');
            if (propagation === 'continue' && beforeBlockers > 0) {
                hints.push({
                    code: 'continue_after_blocker',
                    level: 'info',
                    message: `「${name}」当前位于 ${beforeBlockers} 个截断插件之后：前面插件命中并回复后将不会再触发「${name}」；若希望先执行，可将其拖至前方。`,
                });
            }
            if (triggerKind === 'session' && beforeKeywordBlockers > 0) {
                hints.push({
                    code: 'session_after_keyword',
                    level: 'warning',
                    message: `多轮会话节点「${name}」位于部分关键词插件之后，建议靠前放置以防等待会话回复时被其他关键词抢答。`,
                });
            }
            if (item.can_block) {
                beforeBlockers += 1;
                if (triggerKind === 'keyword') {
                    beforeKeywordBlockers += 1;
                }
            }
        });
        return hints;
    },

    renderAutomationSimulator(mount, options = {}) {
        if (!mount) return;
        const {
            selectedEvent = 'text_message_received',
            selectedLabel = '消息',
            simInput = '',
            simSessionActive = false,
            hasSessionListener = false,
            simResult = null,
            simLoading = false,
            simError = '',
            isDirty = false,
        } = options;

        const presetMap = {
            text_message_received: ['查一下美元汇率', '画一张日落油画', '找书 三体', '今天中午吃什么'],
            link_message_received: ['https://example.com/news', 'magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567'],
            image_message_received: ['发送一张图片'],
            quote_text_message_received: ['1', '画一张参考图'],
            quote_image_message_received: ['鉴定这瓶红酒', '画一张参考'],
            tickle_message_received: ['拍一拍机器人'],
            other_message_received: ['收到 微信红包'],
        };
        const presets = presetMap[selectedEvent] || [`测试一条${selectedLabel}`];

        const wrapper = document.createElement('section');
        wrapper.className = 'automation-simulator';
        wrapper.setAttribute('aria-label', '消息流向试跑模拟器');

        const head = document.createElement('div');
        head.className = 'automation-sim-head';

        const titleWrap = document.createElement('div');
        titleWrap.className = 'automation-sim-title';
        const titleIcon = document.createElement('i');
        titleIcon.className = 'bi bi-play-circle';
        const titleStrong = document.createElement('strong');
        titleStrong.textContent = '发句消息试跑一下';
        const titleHint = document.createElement('small');
        titleHint.textContent = '只读预演：直观查看消息会在哪一层被放行、截断或落到 AI 助手（不真正发消息、不消耗模型）';
        titleWrap.append(titleIcon, titleStrong, titleHint);
        head.appendChild(titleWrap);

        const presetsBar = document.createElement('div');
        presetsBar.className = 'automation-sim-presets';
        presets.forEach(sample => {
            const chip = document.createElement('button');
            chip.type = 'button';
            chip.className = 'automation-sim-preset-btn';
            chip.textContent = sample;
            chip.addEventListener('click', () => {
                if (typeof App !== 'undefined' && App?.runAutomationSimulation) {
                    App.runAutomationSimulation({ message: sample });
                }
            });
            presetsBar.appendChild(chip);
        });
        head.appendChild(presetsBar);
        wrapper.appendChild(head);

        const formRow = document.createElement('div');
        formRow.className = 'automation-sim-form';

        const input = document.createElement('input');
        input.type = 'text';
        input.id = 'automationSimInput';
        input.className = 'form-control form-control-sm';
        input.value = simInput;
        input.placeholder = `输入模拟${selectedLabel}内容（例如：${presets[0]}）`;
        input.addEventListener('input', event => {
            if (typeof App !== 'undefined' && App?.setAutomationSimInput) {
                App.setAutomationSimInput(event.target.value);
            }
        });
        input.addEventListener('keydown', event => {
            if (event.key === 'Enter') {
                event.preventDefault();
                if (typeof App !== 'undefined' && App?.runAutomationSimulation) {
                    App.runAutomationSimulation({ message: input.value });
                }
            }
        });
        formRow.appendChild(input);

        if (hasSessionListener) {
            const sessionLabel = document.createElement('label');
            sessionLabel.className = 'automation-sim-session-toggle';
            sessionLabel.title = '模拟用户正处于该通道的多轮对话等待状态（例如选书 1-5 或等图片）';
            const sessionCheck = document.createElement('input');
            sessionCheck.type = 'checkbox';
            sessionCheck.id = 'automationSimSessionToggle';
            sessionCheck.checked = simSessionActive;
            sessionCheck.addEventListener('change', event => {
                if (typeof App !== 'undefined' && App?.setAutomationSimSessionActive) {
                    App.setAutomationSimSessionActive(event.target.checked);
                }
            });
            const sessionText = document.createElement('span');
            sessionText.textContent = '模拟多轮会话中';
            sessionLabel.append(sessionCheck, sessionText);
            formRow.appendChild(sessionLabel);
        }

        const runBtn = document.createElement('button');
        runBtn.type = 'button';
        runBtn.id = 'automationSimRun';
        runBtn.className = 'btn btn-primary btn-sm';
        runBtn.disabled = simLoading;
        const runIcon = document.createElement('i');
        runIcon.className = simLoading ? 'bi bi-hourglass-split me-1' : 'bi bi-play-fill me-1';
        const runLabel = document.createElement('span');
        runLabel.textContent = simLoading ? '模拟中...' : '试跑轨迹';
        runBtn.append(runIcon, runLabel);
        runBtn.addEventListener('click', () => {
            if (typeof App !== 'undefined' && App?.runAutomationSimulation) {
                App.runAutomationSimulation({ message: input.value });
            }
        });
        formRow.appendChild(runBtn);

        if (simResult) {
            const clearBtn = document.createElement('button');
            clearBtn.type = 'button';
            clearBtn.id = 'automationSimClear';
            clearBtn.className = 'btn btn-surface btn-sm';
            clearBtn.textContent = '清除轨迹';
            clearBtn.addEventListener('click', () => {
                if (typeof App !== 'undefined' && App?.clearAutomationSimulation) {
                    App.clearAutomationSimulation();
                }
            });
            formRow.appendChild(clearBtn);
        }
        wrapper.appendChild(formRow);

        if (simError) {
            const errEl = document.createElement('div');
            errEl.className = 'automation-sim-verdict is-unhandled';
            errEl.textContent = simError;
            wrapper.appendChild(errEl);
        } else if (simResult && simResult.summary) {
            const summary = simResult.summary;
            const verdictClassMap = {
                stopped_by_plugin: 'is-stopped',
                reached_assistant: 'is-fallback',
                conditional_assistant: 'is-conditional',
                unhandled: 'is-unhandled',
            };
            const verdict = document.createElement('div');
            verdict.className = `automation-sim-verdict ${verdictClassMap[summary.outcome] || 'is-unhandled'}`;

            const verdictMain = document.createElement('div');
            verdictMain.className = 'automation-sim-verdict-main';
            const verdictIcon = document.createElement('i');
            verdictIcon.className = summary.outcome === 'stopped_by_plugin'
                ? 'bi bi-sign-stop-fill'
                : summary.outcome === 'reached_assistant'
                    ? 'bi bi-stars'
                    : 'bi bi-info-circle';
            const verdictText = document.createElement('strong');
            verdictText.textContent = summary.headline || '试跑完成';
            verdictMain.append(verdictIcon, verdictText);

            if (summary.using_draft_order || isDirty) {
                const draftTag = document.createElement('span');
                draftTag.className = 'automation-sim-draft-tag';
                draftTag.textContent = '基于草稿顺序';
                verdictMain.appendChild(draftTag);
            }

            const stats = document.createElement('div');
            stats.className = 'automation-sim-stats';
            stats.textContent = `旁路观察 ${Number(summary.observed_count || 0)} · 命中透传 ${Number(summary.continued_count || 0)} · 截断后未到达 ${Number(summary.blocked_count || 0)}`;
            verdict.append(verdictMain, stats);
            wrapper.appendChild(verdict);
        }

        mount.replaceChildren(wrapper);
    },

    renderAutomationPipelineHints(mount, hints = []) {
        if (!mount) return;
        if (!Array.isArray(hints) || !hints.length) {
            mount.replaceChildren();
            return;
        }
        const box = document.createElement('div');
        box.className = 'automation-pipeline-hints';
        hints.forEach(hint => {
            const item = document.createElement('div');
            item.className = `automation-pipeline-hint is-${hint.level === 'warning' ? 'warning' : 'info'}`;
            const icon = document.createElement('i');
            icon.className = hint.level === 'warning' ? 'bi bi-exclamation-triangle' : 'bi bi-lightbulb';
            const text = document.createElement('span');
            text.textContent = String(hint.message || '');
            item.append(icon, text);
            box.appendChild(item);
        });
        mount.replaceChildren(box);
    },

    applyAutomationTraceBadges(container, simResult) {
        if (!container || !simResult) return;
        const traceMap = simResult.trace_by_key || {};
        const messagePill = document.getElementById('automationPipelineMessagePill');
        if (messagePill) {
            const msg = String(simResult.message || '').trim();
            if (msg) {
                messagePill.textContent = `测试内容：「${msg}」`;
                messagePill.classList.remove('d-none');
            } else {
                messagePill.textContent = '测试内容：（空消息）';
                messagePill.classList.remove('d-none');
            }
        }

        const badgeMeta = {
            observed: { label: '已记录放行', cls: 'trace-observed' },
            stopped: { label: '命中并截断', cls: 'trace-stopped' },
            continued: { label: '命中并透传', cls: 'trace-continued' },
            not_matched: { label: '未命中规则', cls: 'trace-not-matched' },
            blocked: { label: '前方已截断（未到达）', cls: 'trace-blocked' },
            skipped: { label: '未启用 / 跳过', cls: 'trace-skipped' },
            uncertain: { label: '需运行时判定', cls: 'trace-uncertain' },
            fallback_hit: { label: '最终由 AI 助手接管', cls: 'trace-fallback-hit' },
            conditional: { label: '到达 AI 助手（条件限制）', cls: 'trace-conditional' },
        };

        const nodes = [
            ...container.querySelectorAll('.automation-observe-item'),
            ...container.querySelectorAll('.automation-route-step'),
            ...container.querySelectorAll('.automation-fallback-card'),
        ];
        nodes.forEach(node => {
            const key = node.dataset?.listenerKey;
            const entry = key ? traceMap[key] : null;
            if (!entry) return;
            const meta = badgeMeta[entry.status];
            if (!meta) return;
            node.classList.add(meta.cls);
            const slot = node.querySelector('.automation-trace-slot');
            if (!slot) return;
            const pill = document.createElement('div');
            pill.className = `automation-trace-note ${meta.cls}`;
            const labelStrong = document.createElement('strong');
            labelStrong.textContent = meta.label;
            const reasonSpan = document.createElement('span');
            reasonSpan.textContent = String(entry.reason || '');
            pill.append(labelStrong, reasonSpan);
            slot.replaceChildren(pill);
        });
    },

    _capabilityPopoverState: { id: null, kind: null, trigger: null, listenersBound: false },

    closeCapabilityPopovers(options = {}) {
        const popover = document.getElementById('capabilityFloatingPopover');
        const prevTrigger = this._capabilityPopoverState?.trigger;
        if (popover) {
            popover.classList.add('d-none');
            popover.replaceChildren();
        }
        if (prevTrigger) {
            prevTrigger.setAttribute('aria-expanded', 'false');
            prevTrigger.classList.remove('is-open');
        }
        this._capabilityPopoverState.id = null;
        this._capabilityPopoverState.kind = null;
        this._capabilityPopoverState.trigger = null;
        if (options.restoreFocus && prevTrigger?.isConnected) {
            prevTrigger.focus();
        }
    },

    ensureCapabilityPopover() {
        let popover = document.getElementById('capabilityFloatingPopover');
        if (!popover) {
            popover = document.createElement('div');
            popover.id = 'capabilityFloatingPopover';
            popover.className = 'llm-assoc-popover d-none';
            popover.setAttribute('role', 'dialog');
            popover.setAttribute('aria-modal', 'false');
            popover.tabIndex = -1;
            document.body.appendChild(popover);
        }
        if (!this._capabilityPopoverState.listenersBound) {
            this._capabilityPopoverState.listenersBound = true;
            document.addEventListener('click', event => {
                if (!this._capabilityPopoverState.id) return;
                const pop = document.getElementById('capabilityFloatingPopover');
                if (pop && pop.contains(event.target)) return;
                if (this._capabilityPopoverState.trigger?.contains(event.target)) return;
                this.closeCapabilityPopovers({ restoreFocus: false });
            });
            document.addEventListener('keydown', event => {
                if (event.key === 'Escape' && this._capabilityPopoverState.id) {
                    event.preventDefault();
                    this.closeCapabilityPopovers({ restoreFocus: true });
                }
            });
            window.addEventListener('resize', () => {
                if (this._capabilityPopoverState.id && this._capabilityPopoverState.trigger?.isConnected) {
                    this.positionCapabilityPopover(this._capabilityPopoverState.trigger);
                } else if (this._capabilityPopoverState.id) {
                    this.closeCapabilityPopovers({ restoreFocus: false });
                }
            });
            window.addEventListener('scroll', event => {
                if (!this._capabilityPopoverState.id) return;
                const pop = document.getElementById('capabilityFloatingPopover');
                if (pop && (event.target === pop || pop.contains(event.target))) return;
                this.closeCapabilityPopovers({ restoreFocus: false });
            }, true);
        }
        return popover;
    },

    positionCapabilityPopover(triggerEl) {
        const popover = document.getElementById('capabilityFloatingPopover');
        if (!popover || !triggerEl) return;
        const margin = 12;
        const gap = 8;
        const rect = triggerEl.getBoundingClientRect();
        const viewportW = window.innerWidth || document.documentElement.clientWidth || 1280;
        const viewportH = window.innerHeight || document.documentElement.clientHeight || 800;
        const mobileSheet = viewportW <= 576;
        const maxAllowedW = Math.max(240, viewportW - margin * 2);

        popover.style.maxWidth = `${mobileSheet ? maxAllowedW : Math.min(360, maxAllowedW)}px`;
        popover.style.width = mobileSheet ? `${maxAllowedW}px` : '';
        popover.style.maxHeight = mobileSheet ? `${Math.round(viewportH * 0.68)}px` : '';

        const popRect = popover.getBoundingClientRect();
        const width = mobileSheet ? maxAllowedW : (popRect.width || Math.min(340, maxAllowedW));
        const height = popRect.height || 220;

        let left = mobileSheet ? margin : rect.left;
        if (left + width > viewportW - margin) left = viewportW - margin - width;
        if (left < margin) left = margin;

        let top = rect.bottom + gap;
        if (top + height > viewportH - margin && rect.top - gap - height >= margin) {
            top = rect.top - gap - height;
        } else if (top + height > viewportH - margin) {
            top = Math.max(margin, viewportH - margin - height);
        }

        this.placeFloatingElement(popover, left, top);
    },

    openCapabilityChatsPopover(capability, triggerEl) {
        if (this._capabilityPopoverState.id === capability.id && this._capabilityPopoverState.kind === 'chats') {
            this.closeCapabilityPopovers({ restoreFocus: false });
            return;
        }
        this.closeCapabilityPopovers({ restoreFocus: false });
        const popover = this.ensureCapabilityPopover();
        const chats = Array.isArray(capability.assigned_chats) ? capability.assigned_chats : [];
        const displayName = capability.display_name || capability.id;

        popover.replaceChildren();
        popover.setAttribute('aria-label', `${displayName} 已授权聊天`);

        const header = document.createElement('div');
        header.className = 'llm-assoc-popover-header';
        const titleWrap = document.createElement('div');
        titleWrap.className = 'llm-assoc-popover-title';
        const titleEl = document.createElement('strong');
        titleEl.textContent = `${displayName} · 授权聊天`;
        const summaryEl = document.createElement('span');
        summaryEl.className = 'llm-assoc-popover-summary';
        const pushCount = Number(capability.push_chat_count || 0);
        summaryEl.textContent = pushCount
            ? `已授权 ${Number(capability.assigned_chat_count || 0)} 个 · 推送 ${pushCount} 个`
            : `已授权 ${Number(capability.assigned_chat_count || 0)} 个聊天`;
        titleWrap.append(titleEl, summaryEl);

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'llm-assoc-popover-close';
        closeBtn.setAttribute('aria-label', '关闭授权聊天');
        const closeIcon = document.createElement('i');
        closeIcon.className = 'bi bi-x-lg';
        closeIcon.setAttribute('aria-hidden', 'true');
        closeBtn.appendChild(closeIcon);
        closeBtn.addEventListener('click', () => this.closeCapabilityPopovers({ restoreFocus: true }));
        header.append(titleWrap, closeBtn);
        popover.appendChild(header);

        const list = document.createElement('div');
        list.className = 'llm-assoc-popover-list';
        if (chats.length) {
            chats.forEach(chat => {
                const itemBtn = document.createElement('button');
                itemBtn.type = 'button';
                itemBtn.className = 'llm-assoc-task-item';

                const main = document.createElement('div');
                main.className = 'llm-assoc-task-main';
                const nameRow = document.createElement('div');
                nameRow.className = 'llm-assoc-task-name-row';
                const nameEl = document.createElement('span');
                nameEl.className = 'llm-assoc-task-name';
                nameEl.textContent = chat.chat_name || `聊天 ${chat.user_id}`;
                nameEl.title = nameEl.textContent;
                nameRow.appendChild(nameEl);

                const typeTag = document.createElement('span');
                typeTag.className = 'llm-assoc-task-adv';
                typeTag.textContent = chat.is_group ? '群聊' : '私聊';
                nameRow.appendChild(typeTag);

                const subParts = [];
                if (chat.assigned) subParts.push(chat.is_group ? (chat.require_mention ? '群聊需 @' : '群聊直接触发') : '已启用');
                if (chat.push_enabled) subParts.push('接收推送');
                if (!chat.listening_enabled) subParts.push('监听已暂停');
                const subEl = document.createElement('span');
                subEl.className = 'llm-assoc-task-sub';
                subEl.textContent = subParts.join(' · ') || '已授权';
                main.append(nameRow, subEl);

                const side = document.createElement('div');
                side.className = 'llm-assoc-task-side';
                if (chat.push_enabled) {
                    const pushBadge = document.createElement('span');
                    pushBadge.className = 'llm-assoc-role-badge is-both';
                    pushBadge.textContent = '推送';
                    side.appendChild(pushBadge);
                }
                const goIcon = document.createElement('i');
                goIcon.className = 'bi bi-box-arrow-up-right llm-assoc-task-edit-icon';
                goIcon.setAttribute('aria-hidden', 'true');
                side.appendChild(goIcon);

                itemBtn.append(main, side);
                itemBtn.addEventListener('click', () => App.openCapabilityChatPolicy(chat.user_id, chat.chat_name));
                list.appendChild(itemBtn);
            });
        } else {
            const empty = document.createElement('div');
            empty.className = 'llm-assoc-popover-empty';
            empty.textContent = '暂无聊天明细，点击下方按钮管理分配。';
            list.appendChild(empty);
        }
        popover.appendChild(list);

        const footer = document.createElement('div');
        footer.className = 'llm-assoc-popover-footer';
        const manageBtn = document.createElement('button');
        manageBtn.type = 'button';
        manageBtn.className = 'llm-assoc-jump-btn';
        const btnText = document.createElement('span');
        btnText.textContent = '批量分配聊天';
        const btnIcon = document.createElement('i');
        btnIcon.className = 'bi bi-arrow-right';
        btnIcon.setAttribute('aria-hidden', 'true');
        manageBtn.append(btnText, btnIcon);
        manageBtn.addEventListener('click', () => App.showCapabilityAssignments(capability.id));
        footer.appendChild(manageBtn);
        popover.appendChild(footer);

        this._capabilityPopoverState.id = capability.id;
        this._capabilityPopoverState.kind = 'chats';
        this._capabilityPopoverState.trigger = triggerEl || null;
        if (triggerEl) {
            triggerEl.setAttribute('aria-expanded', 'true');
            triggerEl.classList.add('is-open');
        }
        popover.classList.remove('d-none');
        this.positionCapabilityPopover(triggerEl);
    },

    openCapabilityModelsPopover(capability, triggerEl, mappings = null) {
        if (this._capabilityPopoverState.id === capability.id && this._capabilityPopoverState.kind === 'models') {
            this.closeCapabilityPopovers({ restoreFocus: false });
            return;
        }
        this.closeCapabilityPopovers({ restoreFocus: false });
        const popover = this.ensureCapabilityPopover();
        const tasks = Object.entries(capability.llm_tasks || {}).sort(([, left], [, right]) => (
            (Number(left?.order) || 500) - (Number(right?.order) || 500)
        ));
        const ownerMappings = mappings?.[capability.id] || {};
        const displayName = capability.display_name || capability.id;

        popover.replaceChildren();
        popover.setAttribute('aria-label', `${displayName} 模型任务`);

        const header = document.createElement('div');
        header.className = 'llm-assoc-popover-header';
        const titleWrap = document.createElement('div');
        titleWrap.className = 'llm-assoc-popover-title';
        const titleEl = document.createElement('strong');
        titleEl.textContent = `${displayName} · 模型任务`;
        const summaryEl = document.createElement('span');
        summaryEl.className = 'llm-assoc-popover-summary';
        summaryEl.textContent = `共声明 ${tasks.length} 项模型调用任务`;
        titleWrap.append(titleEl, summaryEl);

        const closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'llm-assoc-popover-close';
        closeBtn.setAttribute('aria-label', '关闭模型任务');
        const closeIcon = document.createElement('i');
        closeIcon.className = 'bi bi-x-lg';
        closeIcon.setAttribute('aria-hidden', 'true');
        closeBtn.appendChild(closeIcon);
        closeBtn.addEventListener('click', () => this.closeCapabilityPopovers({ restoreFocus: true }));
        header.append(titleWrap, closeBtn);
        popover.appendChild(header);

        const list = document.createElement('div');
        list.className = 'llm-assoc-popover-list';
        tasks.forEach(([taskId, meta]) => {
            const route = ownerMappings[taskId];
            const primary = route && typeof route === 'object' ? String(route.primary || '').trim() : '';
            const itemBtn = document.createElement('button');
            itemBtn.type = 'button';
            itemBtn.className = 'llm-assoc-task-item';

            const main = document.createElement('div');
            main.className = 'llm-assoc-task-main';
            const nameRow = document.createElement('div');
            nameRow.className = 'llm-assoc-task-name-row';
            const nameEl = document.createElement('span');
            nameEl.className = 'llm-assoc-task-name';
            nameEl.textContent = meta?.label || taskId;
            nameRow.appendChild(nameEl);
            if (meta?.advanced) {
                const adv = document.createElement('span');
                adv.className = 'llm-assoc-task-adv';
                adv.textContent = '高级';
                nameRow.appendChild(adv);
            }
            const subEl = document.createElement('span');
            subEl.className = 'llm-assoc-task-sub';
            subEl.textContent = meta?.description || `${capability.id}.${taskId}`;
            subEl.title = subEl.textContent;
            main.append(nameRow, subEl);

            const side = document.createElement('div');
            side.className = 'llm-assoc-task-side';
            const modelBadge = document.createElement('span');
            modelBadge.className = `llm-assoc-role-badge ${primary ? 'is-primary' : 'is-fallback'}`;
            modelBadge.textContent = primary || '未绑定';
            side.appendChild(modelBadge);
            const editIcon = document.createElement('i');
            editIcon.className = 'bi bi-pencil-square llm-assoc-task-edit-icon';
            editIcon.setAttribute('aria-hidden', 'true');
            side.appendChild(editIcon);

            itemBtn.append(main, side);
            itemBtn.addEventListener('click', () => {
                this.closeCapabilityPopovers({ restoreFocus: false });
                window.LLMManager?.jumpToMappingsForOwner(capability.id, taskId);
            });
            list.appendChild(itemBtn);
        });
        popover.appendChild(list);

        const footer = document.createElement('div');
        footer.className = 'llm-assoc-popover-footer';
        const jumpBtn = document.createElement('button');
        jumpBtn.type = 'button';
        jumpBtn.className = 'llm-assoc-jump-btn';
        const btnText = document.createElement('span');
        btnText.textContent = '在任务路由中配置模型与提示词';
        const btnIcon = document.createElement('i');
        btnIcon.className = 'bi bi-arrow-right';
        btnIcon.setAttribute('aria-hidden', 'true');
        jumpBtn.append(btnText, btnIcon);
        jumpBtn.addEventListener('click', () => {
            this.closeCapabilityPopovers({ restoreFocus: false });
            window.LLMManager?.jumpToMappingsForOwner(capability.id);
        });
        footer.appendChild(jumpBtn);
        popover.appendChild(footer);

        this._capabilityPopoverState.id = capability.id;
        this._capabilityPopoverState.kind = 'models';
        this._capabilityPopoverState.trigger = triggerEl || null;
        if (triggerEl) {
            triggerEl.setAttribute('aria-expanded', 'true');
            triggerEl.classList.add('is-open');
        }
        popover.classList.remove('d-none');
        this.positionCapabilityPopover(triggerEl);
    },

    renderCapabilityDetailView(container, data, listenersData = null) {
        if (!container) return;
        container.replaceChildren();
        const cap = data?.capability || {};
        const listeners = Array.isArray(listenersData?.listeners) ? listenersData.listeners : [];
        const llmTasks = Object.entries(cap.llm_tasks || {});
        const statusLabel = cap.status === 'running' ? '运行中' : cap.status === 'disabled' ? '已停用' : '需检查';
        const statusClass = cap.status === 'running' ? 'is-running' : cap.status === 'disabled' ? 'is-disabled' : 'is-error';

        const shell = document.createElement('div');
        shell.className = 'capability-detail-shell';

        // Summary header
        const head = document.createElement('div');
        head.className = 'capability-detail-head';
        const iconWrap = document.createElement('span');
        iconWrap.className = 'capability-icon';
        const iconEl = document.createElement('i');
        iconEl.className = `bi ${cap.icon || 'bi-puzzle'}`;
        iconWrap.appendChild(iconEl);

        const headInfo = document.createElement('div');
        headInfo.className = 'capability-detail-title';
        const titleRow = document.createElement('div');
        titleRow.className = 'd-flex align-items-center gap-2 flex-wrap';
        const h6 = document.createElement('h6');
        h6.textContent = cap.display_name || cap.id || '未知插件';
        const statusSpan = document.createElement('span');
        statusSpan.className = `capability-status ${statusClass}`;
        const dot = document.createElement('span');
        statusSpan.append(dot, document.createTextNode(statusLabel));
        titleRow.append(h6, statusSpan);

        const sub = document.createElement('div');
        sub.className = 'capability-internal-id';
        sub.textContent = `${cap.id || ''} · v${cap.version || '1.0'}${cap.author ? ` · 作者 ${cap.author}` : ''}`;

        const desc = document.createElement('p');
        desc.className = 'capability-detail-desc';
        desc.textContent = cap.description || '暂无功能说明';

        headInfo.append(titleRow, sub, desc);
        head.append(iconWrap, headInfo);
        shell.appendChild(head);

        if (cap.last_error) {
            const errBox = document.createElement('div');
            errBox.className = 'capability-detail-error';
            const errIcon = document.createElement('i');
            errIcon.className = 'bi bi-exclamation-triangle-fill';
            const errText = document.createElement('span');
            errText.textContent = `加载错误：${cap.last_error}`;
            errBox.append(errIcon, errText);
            shell.appendChild(errBox);
        }

        // Fact grid
        const factsGrid = document.createElement('div');
        factsGrid.className = 'capability-detail-facts';
        const facts = [
            ['所属分类', cap.category_label || cap.category || '其他'],
            ['授权聊天', `${Number(cap.assigned_chat_count || 0)} 个`],
            ['推送对象', (cap.features || []).includes('push') ? `${Number(cap.push_chat_count || 0)} 个` : '不支持推送'],
            ['默认配置项', `${Number(cap.settings_count || 0)} 项`],
            ['聊天独立覆盖', `${Number(cap.chat_override_count || 0)} 个聊天`],
            ['监听通道', `${Number(cap.listener_count || listeners.length || 0)} 个`],
        ];
        facts.forEach(([label, val]) => {
            const cell = document.createElement('div');
            cell.className = 'capability-detail-fact';
            const labelEl = document.createElement('small');
            labelEl.textContent = label;
            const valEl = document.createElement('strong');
            valEl.textContent = val;
            cell.append(labelEl, valEl);
            factsGrid.appendChild(cell);
        });
        shell.appendChild(factsGrid);

        if (listeners.length) {
            const sec = document.createElement('div');
            sec.className = 'capability-detail-section';
            const secTitle = document.createElement('h6');
            secTitle.textContent = `消息监听器 (${listeners.length})`;
            const list = document.createElement('div');
            list.className = 'capability-detail-chips';
            listeners.forEach(item => {
                const chip = document.createElement('span');
                chip.className = 'capability-detail-chip';
                const ev = item.event_type || item.event || '';
                const fn = item.handler_name || item.function || item.id || '';
                chip.textContent = fn ? `${ev} → ${fn}` : String(ev);
                list.appendChild(chip);
            });
            sec.append(secTitle, list);
            shell.appendChild(sec);
        }

        if (llmTasks.length) {
            const sec = document.createElement('div');
            sec.className = 'capability-detail-section';
            const secTitle = document.createElement('h6');
            secTitle.textContent = `模型调用任务 (${llmTasks.length})`;
            const list = document.createElement('div');
            list.className = 'capability-detail-chips';
            llmTasks.forEach(([taskId, meta]) => {
                const chip = document.createElement('span');
                chip.className = 'capability-detail-chip';
                chip.textContent = `${meta?.label || taskId} (${taskId})`;
                list.appendChild(chip);
            });
            sec.append(secTitle, list);
            shell.appendChild(sec);
        }

        const rawDetails = document.createElement('details');
        rawDetails.className = 'capability-detail-raw';
        const rawSummary = document.createElement('summary');
        rawSummary.textContent = '查看原始元数据 JSON';
        const rawToolbar = document.createElement('div');
        rawToolbar.className = 'capability-detail-raw-actions';
        const copyBtn = document.createElement('button');
        copyBtn.type = 'button';
        copyBtn.className = 'btn btn-sm btn-outline-secondary';
        copyBtn.textContent = '复制 JSON';
        const rawJsonText = JSON.stringify({ capability: cap, listeners }, null, 2);
        copyBtn.addEventListener('click', () => {
            navigator.clipboard?.writeText(rawJsonText).then(() => {
                UI.showSuccess('已复制 JSON');
            }).catch(() => {
                UI.showError('复制失败，请手动选中复制');
            });
        });
        rawToolbar.appendChild(copyBtn);
        const pre = document.createElement('pre');
        pre.id = 'pluginDetailsJson';
        pre.className = 'm-0 p-3 rounded small';
        pre.textContent = rawJsonText;
        rawDetails.append(rawSummary, rawToolbar, pre);
        shell.appendChild(rawDetails);

        container.appendChild(shell);
    },

    renderCapabilityAssignmentsEditor(container, data, options = {}) {
        container.replaceChildren();
        const pushSupported = Boolean(data?.push_supported);
        const rawChats = Array.isArray(data?.chats) ? data.chats : [];
        const items = rawChats.map(chat => ({
            user_id: Number(chat.user_id),
            chat_name: String(chat.chat_name || ''),
            is_group: Boolean(chat.is_group),
            listening_enabled: Boolean(chat.listening_enabled),
            assigned: Boolean(chat.assigned),
            require_mention: Boolean(chat.is_group && chat.require_mention),
            push_enabled: Boolean(pushSupported && chat.push_enabled),
            origAssigned: Boolean(chat.assigned),
            origMention: Boolean(chat.is_group && chat.require_mention),
            origPush: Boolean(pushSupported && chat.push_enabled),
        }));

        const filterState = { query: '', mode: 'all' };
        const state = {
            saving: false,
            onDirtyChange: null,
            isDirty: () => items.some(item => (
                item.assigned !== item.origAssigned
                || item.require_mention !== item.origMention
                || item.push_enabled !== item.origPush
            )),
            getChangedItems: () => items
                .filter(item => (
                    item.assigned !== item.origAssigned
                    || item.require_mention !== item.origMention
                    || item.push_enabled !== item.origPush
                ))
                .map(item => ({
                    user_id: item.user_id,
                    assigned: item.assigned,
                    require_mention: item.require_mention,
                    push_enabled: item.push_enabled,
                })),
        };

        const shell = document.createElement('div');
        shell.className = 'cap-assign-shell';

        // Top controls
        const topBar = document.createElement('div');
        topBar.className = 'cap-assign-toolbar';

        const searchWrap = document.createElement('div');
        searchWrap.className = 'cap-assign-search';
        const searchIcon = document.createElement('i');
        searchIcon.className = 'bi bi-search';
        const searchInput = document.createElement('input');
        searchInput.type = 'search';
        searchInput.className = 'form-control form-control-sm';
        searchInput.placeholder = '搜索聊天名称…';
        searchInput.setAttribute('aria-label', '搜索聊天名称');
        searchWrap.append(searchIcon, searchInput);

        const filterGroup = document.createElement('div');
        filterGroup.className = 'cap-assign-filters';
        const filterDefs = [
            ['all', '全部'],
            ['assigned', '已授权'],
            ['unassigned', '未授权'],
            ['group', '群聊'],
            ['user', '私聊'],
        ];
        const filterButtons = [];
        filterDefs.forEach(([mode, label]) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = `capability-filter ${mode === 'all' ? 'active' : ''}`;
            btn.textContent = label;
            btn.addEventListener('click', () => {
                filterState.mode = mode;
                filterButtons.forEach(b => b.classList.toggle('active', b === btn));
                renderRows();
            });
            filterButtons.push(btn);
            filterGroup.appendChild(btn);
        });

        topBar.append(searchWrap, filterGroup);
        shell.appendChild(topBar);

        // Summary + bulk actions bar
        const summaryBar = document.createElement('div');
        summaryBar.className = 'cap-assign-summary-bar';
        const summaryText = document.createElement('span');
        summaryText.className = 'cap-assign-summary-text';
        const bulkActions = document.createElement('div');
        bulkActions.className = 'cap-assign-bulk-actions';

        const selectVisibleBtn = document.createElement('button');
        selectVisibleBtn.type = 'button';
        selectVisibleBtn.className = 'btn btn-sm btn-outline-secondary';
        selectVisibleBtn.textContent = '全选当前';

        const clearVisibleBtn = document.createElement('button');
        clearVisibleBtn.type = 'button';
        clearVisibleBtn.className = 'btn btn-sm btn-outline-secondary';
        clearVisibleBtn.textContent = '取消当前';

        const manageChatsBtn = document.createElement('button');
        manageChatsBtn.type = 'button';
        manageChatsBtn.className = 'btn btn-sm btn-link p-0 cap-assign-manage-link';
        manageChatsBtn.textContent = '前往聊天管理';
        manageChatsBtn.addEventListener('click', () => options.onManageChats?.());

        bulkActions.append(selectVisibleBtn, clearVisibleBtn, manageChatsBtn);
        summaryBar.append(summaryText, bulkActions);
        shell.appendChild(summaryBar);

        const listEl = document.createElement('div');
        listEl.className = 'cap-assign-list';
        shell.appendChild(listEl);

        const matchesFilter = item => {
            const q = filterState.query.trim().toLowerCase();
            if (q && !item.chat_name.toLowerCase().includes(q)) return false;
            if (filterState.mode === 'assigned') return item.assigned || item.push_enabled;
            if (filterState.mode === 'unassigned') return !item.assigned && !item.push_enabled;
            if (filterState.mode === 'group') return item.is_group;
            if (filterState.mode === 'user') return !item.is_group;
            return true;
        };

        const updateSummary = () => {
            const assignedCount = items.filter(i => i.assigned).length;
            const changedCount = state.getChangedItems().length;
            summaryText.textContent = changedCount
                ? `已授权 ${assignedCount} / ${items.length} 个聊天 · 有 ${changedCount} 项待保存`
                : `已授权 ${assignedCount} / ${items.length} 个聊天`;
            state.onDirtyChange?.();
        };

        const renderRows = () => {
            listEl.replaceChildren();
            const visible = items.filter(matchesFilter);
            if (!items.length) {
                const empty = document.createElement('div');
                empty.className = 'cap-assign-empty';
                empty.textContent = '暂无已管理的聊天，请先前往「聊天管理」添加。';
                listEl.appendChild(empty);
                updateSummary();
                return;
            }
            if (!visible.length) {
                const empty = document.createElement('div');
                empty.className = 'cap-assign-empty';
                empty.textContent = '没有匹配当前筛选条件的聊天。';
                listEl.appendChild(empty);
                updateSummary();
                return;
            }

            visible.forEach(item => {
                const row = document.createElement('div');
                row.className = `cap-assign-row ${item.assigned ? 'is-assigned' : ''}`;

                const main = document.createElement('div');
                main.className = 'cap-assign-chat-info';
                const nameEl = document.createElement('strong');
                nameEl.textContent = item.chat_name;
                nameEl.title = item.chat_name;
                const metaEl = document.createElement('span');
                metaEl.className = 'cap-assign-chat-meta';
                metaEl.textContent = `${item.is_group ? '群聊' : '私聊'}${item.listening_enabled ? '' : ' · 监听已暂停'}`;
                main.append(nameEl, metaEl);

                const controls = document.createElement('div');
                controls.className = 'cap-assign-row-controls';

                const assignLabel = document.createElement('label');
                assignLabel.className = 'form-check form-switch cap-assign-switch';
                const assignInput = document.createElement('input');
                assignInput.type = 'checkbox';
                assignInput.className = 'form-check-input';
                assignInput.checked = item.assigned;
                const assignText = document.createElement('span');
                assignText.textContent = '启用';
                assignLabel.append(assignInput, assignText);
                controls.appendChild(assignLabel);

                let mentionInput = null;
                if (item.is_group) {
                    const mentionLabel = document.createElement('label');
                    mentionLabel.className = 'form-check cap-assign-check';
                    mentionInput = document.createElement('input');
                    mentionInput.type = 'checkbox';
                    mentionInput.className = 'form-check-input';
                    mentionInput.checked = item.require_mention;
                    mentionInput.disabled = !item.assigned;
                    const mentionText = document.createElement('span');
                    mentionText.textContent = '需 @ 机器人';
                    mentionLabel.append(mentionInput, mentionText);
                    controls.appendChild(mentionLabel);

                    mentionInput.addEventListener('change', () => {
                        item.require_mention = mentionInput.checked;
                        updateSummary();
                    });
                }

                assignInput.addEventListener('change', () => {
                    item.assigned = assignInput.checked;
                    if (!item.assigned) {
                        item.require_mention = false;
                    } else if (item.is_group && !item.origAssigned && !item.require_mention) {
                        // Default new group grants to require @ unless user toggles it off.
                        item.require_mention = true;
                    }
                    if (mentionInput) {
                        mentionInput.checked = item.require_mention;
                        mentionInput.disabled = !item.assigned;
                    }
                    row.classList.toggle('is-assigned', item.assigned);
                    updateSummary();
                });

                if (pushSupported) {
                    const pushLabel = document.createElement('label');
                    pushLabel.className = 'form-check cap-assign-check';
                    const pushInput = document.createElement('input');
                    pushInput.type = 'checkbox';
                    pushInput.className = 'form-check-input';
                    pushInput.checked = item.push_enabled;
                    const pushText = document.createElement('span');
                    pushText.textContent = '推送';
                    pushLabel.append(pushInput, pushText);
                    controls.appendChild(pushLabel);
                    pushInput.addEventListener('change', () => {
                        item.push_enabled = pushInput.checked;
                        updateSummary();
                    });
                }

                row.append(main, controls);
                listEl.appendChild(row);
            });
            updateSummary();
        };

        selectVisibleBtn.addEventListener('click', () => {
            items.filter(matchesFilter).forEach(item => {
                if (!item.assigned) {
                    item.assigned = true;
                    if (item.is_group && !item.origAssigned) item.require_mention = true;
                }
            });
            renderRows();
        });

        clearVisibleBtn.addEventListener('click', () => {
            items.filter(matchesFilter).forEach(item => {
                item.assigned = false;
                item.require_mention = false;
            });
            renderRows();
        });

        searchInput.addEventListener('input', this.debounce(() => {
            filterState.query = searchInput.value;
            renderRows();
        }, 100));

        container.appendChild(shell);
        renderRows();
        return state;
    },

    renderCapabilitiesList(capabilities, containerId = 'pluginsList', options = {}) {
        const container = document.getElementById(containerId);
        if (!container) return;

        const automations = (capabilities || []).filter(item => !item.featured);
        if (automations.length === 0) {
            container.innerHTML = '<div class="empty-state-panel"><i class="bi bi-puzzle"></i><h3>暂无插件能力</h3><p>发现的插件会显示在这里。</p></div>';
            return;
        }

        const filterState = {
            query: String(options.filter?.query || ''),
            category: String(options.filter?.category || 'all'),
            status: String(options.filter?.status || 'all'),
        };
        const mappings = options.mappings || null;

        // Deduplicate category filters by label so two categories never render duplicate buttons.
        const categoryMap = new Map();
        automations.forEach(item => {
            const label = String(item.category_label || item.category || '其他');
            if (!categoryMap.has(label)) {
                categoryMap.set(label, { label, ids: new Set([item.category]) });
            } else {
                categoryMap.get(label).ids.add(item.category);
            }
        });
        const categoryGroups = [...categoryMap.values()];
        const validCategoryKeys = new Set(['all', ...categoryGroups.map(g => g.label)]);
        if (!validCategoryKeys.has(filterState.category)) {
            const matchedById = categoryGroups.find(g => g.ids.has(filterState.category));
            filterState.category = matchedById ? matchedById.label : 'all';
        }

        const capabilityMap = new Map(automations.map(item => [item.id, item]));
        const cards = automations.map(info => {
            const name = info.id;
            const isEnabled = info.enabled;
            const statusLabel = info.status === 'running' ? '运行中' : info.status === 'disabled' ? '已停用' : '需检查';
            const statusClass = info.status === 'running' ? 'is-running' : info.status === 'disabled' ? 'is-disabled' : 'is-error';
            const categoryLabel = String(info.category_label || '其他');
            const assignedCount = Number(info.assigned_chat_count || 0);
            const pushCount = Number(info.push_chat_count || 0);
            const llmTaskCount = Number(info.llm_task_count ?? Object.keys(info.llm_tasks || {}).length);
            const hasChatBindings = assignedCount > 0 || pushCount > 0;
            const chatMetricHtml = hasChatBindings
                ? `<button type="button" class="capability-metric-btn capability-chats-trigger" aria-haspopup="dialog" aria-expanded="false" title="查看已授权的聊天与推送接收对象"><strong>${assignedCount}</strong> 个聊天${pushCount ? ` · 推送 ${pushCount}` : ''}<i class="bi bi-chevron-down" aria-hidden="true"></i></button>`
                : `<span><strong>0</strong> 个聊天</span>`;
            const llmMetricHtml = llmTaskCount > 0
                ? `<button type="button" class="capability-metric-btn capability-models-trigger" aria-haspopup="dialog" aria-expanded="false" title="查看该插件调用的模型任务"><strong>${llmTaskCount}</strong> 个模型任务<i class="bi bi-chevron-down" aria-hidden="true"></i></button>`
                : '';
            const errorBannerHtml = info.status === 'error'
                ? `<div class="capability-error-banner" role="alert"><i class="bi bi-exclamation-triangle-fill" aria-hidden="true"></i><span title="${this.escapeHtml(info.last_error || '插件未能正常加载')}">${this.escapeHtml(info.last_error || '插件已启用但未能加载，请检查运行日志或重试')}</span><button type="button" class="capability-error-retry">重试</button></div>`
                : '';

            return `
                <article class="capability-card ${statusClass}" data-capability-id="${this.escapeHtml(name)}" data-category="${this.escapeHtml(categoryLabel)}" data-status="${this.escapeHtml(info.status || 'running')}" data-search="${this.escapeHtml(`${info.display_name} ${info.internal_name} ${info.description} ${categoryLabel}`.toLowerCase())}">
                    <div class="capability-card-head">
                        <div class="capability-icon"><i class="bi ${this.escapeHtml(info.icon || 'bi-lightning-charge')}"></i></div>
                        <div class="capability-heading">
                            <div class="d-flex align-items-center gap-2 flex-wrap">
                                <h3>${this.escapeHtml(info.display_name || name)}</h3>
                                <span class="capability-status ${statusClass}"><span></span>${statusLabel}</span>
                            </div>
                            <div class="capability-internal-id">${this.escapeHtml(name)} · v${this.escapeHtml(info.version || '1.0')}</div>
                        </div>
                        <div class="form-check form-switch capability-enable">
                            <input class="form-check-input capability-toggle" type="checkbox" role="switch"
                                ${isEnabled ? 'checked' : ''} aria-label="启用 ${this.escapeHtml(info.display_name || name)}">
                        </div>
                    </div>
                    <p class="capability-description">${this.escapeHtml(info.description || '暂无功能说明')}</p>
                    ${errorBannerHtml}
                    <div class="capability-metrics">
                        ${chatMetricHtml}
                        ${llmMetricHtml}
                        <span><strong>${Number(info.settings_count || 0)}</strong> 项设置</span>
                        <span>${this.escapeHtml(categoryLabel)}</span>
                    </div>
                    <div class="capability-actions">
                        <button class="btn btn-quiet-accent btn-sm capability-configure" ${info.configurable ? '' : 'disabled'}>
                            <i class="bi bi-sliders me-1"></i>默认配置
                        </button>
                        <button class="btn btn-light border btn-sm capability-assign">
                            <i class="bi bi-chat-square-text me-1"></i>分配聊天
                        </button>
                        ${info.management_url ? `<a class="btn btn-light border btn-sm" href="${this.escapeHtml(info.management_url)}">核对记录</a>` : ''}
                        <div class="dropdown ms-auto">
                            <button class="btn btn-light border btn-sm" data-bs-toggle="dropdown" aria-label="更多操作"><i class="bi bi-three-dots"></i></button>
                            <ul class="dropdown-menu dropdown-menu-end">
                                <li><button class="dropdown-item capability-routes"><i class="bi bi-diagram-3 me-2"></i>查看执行顺序</button></li>
                                <li><button class="dropdown-item capability-reload"><i class="bi bi-arrow-clockwise me-2"></i>重新加载</button></li>
                                <li><button class="dropdown-item capability-details"><i class="bi bi-code-square me-2"></i>开发者详情</button></li>
                            </ul>
                        </div>
                    </div>
                </article>
            `;
        }).join('');

        const filters = categoryGroups.map(group => `
            <button type="button" class="capability-filter ${filterState.category === group.label ? 'active' : ''}" data-capability-filter="${this.escapeHtml(group.label)}">${this.escapeHtml(group.label)}</button>
        `).join('');

        const newHtml = `
            <div class="capability-toolbar">
                <div class="capability-toolbar-left">
                    <div class="capability-search"><i class="bi bi-search"></i><input id="capabilitySearch" type="search" placeholder="搜索插件名称或说明" value="${this.escapeHtml(filterState.query)}"></div>
                    <select class="form-select form-select-sm capability-status-filter" id="capabilityStatusFilter" aria-label="按运行状态筛选">
                        <option value="all" ${filterState.status === 'all' ? 'selected' : ''}>全部状态</option>
                        <option value="running" ${filterState.status === 'running' ? 'selected' : ''}>运行中</option>
                        <option value="disabled" ${filterState.status === 'disabled' ? 'selected' : ''}>已停用</option>
                        <option value="error" ${filterState.status === 'error' ? 'selected' : ''}>需检查</option>
                    </select>
                </div>
                <div class="capability-filters"><button type="button" class="capability-filter ${filterState.category === 'all' ? 'active' : ''}" data-capability-filter="all">全部</button>${filters}</div>
            </div>
            <div class="capability-grid" id="capabilityGrid">${cards}</div>
            <div class="empty-state-panel capability-filter-empty d-none" id="capabilityFilterEmpty">
                <i class="bi bi-search"></i>
                <h3>没有匹配的插件</h3>
                <p>调整搜索词、运行状态或分类筛选后重试。</p>
                <button type="button" class="btn btn-outline-primary btn-sm mt-2" id="capabilityResetFilter">清空筛选</button>
            </div>
        `;

        container.innerHTML = newHtml;

        container.querySelectorAll('.capability-card').forEach(card => {
            const capabilityId = card.dataset.capabilityId;
            const info = capabilityMap.get(capabilityId);
            card.querySelector('.capability-toggle')?.addEventListener('change', event => {
                App.togglePlugin(capabilityId, event.target.checked, { toggleInput: event.target });
            });
            card.querySelector('.capability-chats-trigger')?.addEventListener('click', event => {
                event.preventDefault();
                event.stopPropagation();
                if (info) this.openCapabilityChatsPopover(info, event.currentTarget);
            });
            card.querySelector('.capability-models-trigger')?.addEventListener('click', event => {
                event.preventDefault();
                event.stopPropagation();
                if (info) this.openCapabilityModelsPopover(info, event.currentTarget, mappings);
            });
            card.querySelector('.capability-error-retry')?.addEventListener('click', () => App.reloadPlugin(capabilityId));
            card.querySelector('.capability-configure')?.addEventListener('click', () => App.showPluginSettings(capabilityId));
            card.querySelector('.capability-assign')?.addEventListener('click', () => App.showCapabilityAssignments(capabilityId));
            card.querySelector('.capability-routes')?.addEventListener('click', () => App.jumpToPluginRoutes(capabilityId));
            card.querySelector('.capability-reload')?.addEventListener('click', () => App.reloadPlugin(capabilityId));
            card.querySelector('.capability-details')?.addEventListener('click', () => App.showPluginDetails(capabilityId));
        });

        const applyFilters = () => {
            this.closeCapabilityPopovers({ restoreFocus: false });
            const query = (document.getElementById('capabilitySearch')?.value || '').trim().toLowerCase();
            const status = document.getElementById('capabilityStatusFilter')?.value || 'all';
            const active = container.querySelector('.capability-filter.active')?.dataset.capabilityFilter || 'all';
            window.App?.setAutomationLibraryFilter?.({ query, category: active, status });
            let visibleCount = 0;
            container.querySelectorAll('.capability-card').forEach(card => {
                const categoryMatch = active === 'all' || card.dataset.category === active;
                const statusMatch = status === 'all' || card.dataset.status === status;
                const searchMatch = !query || (card.dataset.search || '').includes(query);
                const visible = categoryMatch && statusMatch && searchMatch;
                card.classList.toggle('d-none', !visible);
                if (visible) visibleCount += 1;
            });
            document.getElementById('capabilityFilterEmpty')?.classList.toggle('d-none', visibleCount > 0);
        };
        document.getElementById('capabilitySearch')?.addEventListener('input', this.debounce(applyFilters, 120));
        document.getElementById('capabilityStatusFilter')?.addEventListener('change', applyFilters);
        document.getElementById('capabilityResetFilter')?.addEventListener('click', () => App.clearAutomationLibraryFilter());
        container.querySelectorAll('.capability-filter').forEach(button => {
            button.addEventListener('click', () => {
                container.querySelectorAll('.capability-filter').forEach(item => item.classList.remove('active'));
                button.classList.add('active');
                applyFilters();
            });
        });
        applyFilters();
    },

    renderUsersList(users) {
        const lists = [
            document.getElementById('usersList'),
            document.getElementById('usersListMobile')
        ].filter(Boolean);
        if (!lists.length) return;

        const html = (!users || users.length === 0)
            ? `
                <div class="chat-picker-empty">
                    <i class="bi bi-search"></i>
                    <span>没有符合当前条件的聊天</span>
                </div>
            `
            : users.map(u => {
                const userId = Number(u.id) || null;
                const isActive = u.is_listening;
                const listeningEnabled = u.listening_enabled !== false;
                const isConfigured = u.has_permission_config;
                const isSelected = window.App.currentThreadName === u.chat_name;
                const chatTypeIcon = u.is_group ? 'bi-people' : 'bi-person';
                const chatTypeLabel = u.is_group ? '群聊' : '私聊';
                const aiHint = isConfigured
                    ? (u.assistant_enabled === true ? ' · AI 开' : u.assistant_enabled === false ? ' · AI 关' : '')
                    : ' · 待管理';
                const safeChatName = this.escapeHtml(u.chat_name);
                const statusClass = isActive ? 'active' : (listeningEnabled ? 'waiting' : 'paused');
                const statusLabel = isActive ? '监听中' : (listeningEnabled ? '等待连接' : '已暂停');

                return `
                    <button type="button" class="chat-picker-item ${isSelected ? 'active' : ''}"
                        data-chat-select aria-current="${isSelected ? 'true' : 'false'}"
                        data-user-id="${userId || ''}" data-chatname="${safeChatName}">
                        <span class="chat-picker-item-icon"><i class="bi ${chatTypeIcon}"></i></span>
                        <span class="chat-picker-item-copy">
                            <strong>${safeChatName}</strong>
                            <small>${chatTypeLabel}${aiHint}</small>
                        </span>
                        <span class="chat-picker-status ${statusClass}" title="${statusLabel}"><i></i><span>${statusLabel}</span></span>
                    </button>
                `;
            }).join('');

        lists.forEach(list => {
            list.innerHTML = html;
            list.querySelectorAll('[data-chat-select]').forEach(item => {
                item.addEventListener('click', () => {
                    const userId = Number(item.dataset.userId) || null;
                    window.App.selectUser(item.dataset.chatname, userId);
                });
            });
        });
    },

    bindManagedChatPicker() {
        const picker = document.getElementById('chatPicker');
        if (!picker || picker.dataset.bound) return;
        picker.dataset.bound = 'true';
        document.addEventListener('click', event => {
            if (picker.open && !picker.contains(event.target)) picker.open = false;
        });
        picker.addEventListener('keydown', event => {
            if (event.key === 'Escape') {
                picker.open = false;
                picker.querySelector('summary')?.focus();
            }
        });
    },

    closeManagedChatPicker() {
        const picker = document.getElementById('chatPicker');
        if (picker) picker.open = false;
    },

    setActiveManagedChat(chatName) {
        const selectedName = String(chatName || '');
        document.querySelectorAll('#usersList [data-chat-select], #usersListMobile [data-chat-select]').forEach(item => {
            const isSelected = item.dataset.chatname === selectedName;
            item.classList.toggle('active', isSelected);
            item.setAttribute('aria-current', isSelected ? 'true' : 'false');
        });
        const chat = (window.App._managedChats || []).find(item => item.chat_name === selectedName);
        if (chat) this.setManagedChatContext(chat);
    },

    setManagedChatContext(chat) {
        const label = document.getElementById('selectedChatLabel');
        const meta = document.getElementById('selectedChatMeta');
        const avatar = document.getElementById('selectedChatAvatar');
        const desktopLabel = document.getElementById('selectedChatDesktopLabel');
        const desktopMeta = document.getElementById('selectedChatDesktopMeta');
        const desktopAvatar = document.getElementById('selectedChatDesktopAvatar');
        const typeBadge = document.getElementById('selectedChatTypeBadge');
        const userId = Number(chat?.user_id || chat?.id || 0);
        const chatName = String(chat?.chat_name || '');
        const displayName = chatName || '选择一个聊天';
        const listening = Boolean(chat?.listening_active ?? chat?.is_listening);
        const listeningEnabled = chat?.listening_enabled !== false;
        const typeLabel = chat?.is_group ? '群聊' : '私聊';
        const statusLabel = listening ? '监听中' : (listeningEnabled ? '等待连接' : '已暂停');
        const iconHtml = `<i class="bi ${chatName ? (chat?.is_group ? 'bi-people' : 'bi-person') : 'bi-chat-square-text'}"></i>`;
        if (label) label.textContent = displayName;
        if (meta) meta.textContent = chatName ? `${typeLabel} · ${statusLabel}` : '尚未选择';
        if (avatar) avatar.innerHTML = iconHtml;
        if (desktopLabel) desktopLabel.textContent = displayName;
        if (desktopMeta) desktopMeta.textContent = chatName ? statusLabel : '从左侧列表选择需要管理的聊天';
        if (desktopAvatar) desktopAvatar.innerHTML = iconHtml;
        if (typeBadge) {
            typeBadge.hidden = !chatName;
            typeBadge.textContent = chatName ? typeLabel : '';
        }
        const testButton = document.getElementById('chatTestButton');
        const archiveButton = document.getElementById('chatArchiveButton');
        const moreButton = document.getElementById('chatMoreButton');
        const deleteButton = document.getElementById('chatDeleteButton');
        if (testButton) testButton.disabled = !userId;
        if (archiveButton) archiveButton.disabled = !userId;
        if (moreButton) moreButton.disabled = !userId;
        if (deleteButton) deleteButton.disabled = !userId;
    },

    resetManagedChatContext() {
        this.setManagedChatContext(null);
        const note = document.getElementById('chatPolicyDirtyNote');
        if (note) note.hidden = true;
        const discardButton = document.getElementById('chatPolicyDiscardButton');
        if (discardButton) discardButton.hidden = true;
        const saveButton = document.getElementById('chatPolicySaveButton');
        if (saveButton) {
            saveButton.disabled = true;
            saveButton.classList.remove('is-dirty', 'is-saving');
            const label = saveButton.querySelector('span');
            if (label) label.textContent = '已保存';
        }
    },

    renderManagedChatPending(chatName) {
        const container = document.getElementById('userPermissionsPanelContainer');
        if (!container) return;
        container.setAttribute('aria-busy', 'true');
        container.innerHTML = `
            <div class="chat-policy-empty">
                <span class="spinner-border spinner-border-sm" aria-hidden="true"></span>
                <h6>${this.escapeHtml(chatName || '聊天')}</h6>
                <p>正在加载聊天配置…</p>
            </div>
        `;
        const saveButton = document.getElementById('chatPolicySaveButton');
        if (saveButton) saveButton.disabled = true;
    },

    renderManagedChatError(chatName) {
        const container = document.getElementById('userPermissionsPanelContainer');
        if (!container) return;
        container.removeAttribute('aria-busy');
        container.innerHTML = `
            <div class="chat-policy-empty error">
                <i class="bi bi-exclamation-circle" aria-hidden="true"></i>
                <h6>${this.escapeHtml(chatName || '聊天')}</h6>
                <p>聊天配置加载失败，请重试。</p>
            </div>
        `;
    },

    getSystemSettingsGroupFromPath() {
        const path = this.normalizePath(window.location.pathname);
        return {
            '/system/providers': 'general',
            '/system/integrations': 'general',
            '/system/notifications': 'notifications',
            '/system/tools': 'tools',
            '/system/data': 'data',
            '/system/backups': 'data',
            '/system/storage': 'data',
            '/system/info': 'info',
            '/system/runtime': 'info',
            '/system/developer': 'info',
            '/system/operations': 'info'
        }[path] || 'general';
    },

    getSystemDataSubtabFromPath() {
        const path = this.normalizePath(window.location.pathname);
        return path === '/system/storage' ? 'storage' : 'backups';
    },

    renderSystemSettings(consoleData) {
        const container = document.getElementById('settings');
        if (!container) return;
        const originalGroups = consoleData.groups || [];
        const runtimeGroup = originalGroups.find(group => group.id === 'runtime');
        this.systemRuntimeFields = runtimeGroup?.fields || [];
        const generalFields = originalGroups
            .filter(group => ['identity', 'integrations', 'general'].includes(group.id))
            .flatMap(group => group.fields || []);
        const platformGroups = [
            { id: 'general', title: '基础设置', icon: 'bi-sliders', description: 'Bot 身份与外部服务连接' },
            { id: 'notifications', title: '邮箱提醒', icon: 'bi-envelope', description: '掉线与异常事件邮件告警' },
            { id: 'tools', title: '组件与环境', icon: 'bi-box-arrow-up', description: '核心组件更新与本机运行环境' },
            { id: 'data', title: '数据与备份', icon: 'bi-shield-check', description: '备份恢复、磁盘占用与缓存清理' },
            { id: 'info', title: '系统信息', icon: 'bi-info-circle', description: '运行参数摘要、后台任务与变更记录' }
        ];
        const identity = consoleData.identity || {};
        const requested = this.getSystemSettingsGroupFromPath();
        const activeId = platformGroups.some(group => group.id === requested) ? requested : 'general';
        const activeDataTab = activeId === 'data'
            ? this.getSystemDataSubtabFromPath()
            : (this.activeSystemDataTab || 'backups');
        this.activeSystemDataTab = activeDataTab;

        const navigation = platformGroups.map(group => `
            <button type="button" class="system-settings-nav-item ${group.id === activeId ? 'active' : ''}" data-system-group="${this.escapeHtml(group.id)}" data-system-icon="${this.escapeHtml(group.icon)}">
                <i class="bi ${this.escapeHtml(group.icon)}"></i>
                <span><strong>${this.escapeHtml(group.title)}</strong></span>
            </button>
        `).join('');
        const activeGroup = platformGroups.find(group => group.id === activeId) || platformGroups[0] || {};
        const mobileNavigation = `
            <details class="system-settings-mobile-picker" id="systemSettingsMobilePicker">
                <summary class="system-settings-mobile-toggle" aria-label="选择系统分区">
                    <span class="system-settings-mobile-icon" data-system-mobile-icon><i class="bi ${this.escapeHtml(activeGroup.icon || 'bi-sliders')}"></i></span>
                    <span class="system-settings-mobile-current">
                        <strong data-system-mobile-title>${this.escapeHtml(activeGroup.title || '系统')}</strong>
                        <small data-system-mobile-description>${this.escapeHtml(activeGroup.description || '选择需要管理的系统分区')}</small>
                    </span>
                    <i class="bi bi-chevron-down system-settings-mobile-chevron" aria-hidden="true"></i>
                </summary>
                <div class="system-settings-mobile-popover">
                    <div class="system-settings-mobile-popover-head">
                        <strong>系统分区</strong><span>${platformGroups.length}</span>
                    </div>
                    <div class="system-settings-mobile-list" role="listbox" aria-label="系统设置分区">
                        ${platformGroups.map(group => `
                            <button type="button" class="system-settings-mobile-item ${group.id === activeId ? 'active' : ''}"
                                data-system-mobile-group="${this.escapeHtml(group.id)}" data-system-icon="${this.escapeHtml(group.icon)}"
                                data-system-title="${this.escapeHtml(group.title)}" data-system-description="${this.escapeHtml(group.description || '')}"
                                role="option" aria-selected="${group.id === activeId ? 'true' : 'false'}">
                                <span class="system-settings-mobile-item-icon"><i class="bi ${this.escapeHtml(group.icon)}"></i></span>
                                <span class="system-settings-mobile-item-copy"><strong>${this.escapeHtml(group.title)}</strong><small>${this.escapeHtml(group.description || '')}</small></span>
                                <i class="bi bi-check-lg system-settings-mobile-check" aria-hidden="true"></i>
                            </button>`).join('')}
                    </div>
                </div>
            </details>`;

        const renderField = field => {
            const inputId = `system-setting-${field.key}`;
            const restart = field.requires_restart ? '<span class="system-restart-pill">需重启</span>' : '';
            let control = '';
            if (!field.editable) {
                const stateClass = field.configured ? 'success' : 'muted';
                const stateLabel = field.configured ? '已配置' : '未配置';
                control = `
                    <div class="system-setting-readonly">
                        <span class="system-state-pill ${stateClass}">${stateLabel}</span>
                        <span>${this.escapeHtml(field.readonly_text || '当前页面只展示状态')}</span>
                    </div>`;
            } else if (field.control === 'select') {
                control = `
                    <select class="form-select system-setting-input" id="${inputId}" name="${this.escapeHtml(field.key)}" data-original="${this.escapeHtml(field.value || '')}" data-sensitive="false">
                        ${(field.options || []).map(option => `<option value="${this.escapeHtml(option.value)}" ${String(field.value) === String(option.value) ? 'selected' : ''}>${this.escapeHtml(option.label)}</option>`).join('')}
                    </select>`;
            } else {
                const isSecret = field.sensitive;
                const value = isSecret ? '' : (field.value ?? '');
                const placeholder = isSecret
                    ? (field.configured ? '已配置—输入新值以替换' : '未配置')
                    : '';
                control = `
                    <div class="system-setting-control">
                        <input type="${field.control === 'number' ? 'number' : isSecret ? 'password' : 'text'}" class="form-control system-setting-input"
                            id="${inputId}" name="${this.escapeHtml(field.key)}" value="${this.escapeHtml(String(value))}"
                            placeholder="${this.escapeHtml(placeholder)}" data-original="${this.escapeHtml(String(value))}" data-sensitive="${isSecret}">
                        ${isSecret ? `<button type="button" class="btn btn-light border" data-reveal-setting="${inputId}" aria-label="显示或隐藏 ${this.escapeHtml(field.title)}"><i class="bi bi-eye"></i></button>` : ''}
                    </div>`;
            }
            return `
                <div class="system-setting-row">
                    <div class="system-setting-copy">
                        <div><label for="${inputId}">${this.escapeHtml(field.title)}</label>${restart}</div>
                        <p>${this.escapeHtml(field.description || '')}</p>
                    </div>
                    <div>${control}</div>
                </div>`;
        };

        const sectionNames = [];
        const fieldsBySection = {};
        generalFields.forEach(field => {
            const name = field.section || '基础配置';
            if (!fieldsBySection[name]) {
                sectionNames.push(name);
                fieldsBySection[name] = [];
            }
            fieldsBySection[name].push(field);
        });
        const renderedGeneralFields = sectionNames.map(name => `
            <div class="system-setting-subsection">
                ${sectionNames.length > 1 ? `<div class="system-setting-subsection-title"><span>${this.escapeHtml(name)}</span></div>` : ''}
                ${fieldsBySection[name].map(renderField).join('')}
            </div>`).join('') || '<div class="system-settings-empty">当前没有可配置的全局项。</div>';
        const hasEditableGeneral = generalFields.some(field => field.editable);
        const identitySummary = identity.group_count
            ? `已识别 ${Number(identity.detected_count || 0)} / ${Number(identity.group_count || 0)} 个群聊昵称；`
            : '';
        const generalSection = `
            <section class="system-settings-section ${activeId === 'general' ? '' : 'd-none'}" data-system-section="general">
                <div class="system-settings-section-head">
                    <div>
                        <h3>基础设置</h3>
                        <p>${this.escapeHtml(`${identitySummary}配置全局备用身份与共享服务连接。`)}</p>
                    </div>
                    <div class="system-settings-section-actions">
                        <a class="btn btn-sm btn-light" href="/chats" data-route>管理各聊天身份<i class="bi bi-arrow-right ms-1"></i></a>
                        ${hasEditableGeneral ? '<span data-system-dirty class="text-warning small" hidden>有未保存的修改</span><button data-system-save class="btn btn-primary btn-sm" onclick="App.saveSettings()" disabled><i class="bi bi-check-lg me-1"></i>保存</button>' : ''}
                    </div>
                </div>
                <div class="system-settings-fields">${renderedGeneralFields}</div>
            </section>`;

        const platformSections = `
            <section class="system-settings-section ${activeId === 'notifications' ? '' : 'd-none'}" data-system-section="notifications">
                <div id="systemEmailConsole"></div>
            </section>
            <section class="system-settings-section ${activeId === 'tools' ? '' : 'd-none'}" data-system-section="tools">
                <div id="systemToolsConsole" class="system-platform-console"><div class="loading-wrapper">正在读取组件状态…</div></div>
            </section>
            <section class="system-settings-section ${activeId === 'data' ? '' : 'd-none'}" data-system-section="data">
                <div class="system-data-subnav" role="tablist" aria-label="数据与备份子分区">
                    <button type="button" role="tab" class="system-data-subtab ${activeDataTab === 'backups' ? 'active' : ''}"
                        aria-selected="${activeDataTab === 'backups' ? 'true' : 'false'}" data-system-data-tab="backups">
                        <i class="bi bi-shield-check" aria-hidden="true"></i><span>备份与恢复</span>
                    </button>
                    <button type="button" role="tab" class="system-data-subtab ${activeDataTab === 'storage' ? 'active' : ''}"
                        aria-selected="${activeDataTab === 'storage' ? 'true' : 'false'}" data-system-data-tab="storage">
                        <i class="bi bi-device-hdd" aria-hidden="true"></i><span>存储与缓存</span>
                    </button>
                </div>
                <div data-system-subpanel="backups" class="${activeDataTab === 'backups' ? '' : 'd-none'}">
                    <div id="systemBackupsConsole" class="system-platform-console"><div class="loading-wrapper">正在读取备份…</div></div>
                </div>
                <div data-system-subpanel="storage" class="${activeDataTab === 'storage' ? '' : 'd-none'}">
                    <div id="systemStorageConsole" class="system-platform-console"><div class="loading-wrapper">正在读取存储信息…</div></div>
                </div>
            </section>
            <section class="system-settings-section ${activeId === 'info' ? '' : 'd-none'}" data-system-section="info">
                <div id="systemOperationsConsole" class="system-platform-console"><div class="loading-wrapper">正在读取系统信息…</div></div>
            </section>`;

        container.innerHTML = `
            <div class="system-settings-shell">
                ${mobileNavigation}
                <aside class="system-settings-nav">${navigation}</aside>
                <main class="system-settings-main">${generalSection}${platformSections}</main>
            </div>`;
        container.dataset.activeSystemGroup = activeId || '';
        container.dataset.activeSystemDataTab = activeDataTab;
        const email = container.querySelector('#systemEmailConsole');
        if (email) {
            const changed = event => {
                const form = event.target.closest('form');
                if (!form) return;
                form.toggleAttribute('data-email-dirty', true);
                this.updateSystemSettingsDirty();
            };
            email.addEventListener('input', changed);
            email.addEventListener('change', changed);
            // The shared email component replaces its form only on a successful load/save.
            new MutationObserver(() => this.updateSystemSettingsDirty()).observe(email, { childList: true });
        }
        container.querySelectorAll('.system-setting-input').forEach(input => {
            input.addEventListener('input', () => this.updateSystemSettingsDirty());
            input.addEventListener('change', () => this.updateSystemSettingsDirty());
        });
        container.querySelectorAll('[data-system-group]').forEach(button => button.addEventListener('click', () => {
            this.switchSystemSettingsGroup(button.dataset.systemGroup);
        }));
        container.querySelectorAll('[data-system-mobile-group]').forEach(button => {
            button.addEventListener('click', () => {
                this.switchSystemSettingsGroup(button.dataset.systemMobileGroup, { mobile: true });
            });
        });
        container.querySelectorAll('[data-system-data-tab]').forEach(button => {
            button.addEventListener('click', () => {
                this.switchSystemDataSubtab(button.dataset.systemDataTab);
            });
        });
        const mobilePicker = container.querySelector('#systemSettingsMobilePicker');
        mobilePicker?.addEventListener('keydown', event => {
            if (event.key !== 'Escape') return;
            mobilePicker.open = false;
            mobilePicker.querySelector('summary')?.focus();
        });
        if (!this.systemSettingsPickerOutsideBound) {
            this.systemSettingsPickerOutsideBound = true;
            document.addEventListener('click', event => {
                const picker = document.getElementById('systemSettingsMobilePicker');
                if (picker?.open && !picker.contains(event.target)) picker.open = false;
            });
        }
        container.querySelectorAll('[data-reveal-setting]').forEach(button => button.addEventListener('click', () => {
            const input = document.getElementById(button.dataset.revealSetting);
            if (!input) return;
            input.type = input.type === 'password' ? 'text' : 'password';
            button.querySelector('i')?.classList.toggle('bi-eye');
            button.querySelector('i')?.classList.toggle('bi-eye-slash');
        }));
    },

    updateSystemSettingsDirty() {
        document.querySelectorAll('[data-system-section]').forEach(section => {
            const dirty = Array.from(section.querySelectorAll('.system-setting-input')).some(input =>
                !input.disabled && !input.readOnly && input.value !== input.dataset.original
                && !(input.dataset.sensitive === 'true' && input.value === ''));
            const note = section.querySelector('[data-system-dirty]');
            const save = section.querySelector('[data-system-save]');
            if (note) note.hidden = !dirty;
            if (save) save.disabled = !dirty;
        });
        ConsoleNav.draft('settings', Boolean(document.querySelector('[data-system-dirty]:not([hidden]), #systemEmailConsole [data-email-dirty]')));
    },

    switchSystemDataSubtab(subtab, options = {}) {
        const target = subtab === 'storage' ? 'storage' : 'backups';
        this.activeSystemDataTab = target;
        const container = document.getElementById('settings');
        if (!container) return;
        container.dataset.activeSystemDataTab = target;
        container.querySelectorAll('[data-system-data-tab]').forEach(button => {
            const active = button.dataset.systemDataTab === target;
            button.classList.toggle('active', active);
            button.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        container.querySelectorAll('[data-system-subpanel]').forEach(panel => {
            panel.classList.toggle('d-none', panel.dataset.systemSubpanel !== target);
        });
        if (options.history !== false) {
            const path = target === 'storage' ? '/system/storage' : '/system/backups';
            if (this.normalizePath(window.location.pathname) !== path) {
                window.history.pushState({ tab: 'settings', section: 'data', subtab: target }, '', path);
            }
        }
        if (target === 'storage') window.SystemStorage?.load();
        else window.SystemOperations?.loadBackups();
    },

    switchSystemSettingsGroup(groupId, options = {}) {
        let requestedSubtab = options.subtab || null;
        if (groupId === 'backups' || groupId === 'storage') {
            requestedSubtab = groupId;
            groupId = 'data';
        }
        groupId = ({
            identity: 'general',
            integrations: 'general',
            runtime: 'info',
            developer: 'info',
            operations: 'info'
        })[groupId] || groupId;
        const container = document.getElementById('settings');
        if (!container) return;
        container.dataset.activeSystemGroup = groupId;
        container.querySelectorAll('[data-system-group]').forEach(button => {
            button.classList.toggle('active', button.dataset.systemGroup === groupId);
        });
        container.querySelectorAll('[data-system-section]').forEach(section => {
            section.classList.toggle('d-none', section.dataset.systemSection !== groupId);
        });
        const mobilePicker = container.querySelector('#systemSettingsMobilePicker');
        const mobileItem = container.querySelector(`[data-system-mobile-group="${CSS.escape(groupId)}"]`);
        container.querySelectorAll('[data-system-mobile-group]').forEach(button => {
            const active = button.dataset.systemMobileGroup === groupId;
            button.classList.toggle('active', active);
            button.setAttribute('aria-selected', active ? 'true' : 'false');
        });
        if (mobileItem) {
            const mobileIcon = container.querySelector('[data-system-mobile-icon]');
            const mobileTitle = container.querySelector('[data-system-mobile-title]');
            const mobileDescription = container.querySelector('[data-system-mobile-description]');
            if (mobileIcon) {
                const icon = document.createElement('i');
                icon.className = `bi ${mobileItem.dataset.systemIcon || 'bi-sliders'}`;
                mobileIcon.replaceChildren(icon);
            }
            if (mobileTitle) mobileTitle.textContent = mobileItem.dataset.systemTitle || '系统';
            if (mobileDescription) mobileDescription.textContent = mobileItem.dataset.systemDescription || '';
        }
        if (mobilePicker) mobilePicker.open = false;
        const activeDataTab = requestedSubtab || container.dataset.activeSystemDataTab || this.activeSystemDataTab || 'backups';
        if (options.history !== false) {
            const paths = {
                general: '/system',
                notifications: '/system/notifications',
                tools: '/system/tools',
                data: activeDataTab === 'storage' ? '/system/storage' : '/system/backups',
                info: '/system/info'
            };
            const path = paths[groupId] || '/system';
            if (this.normalizePath(window.location.pathname) !== path) {
                window.history.pushState({ tab: 'settings', section: groupId }, '', path);
            }
        }
        if (groupId === 'notifications') window.EmailNotifications?.load();
        if (groupId === 'tools') window.SystemTools?.load();
        if (groupId === 'data') this.switchSystemDataSubtab(activeDataTab, { history: false });
        if (groupId === 'info') window.SystemOperations?.loadRuntime(this.systemRuntimeFields);
        if (options.mobile && this.isMobileViewport()) {
            const main = container.querySelector('.system-settings-main');
            window.requestAnimationFrame(() => this.scrollIntoView(main));
        }
    },

    togglePassword(id) {
        const input = document.getElementById(id);
        if (input) {
            input.type = input.type === 'password' ? 'text' : 'password';
        }
    },

    renderChatPolicy(policy, capabilities, assistantOverview, profilesData) {
        const container = document.getElementById('userPermissionsPanelContainer');
        if (!container) return;
        container.removeAttribute('aria-busy');
        const chat = policy.chat || {};
        const assistant = policy.assistant || {};
        const codex = policy.codex || {};
        const grants = policy.plugin_grants || [];
        const grantByName = Object.fromEntries(grants.map(item => [item.plugin_name, item]));
        const roles = assistantOverview.roles || [];
        const judges = assistantOverview.judges || [];
        const selectedProfile = assistant.codex_profile_id || '';
        const selectedPluginCount = new Set(grants.map(item => String(item.plugin_name).split('#')[0]).filter(name => name.split('/').pop() !== 'builtin_chat_logger')).size;
        const chatLogCapability = (capabilities || []).find(item => item.id === 'builtin_chat_logger');
        const isLoggerGrant = name => String(name || '').split('/').pop() === 'builtin_chat_logger';
        const chatLogEnabled = chat.chat_log_enabled ?? grants.some(item => isLoggerGrant(item.plugin_name));
        const chatLogAvailable = Boolean(chatLogCapability?.enabled && chatLogCapability?.loaded);
        const chatLogStatus = !chatLogCapability?.enabled ? '请先启用聊天记录插件'
            : !chatLogCapability.loaded ? '聊天记录插件未正常加载'
            : '关闭后保留已有记录';
        const formatLines = values => (values || []).join('\n');
        const roleOptions = roles.map(item => `<option value="${Number(item.id)}" ${Number(assistant.role_id) === Number(item.id) ? 'selected' : ''}>${this.escapeHtml(item.display_name || item.name)}</option>`).join('');
        const judgeOptions = judges.map(item => `<option value="${Number(item.id)}" ${Number(assistant.judge_id) === Number(item.id) ? 'selected' : ''}>${this.escapeHtml(item.display_name || item.name)}</option>`).join('');
        const profileOptions = this.renderCodexProfileOptions(profilesData, selectedProfile, {
            userId: policy.user_id, isGroup: chat.is_group
        });
        const pluginCards = [...(capabilities || [])].filter(item => item.id !== 'builtin_chat_logger')
            .sort((a, b) => Number(Boolean(grantByName[b.id])) - Number(Boolean(grantByName[a.id]))
                || Number(b.featured) - Number(a.featured)
                || String(a.display_name || a.id).localeCompare(String(b.display_name || b.id)))
            .map(capability => {
                const grant = grantByName[capability.id];
                const pushGrant = grantByName[`${capability.id}#push`];
                const checked = Boolean(grant);
                const available = Boolean(capability.enabled && capability.loaded);
                const supportsPush = (capability.features || []).includes('push');
                const configurable = Boolean(capability.configurable);
                const pluginOverrides = policy.plugin_configs?.[capability.id]?.overrides || {};
                const customized = Object.keys(pluginOverrides).length > 0;
                const searchValue = `${capability.display_name || ''} ${capability.id} ${capability.description || ''}`.toLowerCase();
                return `
                    <article class="chat-policy-plugin ${checked || pushGrant ? 'selected' : ''} ${supportsPush ? 'supports-push' : ''} ${available ? '' : 'unavailable'}"
                        data-plugin-card="${this.escapeHtml(capability.id)}" data-plugin-search="${this.escapeHtml(searchValue)}">
                        <div class="chat-policy-plugin-main">
                            <span><i class="bi ${this.escapeHtml(capability.icon || 'bi-puzzle')}"></i></span>
                            <div><span class="chat-policy-plugin-title"><strong>${this.escapeHtml(capability.display_name || capability.id)}</strong>${capability.chat_configurable ? `<span class="chat-policy-plugin-scope ${customized ? 'is-custom' : ''}" data-plugin-scope>${customized ? '本聊天已自定义' : '跟随默认'}</span>` : ''}</span><small>${this.escapeHtml(capability.description || capability.category_label || '')}</small></div>
                            <button type="button" class="chat-policy-plugin-config" data-plugin-config="${this.escapeHtml(capability.id)}"
                                data-chat-configurable="${capability.chat_configurable ? 'true' : 'false'}"
                                ${configurable ? '' : 'disabled'} title="${configurable ? '配置此功能插件' : '此功能插件没有可配置项'}" aria-label="配置 ${this.escapeHtml(capability.display_name || capability.id)}">
                                <i class="bi bi-sliders"></i><span>${capability.chat_configurable ? '聊天配置' : '默认配置'}</span>
                            </button>
                            <input class="form-check-input chat-policy-plugin-toggle" type="checkbox" value="${this.escapeHtml(capability.id)}" ${checked ? 'checked' : ''} ${available ? '' : 'disabled'} aria-label="启用 ${this.escapeHtml(capability.display_name || capability.id)}">
                        </div>
                        <div class="chat-policy-plugin-options">
                            ${chat.is_group ? `<label><input class="form-check-input chat-policy-plugin-mention" type="checkbox" ${grant?.require_mention ? 'checked' : ''} ${checked && available ? '' : 'disabled'}><span>仅在 @Bot 时触发</span></label>` : ''}
                            ${supportsPush ? `<label><input class="form-check-input chat-policy-plugin-push" type="checkbox" ${pushGrant ? 'checked' : ''} ${available ? '' : 'disabled'}><span>允许后台推送</span></label>` : ''}
                        </div>
                    </article>`;
            }).join('');
        const activePane = ['assistant', 'plugins', 'permissions', 'advanced'].includes(this.chatPolicyActivePane)
            ? this.chatPolicyActivePane
            : 'assistant';
        const defaultPluginFilter = selectedPluginCount > 0 ? 'enabled' : 'all';

        container.innerHTML = `
            <form id="chatPolicyForm" class="chat-policy-shell" data-user-id="${Number(policy.user_id)}"
                data-version="${Number(policy.version)}" data-original-group="${Boolean(chat.is_group)}">
                <div class="chat-conflict" data-chat-conflict role="alert" hidden>
                    <i class="bi bi-exclamation-circle" aria-hidden="true"></i>
                    其他页面已更新本聊天。已保留你的草稿，点「还原」读取最新设置。再次保存可能覆盖其他页面的修改。
                </div>
                <section class="chat-policy-summary" aria-label="当前聊天关键状态">
                    <label class="chat-policy-state-toggle form-switch ${chat.listening_enabled ? 'is-on' : ''}">
                        <span class="chat-policy-state-main"><i class="bi bi-ear"></i><span><strong>接收消息</strong><small>${chat.listening_active ? '监听已生效' : (chat.listening_enabled ? '等待连接同步' : '当前已暂停')}</small></span></span>
                        <div class="chat-policy-toggle-controls">
                            <input class="form-check-input" type="checkbox" role="switch" name="listening_enabled" ${chat.listening_enabled ? 'checked' : ''}>
                        </div>
                    </label>
                    <label class="chat-policy-state-toggle form-switch ${assistant.enabled ? 'is-on' : ''}">
                        <span class="chat-policy-state-main"><i class="bi bi-stars"></i><span><strong>AI 助手</strong><small data-assistant-status>${assistant.enabled ? '已启用' : '已关闭'}</small></span></span>
                        <div class="chat-policy-toggle-controls">
                            <input class="form-check-input" type="checkbox" role="switch" name="assistant_enabled" ${assistant.enabled ? 'checked' : ''}>
                        </div>
                    </label>
                    <div class="chat-policy-state-toggle form-switch ${chatLogEnabled ? 'is-on' : ''}">
                        <label class="chat-policy-state-main" for="chatLogEnabledSwitch">
                            <i class="bi bi-journal-text"></i>
                            <span><strong>记录本聊天</strong><small>${this.escapeHtml(chatLogStatus)}${!chatLogAvailable ? ' · <a href="/plugins" data-route>查看插件</a>' : ''}</small></span>
                        </label>
                        <div class="chat-policy-toggle-controls">
                            ${chatLogCapability?.configurable ? '<button type="button" class="chat-policy-icon-action" data-plugin-config="builtin_chat_logger" data-chat-configurable="true" title="记录设置" aria-label="记录设置"><i class="bi bi-sliders" aria-hidden="true"></i></button>' : ''}
                            <input class="form-check-input" id="chatLogEnabledSwitch" type="checkbox" role="switch" name="chat_log_enabled" ${chatLogEnabled ? 'checked' : ''} ${chatLogAvailable ? '' : 'disabled'} aria-label="记录本聊天">
                        </div>
                    </div>
                </section>

                <nav class="chat-policy-tabs" role="tablist" aria-label="聊天配置分区">
                    <button type="button" class="${activePane === 'assistant' ? 'active' : ''}" data-chat-policy-tab="assistant" aria-selected="${activePane === 'assistant'}"><i class="bi bi-stars"></i>AI 回复</button>
                    <button type="button" class="${activePane === 'plugins' ? 'active' : ''}" data-chat-policy-tab="plugins" aria-selected="${activePane === 'plugins'}"><i class="bi bi-puzzle"></i>功能插件<span class="chat-count-pill" data-plugin-tab-count>${selectedPluginCount}</span></button>
                    <button type="button" role="tab" id="chat-permissions-tab" aria-controls="chat-permissions-panel" class="${activePane === 'permissions' ? 'active' : ''}" data-chat-policy-tab="permissions" aria-selected="${activePane === 'permissions'}"><i class="bi bi-shield-check"></i>安全与权限</button>
                    <button type="button" class="${activePane === 'advanced' ? 'active' : ''}" data-chat-policy-tab="advanced" aria-selected="${activePane === 'advanced'}"><i class="bi bi-sliders"></i>忽略与高级</button>
                </nav>

                <div class="chat-policy-pane ${activePane === 'assistant' ? 'active' : ''}" data-chat-policy-pane="assistant">
                    <div class="chat-assistant-disabled-banner" data-assistant-disabled-banner ${assistant.enabled ? 'hidden' : ''}>
                        <i class="bi bi-info-circle" aria-hidden="true"></i>
                        <span>AI 助手当前已关闭，以下回复身份与对话行为配置暂不生效。</span>
                    </div>
                    <div class="chat-assistant-columns ${chat.is_group ? '' : 'is-private'} ${assistant.enabled ? '' : 'is-assistant-disabled'}">
                        <section class="chat-policy-block chat-assistant-identity">
                            <div class="chat-policy-block-head"><h4>回复身份</h4></div>
                            <div class="chat-policy-field-grid chat-identity-grid">
                                <div class="chat-horizontal-field chat-binding">
                                    <div class="chat-field-label"><label for="chatProfile">回复账号 · Profile</label><a href="/ai-center" data-route>管理账号</a></div>
                                    <select id="chatProfile" class="form-select" name="codex_profile_id">${profileOptions}</select>
                                    <small data-profile-source></small>
                                </div>
                                <div class="chat-horizontal-field chat-binding">
                                    <div class="chat-field-label"><label for="chatRole">回复角色</label>
                                        <div class="chat-field-actions">
                                            <button type="button" onclick="App.createForChat('role')">新建</button>
                                            <button type="button" onclick="App.createForChat('role', true)" data-copy-role>复制调整</button>
                                            <a href="/assistant/roles" data-route>角色库</a>
                                        </div>
                                    </div>
                                    <select id="chatRole" class="form-select" name="role_id"><option value="">跟随默认角色</option>${roleOptions}</select>
                                    <small data-role-source></small>
                                </div>
                            </div>
                        </section>
                        <div class="chat-assistant-secondary">
                            <section class="chat-policy-block chat-assistant-behavior">
                                <div class="chat-policy-block-head"><h4>对话行为</h4></div>
                                <div class="chat-setting-list">
                                    <label class="chat-setting-row chat-behavior-toggle form-switch"><span><strong>等待后续图片</strong><small>助手回复文字前给同一人留 5 秒补图，按需读取</small></span><input class="form-check-input" type="checkbox" role="switch" name="wait_for_following_image" ${assistant.wait_for_following_image ? 'checked' : ''}></label>
                                    <div class="chat-setting-group">
                                        <label class="chat-setting-row chat-behavior-toggle form-switch"><span><strong>连续对话</strong><small>短时间内无需再次唤醒</small></span><input class="form-check-input" type="checkbox" role="switch" name="followup_enabled" ${assistant.followup_enabled ? 'checked' : ''}></label>
                                        <div class="chat-policy-dependent" data-followup-settings>
                                            <label><span>有效窗口（秒）</span><input class="form-control" name="followup_window_seconds" type="number" min="10" max="600" value="${Number(assistant.followup_window_seconds || 60)}" required></label>
                                            <label><span>消息合并（秒）</span><input class="form-control" name="followup_merge_seconds" type="number" min="1" max="30" value="${Number(assistant.followup_merge_seconds || 3)}" required></label>
                                            <label><span>最多轮数</span><input class="form-control" name="followup_max_turns" type="number" min="1" max="10" value="${Number(assistant.followup_max_turns || 3)}" required></label>
                                        </div>
                                    </div>
                                    ${chat.is_group ? `<div class="chat-setting-group">
                                        <label class="chat-setting-row chat-behavior-toggle form-switch"><span><strong>主动参与群聊</strong><small>由接话判断决定是否加入对话</small></span><input class="form-check-input" type="checkbox" role="switch" name="proactive_enabled" ${assistant.proactive_enabled ? 'checked' : ''}></label>
                                        <div class="chat-policy-field-grid two chat-policy-group-settings" data-proactive-settings>
                                            <div class="chat-horizontal-field chat-binding" data-judge-setting>
                                                <div class="chat-field-label"><label for="chatJudge">接话判断</label>
                                                    <div class="chat-field-actions"><button type="button" onclick="App.createForChat('judge')">新建</button><a href="/assistant/judges" data-route>管理规则</a></div>
                                                </div>
                                                <select id="chatJudge" class="form-select" name="judge_id"><option value="">选择或新建接话判断</option>${judgeOptions}</select>
                                            </div>
                                        </div>
                                    </div>` : ''}
                                </div>
                            </section>
                            ${chat.is_group ? `<section class="chat-policy-block chat-nickname-group">
                                <div class="chat-policy-block-head"><h4>群内昵称</h4></div>
                                <label class="chat-setting-row chat-behavior-toggle form-switch"><span><strong>自动同步微信昵称</strong><small data-nickname-status data-detected="${this.escapeHtml(chat.bot_group_nickname_detected || '')}"></small></span><input class="form-check-input" type="checkbox" role="switch" name="bot_group_nickname_auto_enabled" ${chat.bot_group_nickname_auto_enabled ? 'checked' : ''}></label>
                                <div class="chat-policy-field-grid two">
                                    <label class="chat-horizontal-field"><span data-nickname-label>备用昵称</span><input class="form-control" name="bot_group_nickname" value="${this.escapeHtml(chat.bot_group_nickname || '')}" maxlength="128" placeholder="输入昵称，无需填写 @"><small data-nickname-help>用于补充 @ 匹配</small></label>
                                </div>
                            </section>` : ''}
                        </div>
                        <section class="chat-policy-block chat-assistant-services">
                            <div class="chat-policy-block-head"><h4>图片与扩展回复</h4><a data-route href="/ai/images">管理生图渠道</a></div>
                            <div class="chat-policy-field-grid chat-identity-grid">
                                <div class="chat-horizontal-field chat-image-policy-field"><span class="chat-field-label">图片生成</span>${ImageGeneration.policyEditor(policy.image_generation, policy.image_channels, 'name="image_generation"')}</div>
                                <div class="chat-horizontal-field chat-gemini-reply-field" data-gemini-reply-mount></div>
                            </div>
                        </section>

                    </div>
                </div>

                <div class="chat-policy-pane ${activePane === 'plugins' ? 'active' : ''}" data-chat-policy-pane="plugins">
                    <section class="chat-policy-block chat-inline-plugins">
                        <div class="chat-policy-block-head"><div class="chat-policy-title-row"><h4>功能插件</h4><span class="chat-count-pill" data-plugin-tab-count>${selectedPluginCount}</span></div><div class="chat-policy-block-actions"><a class="chat-policy-head-action" href="/plugins" data-route><i class="bi bi-box-arrow-up-right"></i>管理功能插件</a></div></div>
                        <p class="chat-scope-note">勾选后保存本聊天设置。插件内的自定义参数单独保存，仅用于本聊天。</p>
                        <div class="chat-plugin-toolbar">
                            <label><i class="bi bi-search"></i><input type="search" data-plugin-search-input placeholder="搜索插件" autocomplete="off"></label>
                            <div><button type="button" class="${defaultPluginFilter === 'enabled' ? 'active' : ''}" data-plugin-filter="enabled">已启用</button><button type="button" class="${defaultPluginFilter === 'all' ? 'active' : ''}" data-plugin-filter="all">全部</button></div>
                        </div>
                        <div class="chat-policy-plugin-grid">${pluginCards || '<div class="assistant-empty-inline">当前没有可授权插件。</div>'}</div>
                        <div class="chat-plugin-filter-empty d-none" data-plugin-filter-empty>没有符合当前条件的插件</div>
                    </section>
                </div>

                <div id="chat-permissions-panel" role="tabpanel" aria-labelledby="chat-permissions-tab" class="chat-policy-pane ${activePane === 'permissions' ? 'active' : ''}" data-chat-policy-pane="permissions">
                    <p class="chat-scope-note">以下设置仅影响本聊天。<a href="/ai-center/permissions" data-route>查看默认权限</a></p>
                    ${CodexPermissions.render(codex, codex.fields || [], { chat: true, prefix: 'chat-permission' })}
                </div>
                <div class="chat-policy-pane ${activePane === 'advanced' ? 'active' : ''}" data-chat-policy-pane="advanced">
                    <section class="chat-policy-block chat-policy-type-block" aria-label="聊天类型设置">
                        <div class="chat-policy-field-grid compact">
                            <label><span>聊天类型</span><select class="form-select" name="chat_type"><option value="private" ${chat.is_group ? '' : 'selected'}>私聊</option><option value="group" ${chat.is_group ? 'selected' : ''}>群聊</option></select><small class="chat-field-status" data-chat-type-note hidden></small></label>
                        </div>
                    </section>
                    <section class="chat-policy-block">
                        <div class="chat-policy-block-head"><h4>忽略规则</h4></div>
                        <div class="chat-policy-field-grid two">
                            <label><span>全链路忽略</span><textarea class="form-control" name="sender_blacklist" rows="5" placeholder="每行一个发送者名称">${this.escapeHtml(formatLines(chat.sender_blacklist))}</textarea></label>
                            <label><span>仅 AI 助手忽略</span><textarea class="form-control" name="assistant_ignored_senders" rows="5" placeholder="每行一个发送者名称">${this.escapeHtml(formatLines(assistant.ignored_senders))}</textarea></label>
                        </div>
                    </section>
                    <section class="chat-policy-block chat-danger-zone">
                        <div>
                            <strong>删除当前聊天</strong>
                            <small>停止监听并移除该聊天的所有策略与授权记录；已保存的聊天档案不受影响。</small>
                        </div>
                        <button type="button" class="btn btn-outline-danger btn-sm" onclick="App.deleteSelectedManagedChat()">
                            <i class="bi bi-trash3 me-1"></i>删除此聊天
                        </button>
                    </section>
                </div>
            </form>`;

        const form = document.getElementById('chatPolicyForm');
        form._pluginConfigs = policy.plugin_configs || {};
        const pluginDraft = document.createElement('input');
        pluginDraft.type = 'hidden';
        pluginDraft.name = 'plugin_config_draft';
        pluginDraft.value = '{}';
        form.appendChild(pluginDraft);
        this.setManagedChatContext({ ...chat, user_id: policy.user_id });
        CodexPermissions.bindChat(form, codex);
        window.GeminiReplySettings?.mountChatEditor(form, policy.gemini_final_reply, policy.gemini_final_reply_global, profilesData);
        this.bindChatPolicyForm(form);
    },

    renderCodexProfileOptions(profilesData = {}, selectedProfile = '', { userId, isGroup } = {}) {
        const profiles = Array.isArray(profilesData.profiles) ? profilesData.profiles : [];
        const selected = String(selectedProfile || '');
        const defaultLabel = profilesData.default_profile_id
            ? `跟随默认 · ${profilesData.default_profile_id}`
            : '跟随默认 · 暂无默认账号';
        const engines = { codex: 'Codex', opencode: 'OpenCode', antigravity: 'Antigravity' };
        const visibleProfiles = profiles.filter(item => item.name === selected || (item.available
            && (item.engine !== 'antigravity' || (!isGroup
                && (item.owner_chat_id == null || Number(item.owner_chat_id) === Number(userId))))));
        return [
            `<option value="" ${selected ? '' : 'selected'}>${this.escapeHtml(defaultLabel)}</option>`,
            ...(selected && !visibleProfiles.some(p => p.name === selected)
                ? [`<option value="${this.escapeHtml(selected)}" selected>${this.escapeHtml(selected)} · 暂不可用</option>`] : []),
            ...visibleProfiles.map(item => `<option value="${this.escapeHtml(item.name)}" ${selected === item.name ? 'selected' : ''}>${this.escapeHtml(item.name)} · ${engines[item.engine] || 'Codex'} · ${this.escapeHtml(item.model)}${item.available ? '' : ' · 尚不可用'}</option>`)
        ].join('');
    },

    updateChatPolicyAssistantOptions(overview) {
        const form = document.getElementById('chatPolicyForm');
        if (!form) return;
        for (const [name, items, placeholder] of [
            ['role_id', overview.roles || [], '跟随默认角色'],
            ['judge_id', overview.judges || [], '选择或新建接话判断']
        ]) {
            const select = form.elements[name];
            if (!select) continue;
            const selected = select.value;
            const previousLabel = select.selectedOptions[0]?.textContent || selected;
            select.replaceChildren(new Option(placeholder, ''));
            for (const item of items) {
                select.add(new Option(item.display_name || item.name, String(item.id)));
            }
            if (selected && ![...select.options].some(option => option.value === selected)) {
                select.add(new Option(`${previousLabel}（已删除，请重新选择）`, selected));
            }
            select.value = selected;
        }
        this.syncChatPolicyDirty(form);
    },

    updateChatPolicyProfileOptions(profilesData) {
        const form = document.getElementById('chatPolicyForm');
        const select = form?.elements?.codex_profile_id;
        if (!select) return;
        const selected = select.value;
        select.innerHTML = this.renderCodexProfileOptions(profilesData, selected, {
            userId: form.dataset.userId, isGroup: form.dataset.originalGroup === 'true'
        });
        if ([...select.options].some(option => option.value === selected)) {
            select.value = selected;
        }
        window.GeminiReplySettings?.updateChatProfiles(form, profilesData);
        this.syncChatPolicyDirty(form);
    },

    bindChatPolicyForm(form) {
        if (!form) return;
        const syncPlugin = toggle => {
            const card = toggle.closest('.chat-policy-plugin');
            card.classList.toggle('selected', toggle.checked || Boolean(card.querySelector('.chat-policy-plugin-push')?.checked));
            card.querySelectorAll('.chat-policy-plugin-options input').forEach(input => {
                if (input.classList.contains('chat-policy-plugin-push')) {
                    input.disabled = card.classList.contains('unavailable');
                    return;
                }
                input.disabled = !toggle.checked || card.classList.contains('unavailable');
                if (!toggle.checked) input.checked = false;
            });
        };
        form.querySelectorAll('.chat-policy-plugin-toggle').forEach(toggle => {
            toggle.addEventListener('change', () => syncPlugin(toggle));
            syncPlugin(toggle);
        });
        form.querySelectorAll('[data-plugin-config]').forEach(button => {
            button.addEventListener('click', event => {
                event.preventDefault();
                event.stopPropagation();
                const pluginName = button.dataset.pluginConfig;
                if (button.dataset.chatConfigurable === 'true' || form._pluginConfigs?.[pluginName]) {
                    App.showChatPluginSettings(pluginName, form);
                } else {
                    App.showPluginSettings(pluginName);
                }
            });
        });
        const syncDependentControls = () => {
            const followupEnabled = form.elements.followup_enabled.checked;
            form.querySelector('[data-followup-settings]')?.classList.toggle('is-collapsed', !followupEnabled);
            const proactiveEnabled = Boolean(form.elements.proactive_enabled?.checked);
            const judgeSetting = form.querySelector('[data-judge-setting]');
            if (judgeSetting) {
                form.querySelector('[data-proactive-settings]').hidden = !proactiveEnabled;
                form.elements.judge_id.disabled = !proactiveEnabled;
                form.elements.judge_id.required = proactiveEnabled;
            }
            const nicknameStatus = form.querySelector('[data-nickname-status]');
            if (nicknameStatus) {
                const automatic = form.elements.bot_group_nickname_auto_enabled.checked;
                const detected = nicknameStatus.dataset.detected;
                form.querySelector('[data-nickname-label]').textContent = automatic ? '备用昵称' : '手动昵称';
                form.querySelector('[data-nickname-help]').textContent = automatic ? '用于补充 @ 匹配' : '未填写时使用账号名称';
                nicknameStatus.textContent = automatic && detected ? `当前优先使用：${detected}`
                    : automatic ? '尚未识别，暂用手动昵称或账号名称' : '自动同步已关闭，使用手动昵称或账号名称';
            }
            const groupSelected = form.elements.chat_type.value === 'group';
            const codexSelect = form.elements.codex_mode;
            if (groupSelected) {
                if (codexSelect.value !== 'isolated') codexSelect.dataset.privateValue = codexSelect.value;
                codexSelect.value = 'isolated';
                codexSelect.disabled = true;
            } else {
                codexSelect.disabled = false;
                const privateValue = codexSelect.dataset.privateValue;
                if ([...(codexSelect.options || [])].some(option => option.value === privateValue)) codexSelect.value = privateValue;
            }
            const typeChanged = groupSelected !== (form.dataset.originalGroup === 'true');
            const typeNote = form.querySelector('[data-chat-type-note]');
            if (typeNote) {
                typeNote.hidden = !typeChanged;
                typeNote.textContent = typeChanged ? '保存后将重新加载对应设置' : '';
            }
        };

        const updateSummary = () => {
            form.querySelectorAll('.chat-policy-plugin-toggle').forEach(syncPlugin);
            const selectedCount = form.querySelectorAll('.chat-policy-plugin.selected').length;
            form.querySelectorAll('[data-plugin-tab-count]').forEach(item => { item.textContent = selectedCount; });
            form.querySelectorAll('.chat-policy-state-toggle').forEach(card => {
                const input = card.querySelector('input[type="checkbox"]');
                card.classList.toggle('is-on', Boolean(input?.checked));
            });
            const assistantEnabled = Boolean(form.elements.assistant_enabled?.checked);
            form.querySelector('.chat-assistant-columns')?.classList.toggle('is-assistant-disabled', !assistantEnabled);
            const disabledBanner = form.querySelector('[data-assistant-disabled-banner]');
            if (disabledBanner) disabledBanner.hidden = assistantEnabled;
        };

        form.querySelectorAll('[data-chat-policy-tab]').forEach(button => {
            const pane = button.dataset.chatPolicyTab;
            button.id = `chat-${pane}-tab`;
            button.setAttribute('role', 'tab');
            button.setAttribute('aria-controls', `chat-${pane}-panel`);
            button.tabIndex = button.classList.contains('active') ? 0 : -1;
            const panel = form.querySelector(`[data-chat-policy-pane="${pane}"]`);
            if (panel) {
                panel.id = `chat-${pane}-panel`;
                panel.setAttribute('role', 'tabpanel');
                panel.setAttribute('aria-labelledby', button.id);
            }
            button.addEventListener('click', () => {
                this.switchChatPolicyPane(pane);
                if (location.hash !== '#' + pane) history.pushState({ tab: 'users' }, '', '#' + pane);
            });
            button.addEventListener('keydown', event => {
                if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
                event.preventDefault();
                const tabs = [...form.querySelectorAll('[data-chat-policy-tab]')];
                const index = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
                    : (tabs.indexOf(button) + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
                tabs[index].click();
                tabs[index].focus();
            });
        });
        const pluginSearch = form.querySelector('[data-plugin-search-input]');
        const applyPluginFilter = () => {
            const query = String(pluginSearch?.value || '').trim().toLowerCase();
            const activeFilter = form.querySelector('[data-plugin-filter].active')?.dataset.pluginFilter || 'enabled';
            let visible = 0;
            form.querySelectorAll('[data-plugin-card]').forEach(card => {
                const matchesQuery = !query || String(card.dataset.pluginSearch || '').includes(query);
                const matchesFilter = activeFilter === 'all' || card.classList.contains('selected');
                const show = matchesQuery && matchesFilter;
                card.classList.toggle('d-none', !show);
                if (show) visible += 1;
            });
            form.querySelector('[data-plugin-filter-empty]')?.classList.toggle('d-none', visible > 0);
        };
        pluginSearch?.addEventListener('input', this.debounce(applyPluginFilter, 100));
        form.querySelectorAll('[data-plugin-filter]').forEach(button => button.addEventListener('click', () => {
            form.querySelectorAll('[data-plugin-filter]').forEach(item => item.classList.toggle('active', item === button));
            applyPluginFilter();
        }));

        form.addEventListener('change', () => {
            syncDependentControls();
            updateSummary();
            applyPluginFilter();
            this.syncChatPolicyDirty(form);
        });
        form.addEventListener('input', this.debounce(() => this.syncChatPolicyDirty(form), 60));
        syncDependentControls();
        updateSummary();
        applyPluginFilter();
        form._initialSnapshot = this.serializeChatPolicyForm(form);
        this.syncChatPolicyDirty(form);
    },

    switchChatPolicyPane(pane) {
        const form = document.getElementById('chatPolicyForm');
        if (!form || !['assistant', 'plugins', 'permissions', 'advanced'].includes(pane)) return;
        this.chatPolicyActivePane = pane;
        form.querySelectorAll('[data-chat-policy-tab]').forEach(button => {
            const active = button.dataset.chatPolicyTab === pane;
            button.classList.toggle('active', active);
            button.setAttribute('aria-selected', String(active));
            button.tabIndex = active ? 0 : -1;
        });
        form.querySelectorAll('[data-chat-policy-pane]').forEach(panel => {
            panel.classList.toggle('active', panel.dataset.chatPolicyPane === pane);
        });
    },

    serializeChatPolicyForm(form) {
        if (!form) return '';
        const values = [...form.querySelectorAll([
            'input[name]',
            'select[name]',
            'textarea[name]',
            '.chat-policy-plugin-toggle',
            '.chat-policy-plugin-mention',
            '.chat-policy-plugin-push'
        ].join(', '))].map(control => ({
            name: control.name,
            type: control.type,
            value: control.value,
            checked: ['checkbox', 'radio'].includes(control.type) ? control.checked : null,
            disabled: control.disabled
        }));
        return JSON.stringify(values);
    },

    isChatPolicyDirty() {
        const form = document.getElementById('chatPolicyForm');
        return Boolean(form?._initialSnapshot && this.serializeChatPolicyForm(form) !== form._initialSnapshot);
    },

    updateChatSources(form) {
        const roleSelect = form.elements.role_id;
        const profileSelect = form.elements.codex_profile_id;
        const role = App.selectedChatRole(form);
        const profiles = App._managedChatProfilesData;
        const profile = profiles?.profiles?.find(p => p.name === (profileSelect.value || profiles.default_profile_id));
        const source = selection => selection ? '本聊天指定' : '跟随全局';
        const roleName = role?.display_name || role?.name || '未找到可用角色';
        const roleScope = (App._assistantChats || []).filter(chat => role && chat.role?.id === role.id).length;
        const engine = { codex: 'Codex', opencode: 'OpenCode', antigravity: 'Antigravity' };
        const profileLabel = profile ? [engine[profile.engine] || profile.engine, profile.model].filter(Boolean).join(' · ') : '暂无可用账号';
        form.querySelector('[data-profile-source]').textContent = source(profileSelect.value) + ' · ' + profileLabel;
        form.querySelector('[data-role-source]').textContent = source(roleSelect.value) + ' · '
            + (roleSelect.value && role ? `已有 ${roleScope} 个聊天使用` : roleName);
        form.querySelector('[data-copy-role]').disabled = !role;
        for (const input of form.querySelectorAll('.chat-policy-state-toggle input[type=checkbox]')) {
            const label = input.closest('.chat-policy-state-toggle').querySelector('small');
            if (!label) continue;
            label._savedStatus ??= [...label.childNodes];
            if (input.checked !== input.defaultChecked) label.textContent = input.checked ? '保存后开启' : '保存后关闭';
            else if (label.firstChild !== label._savedStatus[0]) label.replaceChildren(...label._savedStatus);
        }
    },

    syncChatPolicyDirty(form = document.getElementById('chatPolicyForm')) {
        if (!form || !form.isConnected || form.inert) return;
        this.updateChatSources(form);
        const dirty = Boolean(form._initialSnapshot && this.serializeChatPolicyForm(form) !== form._initialSnapshot);
        const note = document.getElementById('chatPolicyDirtyNote');
        ConsoleNav.draft('users', dirty);
        if (note) note.hidden = !dirty;
        const discardButton = document.getElementById('chatPolicyDiscardButton');
        const conflict = !form.querySelector('[data-chat-conflict]').hidden;
        if (discardButton) discardButton.hidden = !dirty && !conflict;
        const button = document.getElementById('chatPolicySaveButton');
        if (!button) return;
        button.disabled = !dirty;
        button.classList.toggle('is-dirty', dirty);
        button.classList.remove('is-saving');
        const label = button.querySelector('span');
        if (label) label.textContent = dirty ? '保存并生效' : conflict ? '有更新' : '已保存';
    },

    setChatPolicySaving(saving) {
        const button = document.getElementById('chatPolicySaveButton');
        if (!button) return;
        button.disabled = Boolean(saving);
        button.classList.toggle('is-saving', Boolean(saving));
        const label = button.querySelector('span');
        if (label) label.textContent = saving ? '正在保存…' : '保存并生效';
    },

    renderUnmanagedChatPolicy(chatName) {
        const note = document.getElementById('chatPolicyDirtyNote');
        if (note) note.hidden = true;
        const discardButton = document.getElementById('chatPolicyDiscardButton');
        if (discardButton) discardButton.hidden = true;
        const container = document.getElementById('userPermissionsPanelContainer');
        if (!container) return;
        container.removeAttribute('aria-busy');
        const saveButton = document.getElementById('chatPolicySaveButton');
        if (saveButton) {
            saveButton.disabled = true;
            saveButton.classList.remove('is-dirty', 'is-saving');
            const label = saveButton.querySelector('span');
            if (label) label.textContent = '已保存';
        }
        container.innerHTML = `
            <div class="chat-policy-unmanaged">
                <span><i class="bi bi-shield-plus"></i></span>
                <h3>${this.escapeHtml(chatName)}</h3>
                <p>微信正在监听这个聊天，但它还没有受控策略。先确认聊天类型，再配置 Assistant、Codex 权限或独立插件。</p>
                <div><button class="btn btn-primary" onclick="App.adoptActiveChat(this.dataset.chat, false)" data-chat="${this.escapeHtml(chatName)}"><i class="bi bi-person me-1"></i>作为私聊管理</button><button class="btn btn-outline-primary" onclick="App.adoptActiveChat(this.dataset.chat, true)" data-chat="${this.escapeHtml(chatName)}"><i class="bi bi-people me-1"></i>作为群聊管理</button></div>
            </div>`;
    },

    renderLogs(content, searchKeyword) {
        const container = document.getElementById('logContent');
        if (!container) return Promise.resolve({ matchCount: 0 });

        if (!content) {
            container.innerHTML = '<div class="logs-placeholder"><i class="bi bi-inbox"></i><span>无日志内容</span></div>';
            return Promise.resolve({ matchCount: 0 });
        }

        const lines = content.split('\n');
        const keyword = String(searchKeyword || '').trim();
        const literalPattern = keyword.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
        let matchCount = 0;

        const renderSyntax = segment => {
            let escaped = this.escapeHtml(segment);
            escaped = escaped.replace(
                /\[(ERROR|WARNING|INFO|DEBUG|CRITICAL|FATAL)\]/gi,
                '<span class="log-level log-level-$1">[$1]</span>'
            );
            escaped = escaped.replace(
                /(\[([a-zA-Z_][a-zA-Z0-9_.]*)\])/g,
                '<span class="log-module">$1</span>'
            );
            return escaped.replace(
                /(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:,\d{3})?)/g,
                '<span class="log-time">$1</span>'
            );
        };

        const renderHighlightedLine = line => {
            if (!literalPattern) return renderSyntax(line);
            const regex = new RegExp(literalPattern, 'gi');
            let cursor = 0;
            let html = '';
            let match;
            while ((match = regex.exec(line)) !== null) {
                html += renderSyntax(line.slice(cursor, match.index));
                const matchIndex = matchCount++;
                html += `<mark class="log-search-match" data-log-match-index="${matchIndex}">${renderSyntax(match[0])}</mark>`;
                cursor = regex.lastIndex;
            }
            return html + renderSyntax(line.slice(cursor));
        };

        const renderLine = (line, lineNo) => {
            let lineClass = '';

            // Detect log level for line coloring
            if (/\[ERROR\]|Traceback|Error:|exception/i.test(line)) {
                lineClass = 'log-error';
            } else if (/\[WARNING\]|WARNING:/i.test(line)) {
                lineClass = 'log-warn';
            } else if (/\[(CRITICAL|FATAL)\]/i.test(line)) {
                lineClass = 'log-critical';
            }

            const escaped = renderHighlightedLine(line);
            return `<div class="log-line ${lineClass}" data-line="${lineNo}">` +
                `<span class="log-ln">${lineNo}</span>` +
                `<span class="log-text">${escaped}</span>` +
                `</div>`;
        };

        // Save current scroll position to prevent jumping
        const prevScrollTop = container.scrollTop;
        const prevScrollHeight = container.scrollHeight;
        const isAtBottom = container.scrollHeight - container.scrollTop <= container.clientHeight + 10;

        let html = '';
        for (let index = 0; index < lines.length; index++) {
            html += renderLine(lines[index], index + 1);
        }

        container.innerHTML = html;

        // Restore scroll position if not following
        if (!isAtBottom) {
            // Adjust scroll position based on height difference if lines were added
            const heightDiff = container.scrollHeight - prevScrollHeight;
            if (heightDiff > 0) {
                 container.scrollTop = prevScrollTop + heightDiff;
            } else {
                 container.scrollTop = prevScrollTop;
            }
        }

        return Promise.resolve({ matchCount });
    },

    renderCapabilitySettingsForm(settings, capability = {}) {
        const overrideCount = Number(settings.chat_override_count || 0);
        const overrideSuffix = overrideCount > 0
            ? ` 当前有 ${overrideCount} 个聊天使用了独立配置，修改默认配置仅对未自定义的聊天生效。`
            : '';
        if (settings.layout === 'simple') {
            return `<div class="cap-settings-shell cap-settings-shell-simple" data-capability-id="${this.escapeHtml(settings.capability_id || '')}">
                <main class="cap-settings-main">
                    <form id="capabilitySettingsForm">${this.renderTranslationSettingsView(settings, {scope: 'global', notice: `${settings.notice || ''}${overrideSuffix}`})}</form>
                </main>
            </div>`;
        }
        const groups = settings.groups || [];
        const editableFields = groups.flatMap(group => group.fields || []).filter(field => !field.deprecated);
        const hasBasicFields = editableFields.some(field => field.level === 'basic');
        const levelFilter = hasBasicFields ? 'basic' : 'all';

        const nav = groups.map(group => {
            const visibleCount = (group.fields || []).filter(field => !field.deprecated).length;
            if (!visibleCount) return '';
            return `<button type="button" class="cap-settings-nav-item" data-settings-anchor="cap-settings-${this.escapeHtml(group.id)}">
                <span>${this.escapeHtml(group.title)}</span><small data-settings-visible-count>${visibleCount}</small>
            </button>`;
        }).join('');

        const sections = groups.map(group => {
            const fields = (group.fields || []).filter(field => !field.deprecated);
            if (!fields.length) return '';
            const fieldHtml = fields.map(field => this.renderCapabilitySettingsField(field)).join('');
            return `<section class="cap-settings-section" id="cap-settings-${this.escapeHtml(group.id)}">
                <header><div><h3>${this.escapeHtml(group.title)}</h3><p>${this.escapeHtml(group.description || '')}</p></div></header>
                <div class="cap-settings-fields">${fieldHtml}</div>
            </section>`;
        }).join('');

        return `
            <div class="cap-settings-shell" data-level-filter="${levelFilter}" data-capability-id="${this.escapeHtml(settings.capability_id || '')}">
                <aside class="cap-settings-aside">
                    <div class="cap-settings-capability">
                        <span class="capability-icon"><i class="bi ${this.escapeHtml(capability.icon || 'bi-sliders')}"></i></span>
                        <div><strong>${this.escapeHtml(capability.display_name || settings.capability_id)}</strong><small>${Number(settings.field_count || 0)} 项默认配置</small></div>
                    </div>
                    <nav class="cap-settings-nav">${nav}</nav>
                </aside>
                <main class="cap-settings-main">
                    <div class="cap-settings-toolbar">
                        <div class="cap-settings-search"><i class="bi bi-search"></i><input type="search" id="capabilitySettingsSearch" placeholder="搜索设置"></div>
                        <div class="btn-group btn-group-sm" role="group" aria-label="设置级别">
                            <button type="button" class="btn btn-outline-secondary ${levelFilter === 'basic' ? 'active' : ''}" data-settings-level="basic">常用</button>
                            <button type="button" class="btn btn-outline-secondary ${levelFilter === 'all' ? 'active' : ''}" data-settings-level="all">全部</button>
                        </div>
                    </div>
                    <div class="cap-settings-notice"><i class="bi bi-globe2"></i><span>${this.escapeHtml(`${settings.notice || '这里设置该能力对所有聊天的默认行为。'}${overrideSuffix}`)}</span></div>
                    ${(capability.features || []).includes('push') ? `<details class="cap-settings-section cap-push-settings" data-settings-persistent aria-label="推送接收对象">
                        <summary>
                            <strong>推送接收对象</strong>
                            <span class="small text-muted text-truncate" data-push-summary>正在加载…</span>
                            <span class="cap-push-action">选择对象 <i class="bi bi-chevron-down"></i></span>
                        </summary>
                        <div class="cap-push-body"><p class="small text-muted mb-2">仅设置当前插件的接收对象，点击底部“保存设置”一起保存。</p>
                        <input type="search" class="form-control form-control-sm mb-2" data-push-search placeholder="搜索聊天名称" aria-label="搜索推送接收对象">
                        <div data-push-recipients>正在加载接收对象…</div></div>
                    </details>` : ''}
                    <form id="capabilitySettingsForm">${sections}</form>
                    <div class="cap-settings-empty d-none" id="capabilitySettingsEmpty">没有匹配的设置</div>
                </main>
            </div>`;
    },

    translationLanguageAliases: {
        'zh': '中文', 'zh-cn': '中文', '中文简体': '中文', '简体中文': '中文', '汉语': '中文',
        'en': '英文', '英语': '英文', 'english': '英文',
        'bg': '保加利亚语', 'български': '保加利亚语', 'bulgarian': '保加利亚语',
        'ja': '日文', '日语': '日文', '日本語': '日文', 'japanese': '日文',
        'ko': '韩文', '韩语': '韩文', 'korean': '韩文',
        'ru': '俄文', '俄语': '俄文', 'russian': '俄文',
        'de': '德文', '德语': '德文', 'german': '德文',
        'fr': '法文', '法语': '法文', 'french': '法文',
        'es': '西班牙文', '西班牙语': '西班牙文', 'spanish': '西班牙文',
        'pt': '葡萄牙文', '葡萄牙语': '葡萄牙文',
        'it': '意大利文', '意大利语': '意大利文',
        'ar': '阿拉伯文', '阿拉伯语': '阿拉伯文',
        'th': '泰文', '泰语': '泰文', 'vi': '越南文', '越南语': '越南文',
        'zh-tw': '繁体中文', 'zh-hant': '繁体中文', '中文繁体': '繁体中文'
    },
    translationNativeNames: {
        '中文': '中文', '英文': 'English', '保加利亚语': 'Български', '日文': '日本語',
        '韩文': '한국어', '俄文': 'Русский', '德文': 'Deutsch', '法文': 'Français',
        '西班牙文': 'Español', '葡萄牙文': 'Português', '意大利文': 'Italiano',
        '阿拉伯文': 'العربية', '泰文': 'ไทย', '越南文': 'Tiếng Việt', '繁体中文': '繁體中文'
    },

    normalizeTranslationLanguage(value) {
        const text = String(value ?? '').trim();
        return this.translationLanguageAliases[text.toLowerCase()] || text;
    },

    translationNativeName(value) {
        return this.translationNativeNames[value] || value;
    },

    translationLanguageList(value) {
        if (Array.isArray(value)) return value.map(item => this.normalizeTranslationLanguage(item || ''));
        if (typeof value === 'string' && value.trim()) {
            try {
                const parsed = JSON.parse(value);
                if (Array.isArray(parsed)) return parsed.map(item => this.normalizeTranslationLanguage(item || ''));
            } catch (_) { /* treated as a separated list below */ }
            return value.split(/[、,，\n]/).map(item => this.normalizeTranslationLanguage(item)).filter(Boolean);
        }
        return ['', ''];
    },

    renderTranslationGlobalNote(notice = '') {
        const trimmed = String(notice || '').trim();
        const extra = trimmed && trimmed !== '这里设置该能力对所有聊天的默认行为。' ? `<small class="d-block text-muted mt-1">${this.escapeHtml(trimmed)}</small>` : '';
        return `<section class="translation-scope is-global">
            <div class="translation-scope-copy"><strong><i class="bi bi-globe2" aria-hidden="true"></i>默认配置</strong>${extra}</div>
        </section>`;
    },

    renderTranslationScope(chatName, customized, overrides) {
        return this.renderChatConfigHeader(customized);
    },

    renderChatConfigHeader(customized) {
        return `<div class="chat-config-header"><span data-chat-config-status>${customized?'已自定义':'默认配置'}</span><button type="button" class="btn btn-sm btn-outline-secondary" data-chat-config-reset ${customized?'':'disabled'}>恢复默认</button></div>`;
    },

    renderTranslationSettingsView(settings, {scope = 'global', chatName = '', notice = ''} = {}) {
        const fields = Object.fromEntries((settings.groups || []).flatMap(group => group.fields || []).map(field => [field.key, field]));
        const chatConfig = settings.chat_config || null;
        const overrides = chatConfig?.overrides || {};
        const defaults = chatConfig?.defaults || {};
        const effective = chatConfig?.effective || {};
        const languagesField = fields.languages || {};
        const promptField = fields.prompt_template || {};
        const languages = this.translationLanguageList(scope === 'chat' ? (effective.languages || languagesField.value) : languagesField.value);
        const prompt = String(scope === 'chat' ? (effective.prompt_template ?? promptField.value ?? '') : (promptField.value ?? ''));
        const standardPrompt = String(promptField.default || '');
        const suggestions = languagesField.suggestions || [];
        const customized = scope === 'chat' && Object.keys(overrides).length > 0;
        const id = 'cap-cfg-languages';
        const promptId = 'cap-cfg-prompt_template';
        return `<div class="translation-settings" data-translation-settings data-scope="${scope}"
            data-chat-name="${this.escapeHtml(chatName)}" data-standard-prompt="${this.escapeHtml(standardPrompt)}"
            data-defaults="${this.escapeHtml(JSON.stringify(scope === 'chat' ? defaults : null))}">
            ${scope === 'chat' ? this.renderTranslationScope(chatName, customized, overrides) : this.renderTranslationGlobalNote(notice)}
            <div class="translation-body" data-translation-body>
                <section class="translation-section">
                    <header class="translation-section-head">
                        <div><h4>互译方式</h4><p>自动识别原文语言，只输出其余语言；顺序就是输出顺序。</p></div>
                        <div class="translation-section-actions">
                            <div class="translation-mode" role="radiogroup" aria-label="互译模式">
                                <button type="button" role="radio" aria-checked="false" data-language-mode="2">双语互译</button>
                                <button type="button" role="radio" aria-checked="false" data-language-mode="3">三语互译</button>
                            </div>
                        </div>
                    </header>
                    <input type="hidden" id="${id}" data-config-key="languages" data-config-type="array" data-config-control="languages" value="${this.escapeHtml(JSON.stringify(languages))}">
                    <datalist id="${id}-options">${suggestions.map(item => `<option value="${this.escapeHtml(item)}"></option>`).join('')}</datalist>
                    <div class="translation-language-list" data-language-rows></div>
                    <p class="translation-example" data-language-example></p>
                    <div class="translation-chips" data-language-chips></div>
                    <p class="translation-inline-error" data-language-error hidden></p>
                </section>
                <section class="translation-section">
                    <header class="translation-section-head">
                        <div><h4>翻译要求</h4><p>语言名单自动填入提示词；可补充语气、行业和术语要求。</p></div>
                        <div class="translation-section-actions">
                            <span class="translation-status-chip" data-prompt-status></span>
                            <button type="button" class="translation-text-button" data-prompt-toggle>展开编辑</button>
                        </div>
                    </header>
                    <div class="translation-prompt-editor" data-prompt-editor hidden>
                        <textarea class="form-control" id="${promptId}" rows="10" data-config-key="prompt_template" data-config-type="string">${this.escapeHtml(prompt)}</textarea>
                        <p class="translation-inline-error" data-prompt-error hidden></p>
                        <div class="translation-prompt-tools">
                            <span class="translation-variable-label">插入变量</span>
                            <button type="button" class="translation-var-chip" data-insert-variable="language_names">${'${language_names}'}</button>
                            <button type="button" class="translation-var-chip" data-insert-variable="language_count">${'${language_count}'}</button>
                            <button type="button" class="translation-text-button" data-standard-template="${this.escapeHtml(standardPrompt)}">恢复内置模板</button>
                        </div>
                        <div class="translation-template-bar">
                            <label class="translation-template-label" for="${promptId}-template">我的模板</label>
                            <select class="form-select" id="${promptId}-template" data-config-template-select aria-label="我的模板"><option value="">正在加载…</option></select>
                            <button type="button" class="btn btn-sm btn-outline-secondary" data-template-load>导入</button>
                            <details class="chat-template-manager" data-template-manage>
                                <summary>管理 <span aria-hidden="true">⌄</span></summary>
                                <div class="chat-template-panel">
                                    <label>模板名称<input class="form-control" maxlength="80" data-template-name placeholder="为这组语言和提示词命名" aria-label="模板名称"></label>
                                    <div class="chat-template-actions">
                                        <button type="button" class="btn btn-sm btn-outline-primary" data-template-create>另存为</button>
                                        <button type="button" class="btn btn-sm btn-outline-secondary" data-template-update>覆盖所选</button>
                                        <button type="button" class="btn btn-sm btn-outline-secondary" data-template-rename>重命名</button>
                                        <button type="button" class="btn btn-sm btn-outline-danger" data-template-delete>删除</button>
                                    </div>
                                    <p>模板保存这组语言与提示词，导入后仍可单独修改。</p>
                                </div>
                            </details>
                        </div>
                        <div class="chat-template-status" data-template-status role="status"></div>
                    </div>
                </section>
                <section class="translation-section translation-preview-section" data-translation-preview>
                    <details class="translation-preview">
                        <summary><span>试译检查</span><span class="translation-preview-summary">只调用模型，不发送微信 <span aria-hidden="true">⌄</span></span></summary>
                        <div class="translation-preview-content">
                            <textarea class="form-control" rows="2" maxlength="12000" data-translation-sample placeholder="输入一段原文，检查翻译效果…" aria-label="试译原文"></textarea>
                            <div class="translation-preview-actions">
                                <button type="button" class="btn btn-sm btn-outline-primary" data-preview-translation>试译 · 调用模型</button>
                                <button type="button" class="translation-text-button" data-preview-prompt>查看最终提示词</button>
                            </div>
                            <pre data-translation-result hidden></pre>
                        </div>
                    </details>
                </section>
            </div>
        </div>`;
    },

    bindTranslationSettings(root, options = {}) {
        root.querySelectorAll('[data-translation-settings]').forEach(editor => {
            if (editor._bound) return;
            editor._bound = true;
            const scope = editor.dataset.scope || 'global';
            const hidden = editor.querySelector('[data-config-key="languages"]');
            const rows = editor.querySelector('[data-language-rows]');
            const textarea = editor.querySelector('[data-config-key="prompt_template"]');
            const languageError = editor.querySelector('[data-language-error]');
            const promptError = editor.querySelector('[data-prompt-error]');
            const defaults = JSON.parse(editor.dataset.defaults || 'null') || {};
            const standardPrompt = editor.dataset.standardPrompt || '';
            const suggestions = [...editor.querySelectorAll(`#${hidden.id}-options option`)].map(option => option.value);
            const chipsBox = editor.querySelector('[data-language-chips]');
            const modeButtons = [...editor.querySelectorAll('[data-language-mode]')];
            const promptEditor = editor.querySelector('[data-prompt-editor]');
            const promptToggle = editor.querySelector('[data-prompt-toggle]');
            const promptStatus = editor.querySelector('[data-prompt-status]');
            const promptReset = editor.querySelector('[data-field-reset-wrap="prompt_template"]');
            const languageReset = editor.querySelector('[data-field-reset-wrap="languages"]');
            const summaryLanguages = editor.querySelector('[data-summary-languages]');
            const summaryPrompt = editor.querySelector('[data-summary-prompt]');
            const scopeToggle = editor.querySelector('[data-scope-toggle]');
            const listId = hidden.id;

            const readRaw = () => [...rows.querySelectorAll('input')].map(input => input.value.trim());
            const readValues = () => readRaw().map(value => this.normalizeTranslationLanguage(value));

            const validate = () => {
                const languages = readValues();
                let message = '';
                if (languages.some(value => !value)) message = '请填写全部语言名称';
                else if (languages.length !== 2 && languages.length !== 3) message = '请选择 2 或 3 种互译语言';
                else if (new Set(languages.map(value => value.toLowerCase())).size !== languages.length) message = '同一种语言只能出现一次';
                else if (languages.some(value => !/^[\p{L}\p{N}][\p{L}\p{N}_ ()（）.\-]{0,39}$/u.test(value))) message = '语言名称须为 1–40 个字母、文字、数字、空格或括号';
                const prompt = textarea.value;
                const promptMessage = prompt.trim() ? '' : '提示词不能为空';
                languageError.hidden = !message;
                languageError.textContent = message;
                promptError.hidden = !promptMessage;
                promptError.textContent = promptMessage;
                return {valid: !message && !promptMessage, message: message || promptMessage, values: {languages, prompt_template: prompt}};
            };

            const state = () => {
                const validity = validate();
                const enabled = scope === 'global' || !scopeToggle || scopeToggle.checked;
                return {scopeEnabled: enabled, valid: validity.valid, message: validity.message, values: validity.values};
            };

            const syncStatus = () => {
                if (scope === 'chat') {
                    const languages = readValues();
                    const languageCustom = JSON.stringify(languages) !== JSON.stringify(this.translationLanguageList(defaults.languages));
                    const promptCustom = textarea.value !== (defaults.prompt_template ?? '');
                    if (languageReset) languageReset.hidden = !languageCustom;
                    if (promptReset) promptReset.hidden = !promptCustom;
                    promptStatus.textContent = promptCustom ? '本聊天自定义' : '跟随默认';
                    promptStatus.classList.toggle('is-custom', promptCustom);
                } else {
                    const customized = textarea.value !== standardPrompt;
                    promptStatus.textContent = customized ? '已自定义' : '标准提示词';
                    promptStatus.classList.toggle('is-custom', customized);
                }
            };

            const renderExample = () => {
                const example = editor.querySelector('[data-language-example]');
                const languages = readValues().filter(Boolean);
                if (languages.length < 2) { example.textContent = ''; return; }
                const targets = languages.slice(1).map(value => this.translationNativeName(value));
                example.innerHTML = `<i class="bi bi-arrow-return-right" aria-hidden="true"></i>原文为<strong>${this.escapeHtml(languages[0])}</strong>时，输出 <strong>${this.escapeHtml(targets.join('、'))}</strong>`;
            };

            const addLanguage = name => {
                const next = readRaw();
                const existing = next.findIndex(value => this.normalizeTranslationLanguage(value).toLowerCase() === name.toLowerCase());
                if (existing >= 0) {
                    if (next.length <= 2) return;
                    next.splice(existing, 1);
                    renderRows(next);
                    sync();
                    return;
                }
                const empty = next.findIndex(value => !value);
                if (empty >= 0) next[empty] = name;
                else if (next.length < 3) next.push(name);
                else {
                    languageError.hidden = false;
                    languageError.textContent = '最多支持 3 种语言，请先移除一种。';
                    return;
                }
                renderRows(next);
                sync();
            };

            const renderChips = () => {
                const selected = new Set(readValues().filter(Boolean).map(value => value.toLowerCase()));
                const available = suggestions.filter(item => !selected.has(item.toLowerCase())).slice(0, 8);
                chipsBox.innerHTML = available.length
                    ? `<span class="translation-chips-label">常用</span>${available.map(item => `<button type="button" class="translation-chip" data-language-chip="${this.escapeHtml(item)}">＋ ${this.escapeHtml(item)}</button>`).join('')}<span class="translation-chips-hint">也可直接输入其他语言</span>`
                    : '<span class="translation-chips-hint">可直接输入其他语言，或从上方移除后重新选择。</span>';
                chipsBox.querySelectorAll('[data-language-chip]').forEach(button => {
                    button.addEventListener('click', () => addLanguage(button.dataset.languageChip));
                });
            };

            const renderSummary = () => {
                if (scope !== 'chat') return;
                if (summaryLanguages) summaryLanguages.textContent = this.translationLanguageList(defaults.languages).filter(Boolean).join('、') || '—';
                if (summaryPrompt) summaryPrompt.textContent = defaults.prompt_template ? '使用默认提示词' : '—';
            };

            const applyModeState = () => {
                const count = readRaw().length;
                modeButtons.forEach(button => {
                    const active = Number(button.dataset.languageMode) === count;
                    button.classList.toggle('active', active);
                    button.setAttribute('aria-checked', String(active));
                });
            };

            const notify = () => options.onChange?.(state());

            const sync = () => {
                hidden.value = JSON.stringify(readRaw());
                applyModeState();
                renderExample();
                renderChips();
                syncStatus();
                renderSummary();
                notify();
            };

            const renderRows = (values, focusIndex = -1) => {
                rows.innerHTML = values.map((value, index) => `<div class="translation-language-row" data-language-row>
                    <span class="translation-language-order">${index + 1}</span>
                    <input class="form-control" maxlength="40" list="${listId}-options" autocomplete="off" aria-label="语言 ${index + 1}" value="${this.escapeHtml(value)}">
                    <div class="translation-row-actions">
                        <button type="button" class="translation-icon-button" data-language-up title="上移" aria-label="上移语言 ${index + 1}" ${index === 0 ? 'disabled' : ''}>↑</button>
                        <button type="button" class="translation-icon-button" data-language-down title="下移" aria-label="下移语言 ${index + 1}" ${index === values.length - 1 ? 'disabled' : ''}>↓</button>
                        <button type="button" class="translation-icon-button" data-language-remove title="移除这种语言" aria-label="移除语言 ${index + 1}" ${values.length <= 2 ? 'disabled' : ''}>×</button>
                    </div>
                </div>`).join('');
                rows.querySelectorAll('[data-language-row]').forEach((row, index) => {
                    const input = row.querySelector('input');
                    input.addEventListener('input', sync);
                    input.addEventListener('blur', () => {
                        const normalized = this.normalizeTranslationLanguage(input.value);
                        if (normalized !== input.value) {
                            input.value = normalized;
                            sync();
                        }
                    });
                    row.querySelector('[data-language-up]').addEventListener('click', () => {
                        const next = readRaw();
                        [next[index - 1], next[index]] = [next[index], next[index - 1]];
                        renderRows(next, index - 1);
                        sync();
                    });
                    row.querySelector('[data-language-down]').addEventListener('click', () => {
                        const next = readRaw();
                        [next[index + 1], next[index]] = [next[index], next[index + 1]];
                        renderRows(next, index + 1);
                        sync();
                    });
                    row.querySelector('[data-language-remove]').addEventListener('click', () => {
                        const next = readRaw();
                        next.splice(index, 1);
                        renderRows(next);
                        sync();
                    });
                });
                if (focusIndex >= 0 && focusIndex < values.length) rows.querySelectorAll('input')[focusIndex].focus();
            };

            const applyValues = values => {
                if (scope === 'chat' && scopeToggle) {
                    scopeToggle.checked = true;
                    applyScope();
                }
                renderRows(this.translationLanguageList(values.languages));
                textarea.value = String(values.prompt_template ?? '');
                promptEditor.hidden = false;
                promptToggle.textContent = '收起编辑';
                sync();
            };

            const applyScope = () => {
                const enabled = scope === 'global' || !scopeToggle || scopeToggle.checked;
                const body = editor.querySelector('[data-translation-body]');
                const summary = editor.querySelector('[data-scope-summary]');
                if (body) body.hidden = scope === 'chat' && !enabled;
                if (summary) summary.hidden = scope !== 'chat' || enabled;
            };

            modeButtons.forEach(button => button.addEventListener('click', async () => {
                const target = Number(button.dataset.languageMode);
                if (target === readRaw().length) return;
                if (target === 3) {
                    renderRows([...readRaw(), ''], readRaw().length);
                    sync();
                    return;
                }
                const third = readRaw()[2]?.trim();
                if (third && !await UI.confirm(`将移除「${third}」，只保留双语互译。确定继续吗？`, {title: '切换为双语', confirmText: '切换为双语', variant: 'danger'})) return;
                renderRows(readRaw().slice(0, 2));
                sync();
            }));

            promptToggle.addEventListener('click', () => {
                const open = promptEditor.hidden;
                promptEditor.hidden = !open;
                promptToggle.textContent = open ? '收起编辑' : '展开编辑';
            });
            textarea.addEventListener('input', sync);
            editor.querySelectorAll('[data-insert-variable]').forEach(button => button.addEventListener('click', () => {
                const token = '${' + button.dataset.insertVariable + '}';
                const start = textarea.selectionStart ?? textarea.value.length;
                const end = textarea.selectionEnd ?? start;
                textarea.setRangeText(token, start, end, 'end');
                textarea.dispatchEvent(new Event('input', {bubbles: true}));
            }));
            editor.querySelectorAll('[data-standard-template]').forEach(button => button.addEventListener('click', () => {
                textarea.value = button.dataset.standardTemplate;
                promptEditor.hidden = false;
                promptToggle.textContent = '收起编辑';
                sync();
            }));
            editor.querySelectorAll('[data-field-reset]').forEach(button => button.addEventListener('click', () => {
                const key = button.dataset.fieldReset;
                if (key === 'languages') renderRows(this.translationLanguageList(defaults.languages));
                if (key === 'prompt_template') textarea.value = defaults.prompt_template ?? '';
                sync();
            }));

            if (scope === 'chat' && textarea.value !== (defaults.prompt_template ?? '')) {
                promptEditor.hidden = false;
                promptToggle.textContent = '收起编辑';
            }
            renderRows(this.translationLanguageList(JSON.parse(hidden.value)));
            editor._sync = sync;
            editor._translationState = state;
            editor._apply = applyValues;
            editor._applyScope = applyScope;
            applyScope();
            sync();
            const initial = state();
            editor._initialSignature = JSON.stringify({enabled: initial.scopeEnabled, values: initial.values});
        });
    },

    translationState(root) {
        const editor = root?.querySelector?.('[data-translation-settings]');
        return editor?._translationState
            ? editor._translationState()
            : {scopeEnabled: true, valid: true, message: '', values: {languages: [], prompt_template: ''}};
    },

    readTranslationValues(root, fallback = null) {
        const state = this.translationState(root);
        if (!state.scopeEnabled && fallback) {
            return {languages: this.translationLanguageList(fallback.languages), prompt_template: String(fallback.prompt_template ?? '')};
        }
        return state.values;
    },

    applyTranslationValues(root, values) {
        root.querySelectorAll('[data-translation-settings]').forEach(editor => editor._apply?.(values));
    },

    pluginChatPatch(values, config, reset = false) {
        const initial = reset ? config.defaults : config.effective;
        const set = {};
        for (const [key, value] of Object.entries(values)) {
            if (JSON.stringify(value) !== JSON.stringify(initial[key])) set[key] = value;
        }
        if (reset && Object.keys(config.overrides || {}).length) {
            if (!Object.keys(set).length) return {set: {}, reset_all: true};
            return {set, reset_fields: Object.keys(config.overrides).filter(key => !Object.hasOwn(set, key))};
        }
        return Object.keys(set).length ? {set} : null;
    },

    collectTranslationChatPatch(root, chatConfig) {
        const editor = root.querySelector('[data-translation-settings]');
        if (!editor?._translationState) return null;
        const state = editor._translationState();
        if (!state.valid) throw Error(state.message);
        return this.pluginChatPatch(state.values, chatConfig, Boolean(root._resetDefaults));
    },

    setPluginScopeBadge(form, pluginName, customized) {
        const card = form?.querySelector?.(`[data-plugin-card="${pluginName}"]`);
        const badge = card?.querySelector('[data-plugin-scope]');
        if (!badge) return;
        badge.textContent = customized ? '本聊天已自定义' : '跟随默认';
        badge.classList.toggle('is-custom', customized);
    },

    renderChatPluginSettingsForm(settings, draft = {}, {chatName = ''} = {}) {
        if (settings.capability_id === 'builtin_translation' && settings.chat_config) {
            return `<form id="chatPluginSettingsForm" class="translation-settings-form">${this.renderTranslationSettingsView(settings, {scope: 'chat', chatName})}</form>`;
        }
        const config = settings.chat_config;
        const customized = Object.keys(config.overrides || {}).length > 0;
        return `<form id="chatPluginSettingsForm" class="chat-config-form">${this.renderChatConfigHeader(customized)}<p class="text-danger small mt-2" data-chat-config-error role="alert" hidden></p>${settings.groups.map(group => `
            <details class="prompt-block" ${group.fields.some(field=>field.level==='basic')?'open':''}><summary>${this.escapeHtml(group.title)}</summary><div class="prompt-block-body">${group.fields.map(field => this.renderCapabilitySettingsField({...field, image_parent: config.defaults?.image_generation})).join('')}</div></details>`).join('')}</form>`;
    },

    renderCapabilitySettingsField(field, {compact = false} = {}) {
        const id = `cap-cfg-${field.key}`;
        const value = field.value ?? field.default ?? '';
        const common = `data-config-key="${this.escapeHtml(field.key)}" data-config-type="${this.escapeHtml(field.type)}" data-sensitive="${field.sensitive ? 'true' : 'false'}"`;
        const minimum = field.minimum !== null && field.minimum !== undefined ? ` min="${this.escapeHtml(String(field.minimum))}"` : '';
        const maximum = field.maximum !== null && field.maximum !== undefined ? ` max="${this.escapeHtml(String(field.maximum))}"` : '';
        const step = field.step !== null && field.step !== undefined ? ` step="${this.escapeHtml(String(field.step))}"` : (field.type === 'number' ? ' step="any"' : '');
        let control = '';

        if (field.key === 'image_generation') {
            control = ImageGeneration.policyEditor(value, null, `${common} data-config-control="json"`, field.image_parent || {}, false);
        } else if (!field.editable) {
            control = `<div class="cap-settings-readonly"><i class="bi bi-braces"></i><span>结构化配置将在专用编辑器中管理，当前已保护原值。</span></div>`;
        } else if (field.control === 'json' || field.type === 'object' || (field.type === 'array' && Array.isArray(value) && value.some(item=>typeof item!=='string'))) {
            control = `<textarea class="form-control font-monospace cap-settings-prompt-editor" id="${id}" rows="8" ${common} data-config-control="json">${this.escapeHtml(JSON.stringify(value, null, 2))}</textarea>`;
        } else if (field.type === 'boolean') {
            control = `<div class="form-check form-switch modern-toggle mb-0"><input class="form-check-input" type="checkbox" id="${id}" ${common} ${value ? 'checked' : ''}></div>`;
        } else if ((field.options || []).length) {
            const options = field.options.map(option => `<option value="${this.escapeHtml(String(option.value))}" ${String(value) === String(option.value) ? 'selected' : ''}>${this.escapeHtml(String(option.label))}</option>`).join('');
            control = `<select class="form-select" id="${id}" ${common}>${options}</select>`;
        } else if (field.type === 'array') {
            const text = Array.isArray(value) ? value.join('\n') : String(value || '');
            control = `<textarea class="form-control" id="${id}" rows="4" ${common}>${this.escapeHtml(text)}</textarea><small>每行一项</small>`;
        } else if (field.type === 'integer' || field.type === 'number') {
            control = `<input class="form-control" type="number" id="${id}" value="${this.escapeHtml(String(value))}" ${common}${minimum}${maximum}${step}>`;
        } else if (field.control === 'textarea') {
            control = `<textarea class="form-control font-monospace cap-settings-prompt-editor" id="${id}" rows="12" ${common}>${this.escapeHtml(String(value))}</textarea>`;
        } else {
            const inputType = field.sensitive ? 'password' : 'text';
            const placeholder = field.sensitive && field.configured ? '已配置；留空保持不变' : (field.placeholder || '');
            control = `<input class="form-control" type="${inputType}" id="${id}" value="${field.sensitive ? '' : this.escapeHtml(String(value))}" placeholder="${this.escapeHtml(placeholder)}" ${common}>`;
        }

        if (compact) return `<div class="chat-config-control">${control}</div>`;
        return `<div class="cap-settings-field ${field.control === 'languages' ? 'cap-settings-field-languages' : ''}" data-settings-level-value="${this.escapeHtml(field.level || 'basic')}" data-settings-search-value="${this.escapeHtml(`${field.title} ${field.description} ${field.key}`.toLowerCase())}">
            <div class="cap-settings-label"><label for="${id}">${this.escapeHtml(field.title)}</label><p>${this.escapeHtml(field.description || '')}</p>${field.level === 'developer' ? `<code>${this.escapeHtml(field.key)}</code>` : ''}</div>
            <div class="cap-settings-control">${control}</div>
        </div>`;
    },

    bindCapabilitySettingsControls(modalElement) {
        this.bindTranslationSettings(modalElement);
        const shell = modalElement.querySelector('.cap-settings-shell');
        if (!shell) return;
        const search = shell.querySelector('#capabilitySettingsSearch');
        if (!search) return;
        const filterButtons = shell.querySelectorAll('[data-settings-level]');

        const apply = () => {
            const query = (search?.value || '').trim().toLowerCase();
            const level = shell.dataset.levelFilter || 'all';
            let visibleFields = 0;
            shell.querySelectorAll('.cap-settings-field').forEach(field => {
                const levelMatch = level === 'all' || field.dataset.settingsLevelValue === 'basic';
                const searchMatch = !query || (field.dataset.settingsSearchValue || '').includes(query);
                const visible = levelMatch && searchMatch;
                field.classList.toggle('d-none', !visible);
                if (visible) visibleFields += 1;
            });
            shell.querySelectorAll('.cap-settings-section').forEach(section => {
                if (section.hasAttribute('data-settings-persistent')) return;
                section.classList.toggle('d-none', !section.querySelector('.cap-settings-field:not(.d-none)'));
            });
            shell.querySelectorAll('[data-settings-anchor]').forEach(button => {
                const section = shell.querySelector(`#${button.dataset.settingsAnchor}`);
                const count = section?.querySelectorAll('.cap-settings-field:not(.d-none)').length || 0;
                button.classList.toggle('d-none', count === 0);
                const badge = button.querySelector('[data-settings-visible-count]');
                if (badge) badge.textContent = String(count);
            });
            shell.querySelector('#capabilitySettingsEmpty')?.classList.toggle('d-none', visibleFields > 0);
        };


        search?.addEventListener('input', this.debounce(apply, 100));
        filterButtons.forEach(button => button.addEventListener('click', () => {
            shell.dataset.levelFilter = button.dataset.settingsLevel;
            filterButtons.forEach(item => item.classList.toggle('active', item === button));
            apply();
        }));
        shell.querySelectorAll('[data-settings-anchor]').forEach(button => button.addEventListener('click', () => {
            const section = shell.querySelector(`#${button.dataset.settingsAnchor}`);
            this.scrollIntoView(section);
        }));
        shell.querySelectorAll('[data-settings-jump]').forEach(button => button.addEventListener('click', () => {
            const targetId = `cap-settings-${button.dataset.settingsJump}`;
            this.scrollIntoView(shell.querySelector(`#${targetId}`));
        }));
        apply();
    },

    focusCapabilitySettingsGroup(modalElement, groupId) {
        const shell = modalElement?.querySelector('.cap-settings-shell');
        if (!shell || !groupId) return;
        const targetId = `cap-settings-${groupId}`;
        const target = shell.querySelector(`#${targetId}`);
        if (!target) return;
        if (!target.querySelector('.cap-settings-field:not(.d-none)')) {
            shell.querySelector('[data-settings-level="all"]')?.click();
        }
        shell.querySelectorAll('[data-settings-anchor]').forEach(button => {
            button.classList.toggle('active', button.dataset.settingsAnchor === targetId);
        });
        target.classList.add('is-focused');
        window.setTimeout(() => {
            this.scrollIntoView(target);
            window.setTimeout(() => target.classList.remove('is-focused'), 1400);
        }, 180);
    }
};

window.UI = UI;
