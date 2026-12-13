/** The sidebar, page headings, section links and quick finder share a directory. */
const ConsoleNav = {
    groups: [
        ['工作台', ['dashboard', 'users', 'roles', 'schedules']],
        ['AI 与扩展', ['codex', 'llm', 'media', 'plugins']],
        ['运维管理', ['usage', 'logs', 'terminal', 'settings']]
    ],
    pages: {
        dashboard: ['概览', 'grid', '微信连接、待处理事项和今日动态'],
        users: ['聊天管理', 'chat-square-text', '按群聊或私聊设置监听、回复与权限'],
        roles: ['助手与角色', 'person-badge', '管理可在多个聊天中使用的回复规则'],
        schedules: ['计划任务', 'calendar-check', '定时推送、执行记录与历史版本'],
        codex: ['AI 运行中心', 'cpu', '管理聊天回复使用的账号、引擎和模型'],
        llm: ['模型与路由', 'diagram-3', '连接模型并分配给插件和任务'],
        media: ['能力中心', 'grid', '查看聊天能力、模型和执行记录'],
        plugins: ['功能插件', 'puzzle', '管理插件默认设置与消息处理顺序'],
        usage: ['用量与调用', 'bar-chart', '查看模型消耗、费用和请求详情'],
        logs: ['运行日志', 'activity', '按服务、时间和关键词排查异常'],
        terminal: ['终端', 'terminal', '管理本机终端会话'],
        settings: ['系统设置', 'sliders', '管理本机服务、环境与数据']
    },
    // Page, panel id, title, icon, address, search terms.
    sections: [
        ['codex', 'runtimeProfiles', '回复账号', 'person-circle', '/ai-center', '聊天模型 切换模型 换模型 Profile 登录 默认账号 执行引擎 Codex ChatGPT OpenCode'],
        ['codex', 'codexGeminiReplySection', 'Gemini 服务', 'stars', '/ai-center/gemini', '最终回复 GIF 动图'],
        ['codex', 'runtimePermissions', '默认权限', 'shield-check', '/ai-center/permissions', '全局权限 联网 文件 工具'],
        ['codex', 'codexJobsList', '运行与会话', 'activity', '/ai-center/runs', '任务 状态 历史 中断 运行记录'],
        ['llm', 'llm-models', '模型连接', 'boxes', '/ai/models', '模型配置 API Key 供应商 密钥 接口'],
        ['llm', 'llm-mappings', '任务路由', 'diagram-3', '/ai/mappings', '任务模型 分配模型 映射 插件模型 备用模型'],
        ['llm', 'llm-proxy', '网络代理', 'globe', '/ai/network', '代理 网络连通性 proxy'],
        ['media', 'llm-capabilities', '能力总览', 'grid', '/ai/capabilities', '工具 调研 档案 续作 能力中心'],
        ['media', 'llm-advice', '方案策划', 'journal-text', '/ai/advice', 'Gemini Neon 复杂问答 方案 报告 创作'],
        ['media', 'llm-images', '图片生成', 'images', '/ai/images', '生图 渠道 绘图'],
        ['media', 'llm-creation', '音乐与视频', 'music-note-beamed', '/ai/creation', 'Flow Music 视频生成 音乐生成'],
        ['media', 'llm-traces', '执行记录', 'activity', '/ai/traces', '刘局 交付 成本 工具记录'],
        ['usage', 'llm-stats', '用量统计', 'graph-up', '/usage', '成本 Token'],
        ['usage', 'llm-history', '调用记录', 'journal-text', '/usage/calls', '请求 历史 错误']
    ],
    shortcuts: [
        ['users', '添加聊天', 'plus-circle', '/chats', '添加群聊 新增私聊', () => App.showAddUserModal()],
        ['users', 'AI 回复', 'stars', '/chats#assistant', '群设置 角色 接话 连续对话 昵称'],
        ['users', '聊天插件', 'puzzle', '/chats#plugins', '启用插件 群插件'],
        ['users', '安全与权限', 'shield-check', '/chats#permissions', '群权限 私聊权限 工具权限'],
        ['users', '忽略与高级', 'filter', '/chats#advanced', '黑名单 过滤'],
        ['roles', '角色库', 'person-badge', '/assistant/roles', '角色管理 提示词'],
        ['roles', '接话判断', 'chat-dots', '/assistant/judges', '主动参与 判断规则'],
        ['roles', '指令与测试', 'play-circle', '/assistant', '行为与测试 对话测试 基础指令', () => BotWorkbench.open()],
        ['roles', '助手默认设置', 'sliders', '/assistant', '全局设置 默认角色', () => App.showAssistantGlobalSettings()],
        ['plugins', '执行顺序', 'sort-down', '/plugins/routes', '模拟 消息路由 优先级'],
        ['settings', '基础设置', 'sliders', '/system', '机器人 身份 服务连接'],
        ['settings', '邮箱提醒', 'envelope', '/system/notifications', '通知 离线 告警 邮件'],
        ['settings', '组件与环境', 'box-arrow-up', '/system/tools', '更新 升级 Codex 工具 安装'],
        ['settings', '数据备份', 'shield-check', '/system/backups', '恢复 数据库'],
        ['settings', '存储管理', 'hdd', '/system/storage', '磁盘 缓存清理'],
        ['settings', '系统信息', 'info-circle', '/system/info', '运行参数 后台任务 变更记录']
    ],

    init() {
        const menu = document.querySelector('.sidebar-menu');
        menu.innerHTML = this.groups.map(([group, tabs]) =>
            `<div class="sidebar-section-label">${group}</div>` + tabs.map(tab => {
                const [title, icon] = this.pages[tab];
                return `<div class="nav-item"><a class="nav-link" data-tab="${tab}" href="${UI.routes[tab]}"><i class="bi bi-${icon}" aria-hidden="true"></i><span>${title}</span></a></div>`;
            }).join('')
        ).join('');
        for (const nav of document.querySelectorAll('[data-console-tabs]')) {
            const tab = nav.dataset.consoleTabs;
            nav.setAttribute('aria-label', this.pages[tab][0]);
            nav.innerHTML = this.sections.filter(row => row[0] === tab).map(([, id, title, icon, path]) =>
                `<a class="nav-link" id="${id}-tab" href="${path}" data-panel="${id}" aria-controls="${id}"><i class="bi bi-${icon}" aria-hidden="true"></i>${title}</a>`
            ).join('');
            nav.addEventListener('click', event => {
                const link = event.target.closest('a');
                if (!link || !this.plainClick(event)) return;
                event.preventDefault();
                if (link.classList.contains('active')) return;
                if (tab === 'codex') this.selectSection(link.dataset.panel);
                else LLMManager.activateSubTab(link.dataset.panel);
            });
        }
        this.setupFinder();
    },

    plainClick(event) {
        return !event.defaultPrevented && !event.metaKey && !event.ctrlKey && !event.altKey && !event.shiftKey && !event.button;
    },

    draft(tab, dirty, panel) {
        const link = document.querySelector(`.sidebar [data-tab="${tab}"]`);
        if (panel) {
            document.getElementById(panel + '-tab')?.toggleAttribute('data-draft', dirty);
            dirty = Boolean(document.querySelector(`[data-console-tabs="${tab}"] [data-draft]`));
        }
        link?.toggleAttribute('data-draft', dirty);
        link?.setAttribute('aria-label', this.pages[tab][0] + (dirty ? '，有未保存的更改' : ''));
    },

    sidebarTarget(link) {
        const tab = link.dataset.tab;
        if (!link.hasAttribute('data-draft')) return link.pathname;
        // Return to the relevant editor even if the user left via a different section.
        const section = document.querySelector(`[data-console-tabs="${tab}"] [data-draft]`);
        if (section) return section.pathname;
        if (tab === 'users') return '/chats#' + (UI.chatPolicyActivePane || 'assistant');
        if (tab === 'plugins') return '/plugins/routes';
        if (tab === 'settings' && document.querySelector('#systemEmailConsole [data-email-dirty]')) return '/system/notifications';
        return link.pathname;
    },

    heading(tab) {
        const [title, , hint] = this.pages[tab];
        document.title = title + ' · Mabobot';
        document.getElementById('pageTitle').textContent = title;
        document.getElementById('pageHint').textContent = hint;
        document.querySelector('[data-mobile-nav-current]').textContent = '当前页面 · ' + title;
    },

    sectionFor(tab) {
        const path = UI.normalizePath(location.pathname);
        if (tab === 'codex' && location.hash === '#gemini-reply') return 'codexGeminiReplySection';
        if (['/codex/runs', '/ai/sessions'].includes(path)) return 'codexJobsList';
        if (path === '/ai/calls') return 'llm-history';
        const rows = this.sections.filter(row => row[0] === tab);
        return (rows.find(row => row[4] === path) || rows[0])?.[1];
    },

    selectSection(id, push = true) {
        const [tab, , title, , path] = this.sections.find(row => row[1] === id);
        for (const link of document.querySelectorAll(`[data-console-tabs="${tab}"] a`)) {
            const active = link.dataset.panel === id;
            link.classList.toggle('active', active);
            if (active) link.setAttribute('aria-current', 'page');
            else link.removeAttribute('aria-current');
            document.getElementById(link.dataset.panel).classList.toggle('d-none', !active);
        }
        document.title = title + ' · ' + this.pages[tab][0] + ' · Mabobot';
        if (push && location.pathname !== path) history.pushState({ tab, section: id }, '', path);
    },

    setupFinder() {
        const dialog = document.getElementById('consoleFinder');
        if (/Mac|iPhone|iPad/.test(navigator.platform)) document.querySelector('#openFinder kbd').textContent = '⌘ K';
        const input = dialog.querySelector('input');
        const results = dialog.querySelector('[role="listbox"]');
        const items = Object.entries(this.pages).flatMap(([tab, [title, icon, hint]]) => [
            { tab, title, icon, path: UI.routes[tab], hint, main: true },
            ...this.sections.filter(row => row[0] === tab)
                .map(([, , title, icon, path, hint]) => ({ tab, title, icon, path, hint })),
            ...this.shortcuts.filter(row => row[0] === tab)
                .map(([, title, icon, path, hint, action]) => ({ tab, title, icon, path, hint, action }))
        ]);
        let matches = [];
        let selected = 0;
        const select = index => {
            if (!matches.length) return;
            selected = (index + matches.length) % matches.length;
            const option = results.children[selected];
            results.querySelector('[aria-selected="true"]')?.setAttribute('aria-selected', 'false');
            option.setAttribute('aria-selected', 'true');
            input.setAttribute('aria-activedescendant', option.id);
            option.scrollIntoView({ block: 'nearest' });
        };
        const render = () => {
            const terms = input.value.toLowerCase().trim().split(/\s+/);
            matches = items.filter(item => terms.every(term =>
                [item.title, item.hint, item.path, terms.length > 1 ? this.pages[item.tab][0] : ''].join(' ').toLowerCase().includes(term)
            ));
            if (terms[0]) {
                const rank = item => {
                    const title = item.title.toLowerCase();
                    if (title === terms[0]) return 4;
                    return (title.includes(terms[0]) ? 2 : 0) + (item.main ? 0 : 1);
                };
                matches.sort((a, b) => rank(b) - rank(a));
            }
            const seen = new Set();
            matches = matches.filter(item => {
                if (item.action) return true;
                const key = ({ '/ai': '/ai/models', '/assistant': '/assistant/roles' })[item.path] || item.path;
                if (seen.has(key)) return false;
                seen.add(key);
                return true;
            });
            results.innerHTML = matches.map(({ tab, title, icon }, i) => {
                const page = this.pages[tab][0];
                const context = title === page ? this.groups.find(([, tabs]) => tabs.includes(tab))[0] : page;
                return `<div role="option" aria-selected="false" id="finder-${i}" data-index="${i}">
                    <i class="bi bi-${icon}" aria-hidden="true"></i><span>${title}</span><small>${context}</small></div>`;
            }).join('');
            dialog.querySelector('[role="status"]').hidden = matches.length !== 0;
            input.removeAttribute('aria-activedescendant');
            results.scrollTop = 0;
            select(0);
        };
        const open = () => {
            if (document.querySelector('.modal.show') || dialog.open) return;
            UI.toggleSidebar(false, { restoreFocus: false });
            input.value = '';
            dialog.showModal();
            input.focus();
            render();
        };
        const enter = async index => {
            const item = matches[index];
            if (!item) return;
            dialog.close();
            if (await UI.switchTab(item.tab, { path: item.path })) item.action?.();
        };
        document.getElementById('openFinder').addEventListener('click', open);
        document.addEventListener('keydown', event => {
            if (event.isComposing || event.altKey || !(event.ctrlKey || event.metaKey) || event.key.toLowerCase() !== 'k') return;
            if (document.querySelector('.modal.show') || event.target.closest('#terminalRoot')) return;
            event.preventDefault();
            if (dialog.open) dialog.close();
            else open();
        });
        dialog.addEventListener('close', () => {
            if (UI.isMobileViewport()) document.querySelector('.mobile-toggle')?.focus({ preventScroll: true });
        });
        dialog.addEventListener('click', event => {
            if (event.target === dialog || event.target.closest('[data-close-finder]')) dialog.close();
            const row = event.target.closest('[data-index]');
            if (row) enter(Number(row.dataset.index));
        });
        input.addEventListener('input', render);
        input.addEventListener('keydown', event => {
            if (event.isComposing) return;
            if (event.key === 'Escape') dialog.close();
            else if (event.key === 'Enter') enter(selected);
            else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') select(selected + (event.key === 'ArrowDown' ? 1 : -1));
            else return;
            event.preventDefault();
        });
    }
};
