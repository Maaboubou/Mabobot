/* Behavior & Testing workbench: structured navigation, spacious editor, quick check and wide diagnostic drawer. */
const BotWorkbench = {
    open(options = {}) { return AssistantStudio.open(options); },

    async mount(body, studio) {
        const el = StudioUI.el;
        const state = this.state = {
            items: [],
            profileDrafts: new Map(),
            seq: 0,
            selected: 'base',
            studio,
            body,
            drawerMode: null
        };
        body.replaceChildren(
            el('div', { className: 'bw-loading', role: 'status' },
                el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
                '正在读取指令与聊天配置…'
            )
        );
        try {
            const overview = studio.overview;
            const [rules, base] = await Promise.all([
                API.get('/api/assistant/prompts/rules'),
                API.get('/api/assistant/prompts/base')
            ]);
            if (this.state !== state) return;
            Object.assign(state, { overview, rules, base, chatId: studio.chatId, scene: 'reply' });
            state.items = [
                {
                    id: 'base',
                    title: '全局统一基础指令',
                    kind: 'base',
                    content: base.content,
                    mode: base.mode,
                    scope: '作用于所有设为「跟随默认」的聊天（可能跨回复账号）'
                },
                { id: 'profile', title: 'Profile 默认指令', kind: 'profile' },
                ...(overview.roles || []).map(row => ({
                    id: `role:${row.id}`,
                    key: row.id,
                    title: row.display_name,
                    group: '角色',
                    kind: 'role',
                    content: row.prompt,
                    revision: row.revision,
                    scope: `已关联 ${(overview.chats || []).filter(c => c.role?.id === row.id).length} 个聊天`,
                    outputSaved: this.output(row)
                })),
                ...(rules.blocks || []).map(row => ({
                    id: `rule:${row.id}`,
                    key: row.id,
                    title: row.title,
                    group: '系统行为规则',
                    kind: 'rule',
                    content: row.content,
                    defaultText: row.text,
                    scope: row.scope
                })),
                ...(overview.judges || []).map(row => ({
                    id: `judge:${row.id}`,
                    key: row.id,
                    title: row.display_name,
                    group: '接话判断',
                    kind: 'judge',
                    content: row.prompt,
                    revision: row.revision,
                    scope: `已关联 ${(overview.chats || []).filter(c => c.judge?.id === row.id).length} 个聊天`,
                    outputSaved: {
                        trigger_msg_threshold: row.trigger_msg_threshold ?? 5,
                        trigger_interval_minutes: row.trigger_interval_minutes ?? 1,
                        cooldown_msg_threshold: row.cooldown_msg_threshold ?? 5,
                        cooldown_minutes: row.cooldown_minutes ?? 1
                    }
                }))
            ].map(i => ({
                ...i,
                content: i.content || '',
                draft: i.content || '',
                draftMode: i.mode,
                outputDraft: i.outputSaved ? { ...i.outputSaved } : undefined
            }));

            const target = studio.options.kind && state.items.find(i => i.id === `${studio.options.kind}:${studio.options.id}`);
            if (target) {
                state.selected = target.id;
                state.scene = target.kind === 'judge' ? 'decision' : 'reply';
            }

            const searchInput = el('input', {
                id: 'bwSearch',
                type: 'search',
                className: 'form-control form-control-sm',
                'aria-label': '搜索配置项',
                placeholder: '搜索角色、规则或指令…',
                onInput: () => this.directory()
            });
            const directoryNav = el('nav', { className: 'bw-directory', 'aria-label': '指令与行为目录', dataset: { directory: '' } });
            const sourcesDetails = el('details', { className: 'bw-nav-shell', dataset: { sources: '' }, open: true },
                el('summary', { className: 'bw-nav-summary' },
                    el('span', { text: '配置目录' }),
                    el('a', {
                        className: 'bw-quick-link',
                        href: '#bwQuick',
                        text: '跳到快速测试 ↓',
                        onClick: e => {
                            e.preventDefault();
                            e.stopPropagation();
                            const targetEl = body.querySelector('[data-quick]');
                            if (typeof UI !== 'undefined' && typeof UI.scrollIntoView === 'function') UI.scrollIntoView(targetEl);
                            else targetEl?.scrollIntoView({ block: 'start' });
                            targetEl?.querySelector('textarea, button:not(:disabled)')?.focus({ preventScroll: true });
                        }
                    })
                ),
                el('div', { className: 'bw-search-box' }, StudioUI.icon('search'), searchInput),
                directoryNav
            );

            const flowChain = el('div', { className: 'bw-flow-chain', dataset: { baseFlow: '' } });
            const inlinePreviewBtn = el('button', {
                type: 'button',
                className: 'btn btn-sm btn-surface',
                dataset: { inlinePreview: '' },
                text: '对比最终发送指令',
                onClick: () => this.preview()
            });
            const startTestBtn = el('button', {
                type: 'button',
                className: 'btn btn-sm btn-surface',
                dataset: { startTest: '' },
                text: '进入对话测试',
                onClick: () => AssistantStudio.startTest()
            });
            const editorHost = el('div', { className: 'bw-editor-host', dataset: { editor: '' } });

            const quickHost = el('div', { id: 'bwQuick', dataset: { quick: '' } });
            const permLink = el('a', {
                className: 'bw-tool-btn',
                dataset: { permissions: '' },
                target: '_blank',
                rel: 'noopener',
                href: '/chats' + (state.chatId ? '?chat_id=' + Number(state.chatId) : '')
            },
                el('span', { className: 'bw-tool-btn-main' }, StudioUI.icon('shield-lock'), '管理此聊天权限'),
                StudioUI.icon('box-arrow-up-right')
            );
            const toolsCard = el('section', { className: 'bw-tools-card', 'aria-label': '诊断与更多工具' },
                el('h4', { className: 'bw-tools-title', text: '诊断与更多工具' }),
                el('button', {
                    type: 'button',
                    className: 'bw-tool-btn',
                    dataset: { openPreviewDrawer: '' },
                    onClick: () => this.preview()
                },
                    el('span', { className: 'bw-tool-btn-main' }, StudioUI.icon('layout-split'), '对比最终发送指令'),
                    StudioUI.icon('chevron-right')
                ),
                el('button', {
                    type: 'button',
                    className: 'bw-tool-btn',
                    dataset: { snapshot: '' },
                    onClick: () => this.snapshots()
                },
                    el('span', { className: 'bw-tool-btn-main' }, StudioUI.icon('clock-history'), '查看最近真实请求'),
                    StudioUI.icon('chevron-right')
                ),
                permLink
            );

            const drawerHost = el('div', { className: 'bw-drawer-backdrop', dataset: { drawerBackdrop: '' }, hidden: true });
            drawerHost.addEventListener('click', e => {
                if (e.target === drawerHost) this.closeDrawer();
            });

            const grid = el('div', { className: 'bw-grid' },
                el('aside', { className: 'bw-nav' }, sourcesDetails),
                el('main', { className: 'bw-editor' },
                    el('div', { className: 'bw-flow-bar' },
                        flowChain,
                        el('div', { className: 'bw-flow-actions' }, inlinePreviewBtn, startTestBtn)
                    ),
                    editorHost
                ),
                el('aside', { className: 'bw-inspector' }, quickHost, toolsCard)
            );

            body.replaceChildren(grid, drawerHost);

            const narrow = window.matchMedia('(max-width: 991.98px)');
            const adapt = () => { sourcesDetails.open = !narrow.matches; };
            adapt();
            narrow.addEventListener('change', adapt);

            const onKeyDown = e => {
                if (e.key === 'Escape' && !drawerHost.hidden) {
                    e.preventDefault();
                    e.stopPropagation();
                    this.closeDrawer();
                }
            };
            studio.modal.addEventListener('keydown', onKeyDown, true);
            studio.modal.addEventListener('hidden.bs.modal', () => {
                narrow.removeEventListener('change', adapt);
                studio.modal.removeEventListener('keydown', onKeyDown, true);
            }, { once: true });

            this.directory();
            this.editor();
            state.quick = BehaviorCheck.mount(quickHost, () => this.checkContext());
            this.loadBaseSource();
            await this.loadChatBase(!target);
        } catch (e) {
            if (this.state === state) {
                body.replaceChildren(
                    el('div', { className: 'bw-loading', role: 'alert' },
                        el('span', { text: `加载失败：${e.message}` }),
                        el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-primary',
                            dataset: { retry: '' },
                            text: '重新加载',
                            onClick: () => this.mount(body, studio)
                        })
                    )
                );
            }
        }
    },

    closeDrawer() {
        const s = this.state;
        if (!s) return;
        s.drawerMode = null;
        const backdrop = s.body?.querySelector('[data-drawer-backdrop]');
        if (backdrop) {
            backdrop.hidden = true;
            backdrop.replaceChildren();
        }
    },

    async loadChatBase(select = false, refresh = false) {
        const s = this.state;
        const chatId = s?.chatId;
        const selection = s?.seq;
        if (!chatId) return;
        const id = `chatbase:${chatId}`;
        const existing = s.items.find(i => i.id === id);
        if (existing && !refresh) {
            if (select) s.selected = id;
            this.directory();
            this.editor();
            return;
        }
        try {
            const config = await API.get(`/api/assistant/prompts/chats/${chatId}/base`);
            if (this.state !== s) return;
            if (existing && this.changed(existing)) return;
            const item = {
                id,
                chatId,
                kind: 'chatbase',
                title: '当前聊天 · 基础指令',
                config,
                content: config.content || '',
                draft: config.content || '',
                mode: config.mode,
                draftMode: config.mode
            };
            if (existing) Object.assign(existing, item);
            else s.items.push(item);
            if (String(s.chatId) === String(chatId) && !s.busy) {
                if (select && s.seq === selection && (s.selected === 'base' || s.selected.startsWith('chatbase:'))) {
                    s.selected = id;
                }
                this.directory();
                this.editor();
            }
        } catch (e) {
            if (this.state === s && String(s.chatId) === String(chatId)) {
                this.status(`读取聊天基础指令失败：${e.message}`, true);
            }
        }
    },

    async loadBaseSource() {
        const s = this.state;
        const token = (s.sourceSeq || 0) + 1;
        s.sourceSeq = token;
        s.baseSource = null;
        this.updateProfileItem();
        try {
            const source = await API.get('/api/assistant/prompts/base/source' + (s.chatId ? '?chat_id=' + Number(s.chatId) : ''));
            if (this.state !== s || token !== s.sourceSeq) return;
            s.baseSource = source;
        } catch (e) {
            if (this.state !== s || token !== s.sourceSeq) return;
            s.baseSource = { available: false, notice: e.message };
        }
        this.updateProfileItem();
    },

    updateProfileItem() {
        const s = this.state;
        const source = s.baseSource;
        const key = source?.available ? source.profile_id : null;
        const previous = key && s.profileDrafts.get(key);
        const item = previous && this.changed(previous)
            ? previous
            : {
                id: 'profile',
                kind: 'profile',
                title: 'Profile 默认指令',
                content: source?.content || '',
                draft: source?.content || '',
                source
            };
        if (key) s.profileDrafts.set(key, item);
        s.items[s.items.findIndex(i => i.kind === 'profile')] = item;
        this.directory();
        if (!s.busy && ['base', 'profile', 'chatbase'].includes(this.item()?.kind)) this.editor();
        else this.sync();
    },

    changed(i) {
        if (!i) return false;
        return i.draft !== i.content || i.draftMode !== i.mode || JSON.stringify(i.outputDraft) !== JSON.stringify(i.outputSaved);
    },

    dirty() {
        const s = this.state;
        return !!(s && [...s.items, ...s.profileDrafts.values()].some(i => this.changed(i)));
    },

    dirtyLabels() {
        const s = this.state;
        if (!s) return [];
        const seen = new Set();
        const labels = [];
        for (const item of [...s.items, ...s.profileDrafts.values()]) {
            if (!this.changed(item)) continue;
            const key = item.kind === 'profile' ? `profile:${item.source?.profile_id || ''}` : item.id;
            if (seen.has(key)) continue;
            seen.add(key);
            const label = item.kind === 'chatbase'
                ? `${s.overview?.chats?.find(c => String(c.id) === String(item.chatId))?.chat_name || '聊天'} · 基础指令`
                : item.kind === 'profile' && item.source?.profile_id
                    ? `模型默认指令（${item.source.profile_id}）`
                    : item.title;
            labels.push(label);
        }
        return labels;
    },

    replyDraftLabels() {
        const s = this.state;
        if (!s) return [];
        const chat = this.chat();
        return s.items
            .filter(i => this.changed(i) && (
                i.kind === 'base' ||
                i.kind === 'profile' ||
                i.kind === 'rule' ||
                i.id === `role:${chat?.role?.id}` ||
                i.id === `chatbase:${s.chatId}`
            ))
            .map(i => i.title);
    },

    item() { return this.state?.items.find(i => i.id === this.state.selected); },
    profileItem() { return this.state?.items.find(i => i.kind === 'profile'); },
    chat() { return this.state?.overview?.chats?.find(c => String(c.id) === String(this.state.chatId)); },

    adoptionInfo() {
        const s = this.state;
        const chat = this.chat();
        const chatMode = s.items.find(item => item.id === `chatbase:${s.chatId}`)?.draftMode;
        const globalOn = s.items.find(item => item.id === 'base')?.draftMode === 'custom';
        let adoptedKey = 'profile';
        let adoptedLabel = 'Profile 默认指令';
        if (chatMode === 'custom') {
            adoptedKey = 'chatbase';
            adoptedLabel = '本聊天完全自定义';
        } else if (chatMode === 'persona') {
            adoptedKey = 'persona';
            adoptedLabel = '模型默认 + 微信角色人设';
        } else if ((!chatMode || chatMode === 'inherit') && globalOn) {
            adoptedKey = 'base';
            adoptedLabel = '全局统一基础指令';
        }
        return { chat, chatMode, globalOn, adoptedKey, adoptedLabel };
    },

    changeChat(chatId) {
        const s = this.state;
        const wasChatBase = s.selected.startsWith('chatbase:');
        s.chatId = chatId;
        s.seq++;
        s.notice = '';
        s.noticeError = false;
        const perm = s.body.querySelector('[data-permissions]');
        if (perm) perm.href = '/chats?chat_id=' + Number(chatId);
        this.closeDrawer();
        this.loadBaseSource();
        if (wasChatBase) {
            this.loadChatBase(true);
        } else {
            this.loadChatBase(false);
            this.directory();
            this.editor();
        }
    },

    choose(id) {
        const s = this.state;
        if (!s || s.busy) return;
        if (!s.items.some(i => i.id === id)) return;
        s.selected = id;
        s.seq++;
        s.notice = '';
        s.noticeError = false;
        s.scene = this.item().kind === 'judge' ? 'decision' : 'reply';
        this.directory();
        this.editor();
        if (window.matchMedia('(max-width: 991.98px)').matches) {
            const sources = s.body.querySelector('[data-sources]');
            if (sources) sources.open = false;
        }
    },

    status(text, isError = false) {
        if (!this.state) return;
        this.state.notice = text;
        this.state.noticeError = isError;
        const el = this.state.body?.querySelector('[data-status]');
        if (el) {
            el.textContent = text;
            el.classList.toggle('is-error', !!isError);
        }
    },

    modeShortLabel(mode) {
        return {
            inherit: '跟随默认',
            default: '仅用模型默认',
            persona: '模型默认 + 角色人设',
            custom: '完全自定义'
        }[mode] || '读取中…';
    },

    directory() {
        const el = StudioUI.el;
        const s = this.state;
        const searchEl = s.body.querySelector('#bwSearch');
        const q = (searchEl?.value || '').trim().toLowerCase();
        const directory = s.body.querySelector('[data-directory]');
        if (!directory) return;

        const openSections = new Set([...directory.querySelectorAll('details[open]')].map(d => d.dataset.groupKey));
        const { chat, adoptedKey } = this.adoptionInfo();
        const matches = i => (!i.chatId || String(i.chatId) === String(s.chatId)) &&
            (!q || `${i.title} ${i.scope || ''} ${i.draft || ''}`.toLowerCase().includes(q));

        const iconFor = kind => ({
            chatbase: 'chat-square-text',
            profile: 'cpu',
            base: 'globe2',
            role: 'person-badge',
            judge: 'shield-check',
            rule: 'list-check'
        }[kind] || 'file-text');

        const makeItemBtn = (item, subtitle = '', activePill = false) => {
            const isDirty = this.changed(item);
            const badges = [];
            if (isDirty) badges.push(el('span', { className: 'bw-pill bw-pill-draft', text: '未保存' }));
            else if (activePill) badges.push(el('span', { className: 'bw-pill bw-pill-active', text: '生效中' }));
            return el('button', {
                type: 'button',
                className: 'bw-nav-item',
                dataset: { item: item.id },
                'aria-current': String(item.id === s.selected),
                onClick: () => this.choose(item.id)
            },
                el('span', { className: 'bw-nav-item-main' },
                    StudioUI.icon(iconFor(item.kind), 'bw-nav-item-icon'),
                    el('span', { className: 'bw-nav-item-text' },
                        el('span', { className: 'bw-nav-item-title', text: item.title }),
                        subtitle ? el('span', { className: 'bw-nav-item-sub', text: subtitle }) : null
                    )
                ),
                badges.length ? el('span', { className: 'bw-nav-badges' }, badges) : null
            );
        };

        const groups = [];
        const chatBaseItem = s.items.find(i => i.id === `chatbase:${s.chatId}`);
        const boundRole = chat?.role ? s.items.find(i => i.id === `role:${chat.role.id}`) : null;
        const boundJudge = chat?.judge ? s.items.find(i => i.id === `judge:${chat.judge.id}`) : null;

        // Group 1: Active for current reference chat
        const currentNodes = [];
        if (chatBaseItem && matches(chatBaseItem)) {
            currentNodes.push(makeItemBtn(chatBaseItem, this.modeShortLabel(chatBaseItem.draftMode), adoptedKey === 'chatbase' || adoptedKey === 'persona'));
        }
        if (boundRole && matches(boundRole)) {
            currentNodes.push(makeItemBtn(boundRole, '当前聊天绑定的角色'));
        }
        if (boundJudge && matches(boundJudge)) {
            currentNodes.push(makeItemBtn(boundJudge, '当前聊天绑定的接话判断'));
        }
        if (currentNodes.length) {
            groups.push(el('div', { className: 'bw-nav-group' },
                el('div', { className: 'bw-nav-group-title' },
                    el('span', { text: chat ? `当前聊天生效 · ${chat.chat_name}` : '当前聊天生效' })
                ),
                currentNodes
            ));
        }

        // Group 2: Shared base & system rules
        const profileItem = this.profileItem();
        const baseItem = s.items.find(i => i.id === 'base');
        const ruleItems = s.items.filter(i => i.kind === 'rule' && matches(i));
        const sharedNodes = [];
        if (profileItem && matches(profileItem)) {
            const sub = s.baseSource?.available ? `${s.baseSource.profile_id}${s.baseSource.editable ? '' : ' · 只读'}` : '跟随参考聊天';
            sharedNodes.push(makeItemBtn(profileItem, sub, adoptedKey === 'profile' || adoptedKey === 'persona'));
        }
        if (baseItem && matches(baseItem)) {
            const sub = baseItem.draftMode === 'custom' ? '已开启全局覆盖' : '已关闭（使用各自模型默认）';
            sharedNodes.push(makeItemBtn(baseItem, sub, adoptedKey === 'base'));
        }
        if (ruleItems.length) {
            const rulesOpen = q || openSections.has('rules') || ruleItems.some(i => i.id === s.selected || this.changed(i));
            sharedNodes.push(
                el('details', { className: 'bw-nav-collapse', dataset: { groupKey: 'rules' }, open: !!rulesOpen },
                    el('summary', null, `系统行为规则（${ruleItems.length}）`),
                    el('div', { className: 'bw-nav-collapse-body' },
                        ruleItems.map(r => makeItemBtn(r, r.scope || ''))
                    )
                )
            );
        }
        if (sharedNodes.length) {
            groups.push(el('div', { className: 'bw-nav-group' },
                el('div', { className: 'bw-nav-group-title' }, el('span', { text: '共享基础与系统规则' })),
                sharedNodes
            ));
        }

        // Group 3: Other roles & judges
        const otherRoles = s.items.filter(i => i.kind === 'role' && i.id !== boundRole?.id && matches(i));
        const otherJudges = s.items.filter(i => i.kind === 'judge' && i.id !== boundJudge?.id && matches(i));
        const otherNodes = [];
        if (otherRoles.length) {
            const openRoles = q || openSections.has('other-roles') || otherRoles.some(i => i.id === s.selected || this.changed(i));
            otherNodes.push(
                el('details', { className: 'bw-nav-collapse', dataset: { groupKey: 'other-roles' }, open: !!openRoles },
                    el('summary', null, `其他角色（${otherRoles.length}）`),
                    el('div', { className: 'bw-nav-collapse-body' },
                        otherRoles.map(r => makeItemBtn(r, r.scope || ''))
                    )
                )
            );
        }
        if (otherJudges.length) {
            const openJudges = q || openSections.has('other-judges') || otherJudges.some(i => i.id === s.selected || this.changed(i));
            otherNodes.push(
                el('details', { className: 'bw-nav-collapse', dataset: { groupKey: 'other-judges' }, open: !!openJudges },
                    el('summary', null, `其他接话判断（${otherJudges.length}）`),
                    el('div', { className: 'bw-nav-collapse-body' },
                        otherJudges.map(j => makeItemBtn(j, j.scope || ''))
                    )
                )
            );
        }
        if (otherNodes.length) {
            groups.push(el('div', { className: 'bw-nav-group' },
                el('div', { className: 'bw-nav-group-title' }, el('span', { text: '其他角色与判断' })),
                otherNodes
            ));
        }

        if (!groups.length) {
            directory.replaceChildren(el('div', { className: 'bw-nav-empty', text: '没有匹配的配置项' }));
        } else {
            directory.replaceChildren(...groups);
        }
    },

    buildFooter(saveLabel, readOnly = false) {
        const el = StudioUI.el;
        const countEl = el('span', { dataset: { count: '' } });
        const statusEl = el('span', { className: 'bw-status', dataset: { status: '' }, role: 'status' });
        const undoBtn = el('button', {
            type: 'button',
            className: 'btn btn-sm btn-outline-secondary',
            dataset: { undo: '' },
            text: '撤销修改',
            onClick: () => {
                const i = this.item();
                i.draft = i.content;
                i.draftMode = i.mode;
                if (i.outputSaved) i.outputDraft = { ...i.outputSaved };
                this.status('');
                this.editor();
                this.directory();
            }
        });
        const saveBtn = el('button', {
            type: 'button',
            className: 'btn btn-sm btn-primary',
            dataset: { save: '' },
            text: saveLabel,
            onClick: () => this.save()
        });
        return el('div', { className: 'bw-editor-footer', hidden: readOnly },
            el('div', { className: 'bw-footer-meta' }, countEl, statusEl),
            el('div', { className: 'bw-footer-actions' }, undoBtn, saveBtn)
        );
    },

    buildSourceViewer(copyToGlobal = false) {
        const el = StudioUI.el;
        const r = this.state.baseSource;
        if (!r) {
            return el('div', { className: 'bw-default', role: 'status' },
                el('div', { className: 'd-flex align-items-center gap-2' },
                    el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
                    el('span', { text: '正在读取当前回复账号的默认基础指令…' })
                )
            );
        }
        if (!r.available) {
            return el('div', { className: 'bw-default' },
                el('h3', { text: '未能读取默认基础指令原文' }),
                el('p', { text: r.notice || '当前运行环境未返回可展示的基础指令原文。' }),
                el('button', {
                    type: 'button',
                    className: 'btn btn-sm btn-outline-secondary',
                    dataset: { baseRefresh: '' },
                    text: '重新读取',
                    onClick: () => this.loadBaseSource()
                })
            );
        }

        if (copyToGlobal) {
            // Global override is OFF: explain cleanly instead of confusing the user with a Profile title
            return el('div', { className: 'bw-edit-area' },
                el('div', { className: 'bw-default' },
                    el('h3', { text: '全局统一基础指令当前未开启' }),
                    el('p', { text: `设为「跟随默认」的聊天目前各自采用所选回复账号（例如 ${r.profile_id}）的默认指令。你可以直接编辑模型默认指令，或基于当前模型默认创建一份全局统一覆盖。` }),
                    el('div', { className: 'bw-task-actions' },
                        el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-surface',
                            dataset: { openProfile: '' },
                            text: '前往编辑 Profile 默认指令',
                            onClick: () => this.choose('profile')
                        }),
                        el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-outline-secondary',
                            dataset: { baseCopy: '' },
                            text: '基于当前模型默认开启全局覆盖',
                            onClick: () => {
                                const item = this.item();
                                item.draft = r.content;
                                item.draftMode = 'custom';
                                this.editor();
                                this.directory();
                            }
                        })
                    )
                ),
                el('details', { className: 'bw-block' },
                    el('summary', null,
                        el('span', { text: `查看参考模型（${r.profile_id}）默认指令原文` }),
                        el('span', { className: 'bw-summary-meta' }, el('span', { className: 'bw-pill bw-pill-neutral', text: '只读参考' }))
                    ),
                    el('div', { className: 'bw-block-body' },
                        el('div', { className: 'bw-source-meta mb-2' },
                            el('div', { className: 'bw-source-meta-info' },
                                el('strong', { text: `${r.profile_id} · ${r.model}` }),
                                el('small', { text: r.source })
                            ),
                            el('button', {
                                type: 'button',
                                className: 'btn btn-sm btn-outline-secondary',
                                dataset: { baseRefresh: '' },
                                text: '刷新',
                                onClick: () => this.loadBaseSource()
                            })
                        ),
                        el('textarea', {
                            id: 'bwBaseOriginal',
                            className: 'bw-text is-code',
                            readOnly: true,
                            value: r.content
                        }),
                        r.persistent_instructions
                            ? el('details', { className: 'bw-history mt-2' },
                                el('summary', { text: '附加持久指令' }),
                                el('div', { className: 'bw-history-body' },
                                    el('pre', { className: 'bw-original-extra', text: r.persistent_instructions })
                                )
                            )
                            : null
                    )
                )
            );
        }

        // Read-only profile view
        return el('div', { className: 'bw-edit-area' },
            el('div', { className: 'bw-source-meta' },
                el('div', { className: 'bw-source-meta-info' },
                    el('strong', { text: `${r.profile_id} · ${r.model}` }),
                    el('small', { text: r.source })
                ),
                el('div', { className: 'bw-task-actions' },
                    el('span', { className: 'bw-pill bw-pill-neutral', text: '此回复账号只读' }),
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-outline-secondary',
                        dataset: { baseRefresh: '' },
                        text: '刷新来源',
                        onClick: () => this.loadBaseSource()
                    })
                )
            ),
            el('label', { className: 'bw-text-label', for: 'bwBaseOriginal' },
                el('span', { text: 'Profile 默认指令原文' }),
                el('span', { className: 'bw-text-label-meta', text: '仅查看，不可直接修改' })
            ),
            el('textarea', {
                id: 'bwBaseOriginal',
                className: 'bw-text is-code',
                readOnly: true,
                value: r.content
            }),
            r.persistent_instructions
                ? el('details', { className: 'bw-history' },
                    el('summary', { text: '附加持久指令' }),
                    el('div', { className: 'bw-history-body' },
                        el('pre', { className: 'bw-original-extra', text: r.persistent_instructions })
                    )
                )
                : null
        );
    },

    chatBaseEditor(s, i, editorHost) {
        const el = StudioUI.el;
        const c = i.config;
        const chat = this.chat();
        const role = chat?.role;
        const modes = [
            ['inherit', '跟随默认', '全局统一指令开启时用全局，否则采用模型默认指令'],
            ['default', '仅用模型默认', '忽略全局覆盖，直接使用此聊天所选模型的默认指令'],
            ['persona', '模型默认 + 微信角色人设', '保留模型底层能力，并融合微信聊天适配与绑定角色'],
            ['custom', '完全自定义', '仅对此聊天生效，手动编写完整基础指令文本']
        ];

        const nodes = [
            el('div', { className: 'bw-editor-heading' },
                el('div', null,
                    el('h2', { text: `${chat?.chat_name || '当前聊天'} · 基础指令` }),
                    el('div', { className: 'bw-scope', text: `仅影响「${chat?.chat_name || '当前聊天'}」，不会改动其他聊天或模型默认配置。` })
                )
            ),
            el('div', { className: 'bw-mode', role: 'group', 'aria-label': '基础指令生效方式' },
                modes.map(([m, title, desc]) =>
                    el('button', {
                        type: 'button',
                        dataset: { mode: m },
                        'aria-pressed': String(i.draftMode === m),
                        onClick: () => {
                            i.draftMode = m;
                            this.editor();
                            this.directory();
                        }
                    }, title, el('small', { text: desc }))
                )
            )
        ];

        if (i.draftMode === 'custom') {
            nodes.push(
                el('div', { className: 'bw-edit-area' },
                    el('label', { className: 'bw-text-label', for: 'bwText' },
                        el('span', { text: '本聊天完整基础指令' }),
                        el('span', { className: 'bw-text-label-meta', text: '替代模型默认与全局指令' })
                    ),
                    el('textarea', {
                        id: 'bwText',
                        className: 'bw-text is-code',
                        spellcheck: 'false',
                        maxLength: '100000',
                        placeholder: '输入仅对当前聊天生效的完整基础指令…',
                        value: i.draft,
                        onInput: e => {
                            i.draft = e.target.value;
                            this.sync();
                            this.directory();
                        }
                    })
                )
            );
        } else if (i.draftMode === 'persona') {
            const roleItem = s.items.find(x => x.id === `role:${role?.id}`);
            nodes.push(
                el('div', { className: 'bw-info-alert' },
                    el('span', { text: '以下三部分将按顺序自动合成为本聊天的基础指令，可展开查看或跳转编辑对应来源。' }),
                    el('div', { className: 'bw-task-actions' },
                        el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-surface',
                            dataset: { openProfile: '' },
                            text: s.baseSource?.editable ? '编辑模型默认指令' : '查看模型默认指令',
                            onClick: () => this.choose('profile')
                        }),
                        role
                            ? el('button', {
                                type: 'button',
                                className: 'btn btn-sm btn-surface',
                                dataset: { personaEdit: '' },
                                text: `编辑角色「${role.display_name}」`,
                                onClick: () => this.choose(`role:${role.id}`)
                            })
                            : null
                    )
                ),
                el('details', { className: 'bw-block' },
                    el('summary', null,
                        el('span', { text: `1. 模型默认指令（${s.baseSource?.profile_id || '当前回复账号'}）` })
                    ),
                    el('div', { className: 'bw-block-body' },
                        el('pre', { text: this.profileItem()?.draft || s.baseSource?.notice || '正在读取原文…' })
                    )
                ),
                el('details', { className: 'bw-block' },
                    el('summary', null, el('span', { text: '2. 微信聊天场景适配' })),
                    el('div', { className: 'bw-block-body' },
                        el('pre', { text: c.adapter || '（无附加适配）' })
                    )
                ),
                el('details', { className: 'bw-block' },
                    el('summary', null, el('span', { text: `3. 绑定角色人设（${role?.display_name || '未绑定角色'}）` })),
                    el('div', { className: 'bw-block-body' },
                        el('pre', { text: roleItem?.draft || role?.prompt || '当前聊天尚未绑定角色。' })
                    )
                )
            );
        } else {
            nodes.push(
                el('div', { className: 'bw-info-alert' },
                    el('span', {
                        text: i.draftMode === 'inherit'
                            ? '当前采用全局或 Profile 默认指令，无需在此重复编写文本。'
                            : '当前直接使用所选回复账号的默认指令，不受全局覆盖影响。'
                    }),
                    el('div', { className: 'bw-task-actions' },
                        el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-surface',
                            dataset: { openProfile: '' },
                            text: s.baseSource?.editable ? '编辑模型默认指令' : '查看模型默认指令',
                            onClick: () => this.choose('profile')
                        }),
                        i.draftMode === 'inherit'
                            ? el('button', {
                                type: 'button',
                                className: 'btn btn-sm btn-surface',
                                dataset: { openGlobal: '' },
                                text: '查看全局统一基础指令',
                                onClick: () => this.choose('base')
                            })
                            : null
                    )
                )
            );
        }

        if (c.source_diff) {
            nodes.push(
                el('details', { className: 'bw-block' },
                    el('summary', null,
                        el('span', { text: '模型默认指令较上次保存有变化' }),
                        el('span', { className: 'bw-summary-meta' }, el('span', { className: 'bw-pill bw-pill-warning', text: '上游变更' }))
                    ),
                    el('div', { className: 'bw-block-body' }, el('pre', { text: c.source_diff }))
                )
            );
        }

        if (c.composition) {
            const matchBadge = c.matches_last_request === true
                ? el('span', { className: 'bw-pill bw-pill-active', text: '与最近请求一致' })
                : c.matches_last_request === false
                    ? el('span', { className: 'bw-pill bw-pill-warning', text: '待下次请求采用' })
                    : el('span', { className: 'bw-pill bw-pill-neutral', text: '尚无请求记录' });
            nodes.push(
                el('details', { className: 'bw-block' },
                    el('summary', null,
                        el('span', { text: '查看当前已保存的完整基础指令' }),
                        el('span', { className: 'bw-summary-meta' }, matchBadge)
                    ),
                    el('div', { className: 'bw-block-body' },
                        c.composition.fingerprint
                            ? el('div', { className: 'bw-scope mb-2', text: `配置指纹：${c.composition.fingerprint.slice(0, 16)}` })
                            : null,
                        el('pre', { text: c.composition.content || '跟随运行环境原生默认指令' })
                    )
                )
            );
        } else if (c.notice) {
            nodes.push(el('p', { className: 'bw-scope', text: c.notice }));
        }

        if (c.history?.length) {
            const historySelect = el('select', {
                className: 'form-select form-select-sm',
                dataset: { chatHistory: '' },
                onChange: e => {
                    if (e.target.value === '') return;
                    const h = c.history.slice().reverse()[Number(e.target.value)];
                    i.draft = h.content;
                    i.draftMode = h.mode;
                    this.editor();
                    this.directory();
                }
            },
                el('option', { value: '', text: '选择历史版本填入草稿…' }),
                ...c.history.slice().reverse().map((h, idx) =>
                    el('option', { value: String(idx), text: `v${h.version} · ${this.modeShortLabel(h.mode)}` })
                )
            );
            nodes.push(
                el('details', { className: 'bw-history' },
                    el('summary', { text: `历史版本与恢复（${c.history.length}）` }),
                    el('div', { className: 'bw-history-body' }, historySelect)
                )
            );
        }

        const scrollBody = el('div', { className: 'bw-editor-scroll' }, ...nodes);
        editorHost.replaceChildren(scrollBody, this.buildFooter('保存此聊天设置', false));
        this.sync();
    },

    buildRoleOutputSettings(i) {
        const el = StudioUI.el;
        const o = i.outputDraft;
        const splitInput = el('input', {
            className: 'form-check-input',
            type: 'checkbox',
            role: 'switch',
            id: 'bwSplitToggle',
            dataset: { output: 'output_split_enabled' },
            checked: !!o.output_split_enabled
        });
        const periodInput = el('input', {
            className: 'form-check-input',
            type: 'checkbox',
            role: 'switch',
            id: 'bwPeriodToggle',
            dataset: { output: 'output_strip_trailing_period' },
            checked: !!o.output_strip_trailing_period
        });
        const fieldsSpec = [
            ['output_max_count', '最多发送条数', 1, 10, 1, '内容简短时仍只发一条'],
            ['output_max_chars', '每条建议字数', 10, 2000, 1, '建议目标，不强行截断句子'],
            ['output_interval_seconds', '条间发送间隔（秒）', 0, 10, 0.1, '仅控制分段发送节奏']
        ];
        const numberInputs = [];
        const grid = el('div', { className: `bw-output${o.output_split_enabled ? '' : ' is-disabled'}` },
            fieldsSpec.map(([key, label, min, max, step, help]) => {
                const input = el('input', {
                    className: 'form-control form-control-sm',
                    type: 'number',
                    dataset: { output: key },
                    value: String(o[key]),
                    min: String(min),
                    max: String(max),
                    step: String(step),
                    disabled: !o.output_split_enabled,
                    onInput: e => {
                        o[key] = Number(e.target.value);
                        this.sync();
                        this.directory();
                    }
                });
                numberInputs.push(input);
                return el('label', { className: 'bw-output-field' },
                    label,
                    input,
                    el('small', { text: help })
                );
            })
        );
        splitInput.addEventListener('change', () => {
            o.output_split_enabled = splitInput.checked;
            grid.classList.toggle('is-disabled', !splitInput.checked);
            numberInputs.forEach(inp => { inp.disabled = !splitInput.checked; });
            this.sync();
            this.directory();
        });
        periodInput.addEventListener('change', () => {
            o.output_strip_trailing_period = periodInput.checked;
            this.sync();
            this.directory();
        });

        return el('details', { className: 'bw-history', dataset: { roleOutputSection: '' } },
            el('summary', null,
                el('span', { text: '回复方式（分段与标点）' }),
                el('span', { className: 'bw-summary-meta', text: o.output_split_enabled ? `分条发送 · 最多 ${o.output_max_count} 条` : '单条发送' })
            ),
            el('div', { className: 'bw-history-body' },
                el('div', { className: 'bw-toggle-row' },
                    el('div', { className: 'form-check form-switch modern-toggle mb-0' },
                        splitInput,
                        el('label', { className: 'form-check-label', for: 'bwSplitToggle', text: '分条发送回复' })
                    ),
                    el('div', { className: 'form-check form-switch modern-toggle mb-0' },
                        periodInput,
                        el('label', { className: 'form-check-label', for: 'bwPeriodToggle', text: '去掉末尾句号' })
                    )
                ),
                grid
            )
        );
    },

    buildJudgeTimingSettings(i) {
        const el = StudioUI.el;
        const o = i.outputDraft;
        const summaryEl = el('p', { className: 'bw-timing-summary' });
        const updateSummary = () => {
            summaryEl.textContent = `收到新消息时，距上次回复至少积累 ${o.trigger_msg_threshold || 0} 条消息且已过去 ${o.trigger_interval_minutes || 0} 分钟，才会触发主动接话判断；决定不接话后进入冷却期（不影响到点自动发言，不影响 @ 和引用回复）。`;
        };
        const fields = [
            ['trigger_msg_threshold', '至少积累消息数', 1000, '0 表示不限制消息数'],
            ['trigger_interval_minutes', '距上次回复至少（分钟）', 1440, '没有上次回复时不受限'],
            ['cooldown_msg_threshold', '不接话后至少新增消息数', 1000, '0 表示不限制消息数'],
            ['cooldown_minutes', '不接话后至少等待（分钟）', 1440, '0 表示不限制等待时间']
        ];
        updateSummary();
        return el('details', { className: 'bw-history', open: true },
            el('summary', null,
                el('span', { text: '触发与冷却条件' }),
                el('span', { className: 'bw-summary-meta', text: `${o.trigger_msg_threshold} 条 / ${o.trigger_interval_minutes} 分` })
            ),
            el('div', { className: 'bw-history-body' },
                el('div', { className: 'bw-output' },
                    fields.map(([key, label, max, help]) =>
                        el('label', { className: 'bw-output-field' },
                            label,
                            el('input', {
                                className: 'form-control form-control-sm',
                                type: 'number',
                                dataset: { output: key },
                                min: '0',
                                max: String(max),
                                required: true,
                                value: String(o[key]),
                                onInput: e => {
                                    o[key] = Number(e.target.value);
                                    updateSummary();
                                    this.sync();
                                    this.directory();
                                }
                            }),
                            el('small', { text: help })
                        )
                    )
                ),
                summaryEl
            )
        );
    },

    editor() {
        const el = StudioUI.el;
        const s = this.state;
        const i = this.item();
        const editorHost = s.body.querySelector('[data-editor]');
        if (!i || !editorHost) return;
        if (i.kind === 'chatbase') {
            this.chatBaseEditor(s, i, editorHost);
            return;
        }

        const isProfile = i.kind === 'profile';
        const isGlobal = i.kind === 'base';
        const readOnly = isProfile && !i.source?.editable;
        const scope = isProfile
            ? (i.source?.available
                ? `当前回复账号：${i.source.profile_id} · ${i.source.model}${readOnly ? '（只读）' : ' · 仅作用于采用此模型默认指令的聊天'}`
                : '跟随顶部所选参考聊天的回复账号')
            : `作用范围：${i.scope || '全局生效'}`;
        const saveLabel = isProfile ? '保存到此回复账号' : isGlobal ? '保存全局设置' : '保存修改';

        const { chat, chatMode, adoptedKey, adoptedLabel } = this.adoptionInfo();
        const shadowed = (isGlobal && chatMode && chatMode !== 'inherit') ||
            (isProfile && (adoptedKey === 'chatbase' || adoptedKey === 'base'));

        const nodes = [
            el('div', { className: 'bw-editor-heading' },
                el('div', null,
                    el('h2', { text: i.title }),
                    el('div', { className: 'bw-scope', text: scope })
                )
            )
        ];

        if (shadowed && chat) {
            const chatBaseId = `chatbase:${chat.id}`;
            nodes.push(
                el('div', { className: 'bw-shadow-alert', role: 'note' },
                    el('span', { text: `提示：参考聊天「${chat.chat_name}」当前采用「${adoptedLabel}」，修改此项不会影响该聊天（仍会影响其他未覆盖的聊天）。` }),
                    s.items.some(x => x.id === chatBaseId)
                        ? el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-surface',
                            text: '查看本聊天基础指令',
                            onClick: () => this.choose(chatBaseId)
                        })
                        : null
                )
            );
        }

        if (isGlobal) {
            nodes.push(
                el('div', { className: 'bw-mode', role: 'group', 'aria-label': '全局统一基础指令开关' },
                    el('button', {
                        type: 'button',
                        dataset: { mode: 'default' },
                        'aria-pressed': String(i.draftMode === 'default'),
                        onClick: () => { i.draftMode = 'default'; this.editor(); this.directory(); }
                    }, '关闭全局覆盖', el('small', { text: '设为「跟随默认」的聊天各自使用 Profile 默认指令' })),
                    el('button', {
                        type: 'button',
                        dataset: { mode: 'custom' },
                        'aria-pressed': String(i.draftMode === 'custom'),
                        onClick: () => { i.draftMode = 'custom'; this.editor(); this.directory(); }
                    }, '开启全局统一指令', el('small', { text: '设为「跟随默认」的聊天统一使用下方完整文本' }))
                )
            );
        }

        if (isProfile && !readOnly && s.base.mode === 'custom') {
            nodes.push(
                el('div', { className: 'bw-task-actions' },
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-outline-secondary',
                        dataset: { copyGlobal: '' },
                        text: '将已保存的全局统一指令复制到此草稿',
                        onClick: () => {
                            i.draft = s.base.content;
                            const ta = editorHost.querySelector('#bwText');
                            if (ta) ta.value = i.draft;
                            this.sync();
                            this.directory();
                        }
                    })
                )
            );
        }

        if ((isGlobal && i.draftMode === 'default') || readOnly) {
            nodes.push(this.buildSourceViewer(isGlobal));
        } else {
            const isCodePrompt = isGlobal || isProfile || i.kind === 'rule';
            const textLabel = isGlobal
                ? '全局统一基础指令文本'
                : isProfile
                    ? 'Profile 默认指令文本'
                    : i.kind === 'role'
                        ? '角色人设与说话风格'
                        : i.kind === 'judge'
                            ? '接话判断标准'
                            : '系统规则内容';
            nodes.push(
                el('div', { className: 'bw-edit-area' },
                    el('label', { className: 'bw-text-label', for: 'bwText' },
                        el('span', { text: textLabel }),
                        el('span', { className: 'bw-text-label-meta', text: isCodePrompt ? '系统指令文本' : '自然语言提示词' })
                    ),
                    el('textarea', {
                        id: 'bwText',
                        className: `bw-text${isCodePrompt ? ' is-code' : ''}`,
                        spellcheck: 'false',
                        maxLength: String(isGlobal || isProfile ? 100000 : 30000),
                        placeholder: i.kind === 'judge' ? '描述哪些话题值得主动接话、哪些情况保持安静…' : '输入指令内容…',
                        value: i.draft,
                        onInput: e => {
                            i.draft = e.target.value;
                            this.sync();
                            this.directory();
                        }
                    })
                )
            );
        }

        if (i.kind === 'role') nodes.push(this.buildRoleOutputSettings(i));
        if (i.kind === 'judge') nodes.push(this.buildJudgeTimingSettings(i));

        if (!isProfile && (i.kind === 'rule' || (isGlobal && s.base.history?.length))) {
            const historyChildren = [];
            if (i.kind === 'rule') {
                historyChildren.push(
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-outline-secondary',
                        dataset: { default: '' },
                        text: '填入系统默认规则（需保存后生效）',
                        onClick: () => {
                            i.draft = i.defaultText;
                            this.editor();
                            this.directory();
                        }
                    })
                );
            }
            if (isGlobal && s.base.history?.length) {
                historyChildren.push(
                    el('label', { className: 'bw-output-field' },
                        '恢复历史版本到当前草稿',
                        el('select', {
                            className: 'form-select form-select-sm',
                            dataset: { history: '' },
                            onChange: e => {
                                if (e.target.value === '') return;
                                const h = s.base.history.slice().reverse()[Number(e.target.value)];
                                i.draft = h.content;
                                i.draftMode = h.mode;
                                this.editor();
                                this.directory();
                            }
                        },
                            el('option', { value: '', text: '选择历史版本…' }),
                            ...s.base.history.slice().reverse().map((h, idx) =>
                                el('option', { value: String(idx), text: `v${h.version} · ${h.mode === 'custom' ? '开启全局覆盖' : '关闭全局覆盖'}` })
                            )
                        )
                    )
                );
            }
            nodes.push(
                el('details', { className: 'bw-history' },
                    el('summary', { text: '恢复默认与历史版本' }),
                    el('div', { className: 'bw-history-body' }, ...historyChildren)
                )
            );
        }

        const scrollBody = el('div', { className: 'bw-editor-scroll' }, ...nodes);
        editorHost.replaceChildren(scrollBody, this.buildFooter(saveLabel, readOnly));
        this.sync();
    },

    output(row) {
        return {
            output_split_enabled: !!row.output_split_enabled,
            output_max_count: row.output_max_count ?? 3,
            output_max_chars: row.output_max_chars ?? 120,
            output_interval_seconds: row.output_interval_seconds ?? 1,
            output_strip_trailing_period: row.output_strip_trailing_period !== false
        };
    },

    sync() {
        const s = this.state;
        const i = this.item();
        if (!s || !i) return;
        const dirty = this.changed(i);
        s.quick?.();
        this.syncFlow();

        const previewNote = s.body.querySelector('[data-preview-note]');
        if (previewNote) {
            previewNote.hidden = s.previewKey === JSON.stringify([this.request(false), this.request(true)]);
        }
        const statusEl = s.body.querySelector('[data-status]');
        if (statusEl) {
            statusEl.textContent = s.notice || '';
            statusEl.classList.toggle('is-error', !!s.noticeError);
        }
        const countEl = s.body.querySelector('[data-count]');
        if (countEl) {
            const parts = [];
            if (i.draft.length) parts.push(`${StudioUI.formatNumber(i.draft.length)} 字符`);
            parts.push(dirty ? '有未保存修改' : '已保存');
            countEl.textContent = parts.join(' · ');
        }
        const saveBtn = s.body.querySelector('[data-save]');
        if (saveBtn) {
            const allowEmpty = (i.kind === 'base' && i.draftMode === 'default') || (i.kind === 'chatbase' && i.draftMode !== 'custom');
            saveBtn.disabled = s.busy || !dirty || (!allowEmpty && !i.draft.trim());
        }
        const undoBtn = s.body.querySelector('[data-undo]');
        if (undoBtn) undoBtn.disabled = s.busy || !dirty;
    },

    syncFlow() {
        const el = StudioUI.el;
        const s = this.state;
        const { chat, chatMode, adoptedLabel } = this.adoptionInfo();
        const decision = s.scene === 'decision';
        const flow = s.body.querySelector('[data-base-flow]');
        if (!flow) return;

        const hasDraft = this.hasReplyDraft();
        const nodes = [];
        if (decision) {
            nodes.push(
                el('span', { text: '当前场景：' }),
                el('strong', { text: `${chat?.chat_name || '未选择聊天'} · 主动接话判断` })
            );
        } else {
            nodes.push(
                el('span', { text: '生效路径：' }),
                el('strong', { text: chat ? chat.chat_name : '默认回复账号' }),
                el('span', { text: '→' }),
                el('span', { text: chat && !chatMode ? '正在读取…' : adoptedLabel }),
                hasDraft
                    ? el('span', { className: 'bw-pill bw-pill-draft', text: '含草稿改动' })
                    : el('span', { className: 'bw-pill bw-pill-active', text: '已保存' })
            );
        }
        flow.replaceChildren(...nodes);

        const previewBtn = s.body.querySelector('[data-inline-preview]');
        if (previewBtn) previewBtn.textContent = decision ? '查看接话指令结构' : '对比最终发送指令';

        const testBtn = s.body.querySelector('[data-start-test]');
        if (testBtn) {
            testBtn.hidden = decision;
            testBtn.disabled = s.busy || !chat || !chatMode;
            testBtn.textContent = this.hasReplyDraft() ? '用草稿开始对话测试' : '进入对话测试';
        }
    },

    async save() {
        const s = this.state;
        const i = this.item();
        if (!s || !i || s.busy) return;
        if ([...s.body.querySelectorAll('[data-output]')].some(e => !e.disabled && !e.reportValidity())) return;
        s.busy = true;
        AssistantStudio.state.select.disabled = true;
        this.sync();
        this.status('正在保存…');
        s.body.querySelectorAll('.bw-editor textarea, .bw-editor select, .bw-editor input, [data-mode], [data-default], [data-copy-global], [data-base-copy]').forEach(e => { e.disabled = true; });
        try {
            let result;
            if (i.kind === 'chatbase') {
                result = await API.put(`/api/assistant/prompts/chats/${i.chatId}/base`, {
                    version: i.config.version,
                    mode: i.draftMode,
                    content: i.draft
                });
                i.config = { ...i.config, ...result };
                i.mode = i.draftMode = result.mode;
                i.content = i.draft = result.content;
                i.needsRefresh = true;
            } else if (i.kind === 'base') {
                result = await API.put('/api/assistant/prompts/base', {
                    version: s.base.version,
                    content: i.draftMode === 'default' ? null : i.draft
                });
                s.base = result;
                i.content = i.draft = result.content;
                i.mode = i.draftMode = result.mode;
            } else if (i.kind === 'profile') {
                const { profile_id, model, fingerprint } = i.source;
                result = await API.put('/api/assistant/prompts/base/source' + (s.chatId ? '?chat_id=' + Number(s.chatId) : ''), {
                    profile_id,
                    model,
                    fingerprint,
                    content: i.draft
                });
                s.baseSource = i.source = result;
                i.content = i.draft = result.content;
            } else if (i.kind === 'rule') {
                result = await API.put('/api/assistant/prompts/rules', {
                    version: s.rules.version,
                    changes: { [i.key]: i.draft }
                });
                s.rules.version = result.version;
                i.content = i.draft = result.texts[i.key];
            } else {
                result = await (i.kind === 'role' ? API.roles : API.judges).update(i.key, {
                    prompt: i.draft,
                    revision: i.revision,
                    ...(i.outputDraft || {})
                });
                i.revision = result.revision;
                i.content = i.draft = result.prompt ?? i.draft;
                if (i.outputDraft) i.outputSaved = { ...i.outputDraft };
            }
            const okMsg = result.cache_refreshed === false
                ? '已保存，助手下次启动时加载生效'
                : (result.message || '保存成功');
            this.status(okMsg, false);
            StudioUI.notifySuccess(okMsg);
        } catch (e) {
            const conflictHint = e.status === 409 ? '（配置已在别处更新，请先复制草稿后重新打开）' : '';
            const errMsg = `保存失败：${e.message}${conflictHint}`;
            this.status(errMsg, true);
            StudioUI.notifyError(errMsg);
        } finally {
            s.busy = false;
            if (this.state === s) {
                AssistantStudio.state.select.disabled = !s.overview.chats?.length;
                this.editor();
                this.directory();
                if (i.needsRefresh || ['role', 'base', 'profile'].includes(i.kind)) {
                    i.needsRefresh = false;
                    this.loadChatBase(false, true);
                }
            }
        }
    },

    request(draft, scene = this.state.scene) {
        const s = this.state;
        const chat = this.chat();
        const role = s.items.find(i => i.id === `role:${chat?.role?.id}`);
        const judge = s.items.find(i => i.id === `judge:${chat?.judge?.id}`);
        const cb = s.items.find(i => i.id === `chatbase:${s.chatId}`);
        const target = scene === 'reply' ? role : judge;
        const global = s.items.find(i => i.id === 'base');
        const profile = this.profileItem();
        const profileDraft = draft && scene === 'reply' && this.changed(profile) && profile?.source
            ? { profile_base_draft: { profile_id: profile.source.profile_id, model: profile.source.model, content: profile.draft } }
            : {};
        return {
            ...(cb ? { chat_base_mode: cb[draft ? 'draftMode' : 'mode'], chat_base_content: cb[draft ? 'draft' : 'content'] } : {}),
            scene,
            chat_id: s.chatId ? Number(s.chatId) : null,
            role_id: role?.key,
            judge_id: judge?.key,
            draft: target ? { prompt: target[draft ? 'draft' : 'content'], ...target[draft ? 'outputDraft' : 'outputSaved'] } : {},
            rule_draft: Object.fromEntries(s.items.filter(i => i.kind === 'rule').map(i => [i.key, i[draft ? 'draft' : 'content']])),
            history: '',
            use_chat_history: !!s.chatId,
            global_base_mode: global[draft ? 'draftMode' : 'mode'],
            global_base_content: global[draft ? 'draft' : 'content'],
            ...profileDraft,
            content: '你好，聊聊最近的游戏？'
        };
    },

    hasReplyDraft() {
        const s = this.state;
        if (!s) return false;
        return s.items.some(i => this.changed(i) && (
            i.kind === 'base' ||
            i.kind === 'profile' ||
            i.kind === 'rule' ||
            i.id === `role:${this.chat()?.role?.id}` ||
            i.id === `chatbase:${s.chatId}`
        ));
    },

    checkContext() {
        const i = this.item();
        const chat = this.chat();
        const s = this.state;
        const mode = i.kind === 'judge' ? 'decision' : chat ? 'compare' : 'preview';
        const isBoundMismatch = ['role', 'judge'].includes(i.kind) && chat?.[i.kind]?.id !== i.key;
        const matchingChats = isBoundMismatch
            ? (s.overview.chats || []).filter(c => c[i.kind]?.id === i.key)
            : [];
        let block = '';
        if (mode !== 'preview') {
            if (!chat) {
                block = '请先在顶部选择一个参考聊天，或在「聊天」页面添加聊天。';
            } else if (isBoundMismatch) {
                const kindLabel = i.kind === 'judge' ? '接话判断' : '角色';
                block = matchingChats.length
                    ? `参考聊天「${chat.chat_name}」未绑定当前${kindLabel}，可一键切换到已绑定的聊天进行测试：`
                    : `目前还没有聊天绑定这个${kindLabel}，请先在「聊天」页面为某个聊天绑定后再试测。`;
            }
        }
        return {
            mode,
            item: i.id,
            request: this.request(true, mode === 'decision' ? 'decision' : 'reply'),
            revision: [
                s.base.version,
                s.rules.version,
                s.baseSource?.fingerprint,
                s.items.find(x => x.id === `chatbase:${s.chatId}`)?.config?.version,
                s.items.find(x => x.id === `role:${chat?.role?.id}`)?.revision,
                s.items.find(x => x.id === `judge:${chat?.judge?.id}`)?.revision
            ],
            label: [
                chat ? `参考聊天：${chat.chat_name}` : '',
                mode === 'decision'
                    ? (chat?.judge ? `判断器：${chat.judge.display_name}` : '')
                    : (chat?.role ? `角色：${chat.role.display_name}` : '')
            ].filter(Boolean).join(' · '),
            block,
            suggestedChats: matchingChats,
            onSwitchChat: targetChatId => AssistantStudio.setChat(targetChatId),
            preview: () => this.preview()
        };
    },

    buildPromptBlock(b, open = false, isChanged = false) {
        const el = StudioUI.el;
        const roleLabel = {
            system: '底层系统指令',
            developer: '行为与角色规则',
            baseInstructions: '基础指令层',
            user: '用户消息与上下文',
            schema: '输出格式约束',
            reference: '运行时参考'
        }[b.role] || b.role;
        const chat = this.chat();
        const roleItem = this.state.items.find(i => i.id === `role:${chat?.role?.id}`);
        const sourceId = b.id === 'base'
            ? (this.state.items.some(i => i.id === `chatbase:${this.state.chatId}`) ? `chatbase:${this.state.chatId}` : 'base')
            : b.editable === 'system'
                ? `rule:${b.id}`
                : ['role', 'output'].includes(b.editable)
                    ? roleItem?.id
                    : b.editable === 'judge'
                        ? `judge:${chat?.judge?.id}`
                        : null;

        const bodyNodes = [];
        if (sourceId) {
            bodyNodes.push(
                el('div', { className: 'bw-block-actions' },
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-surface',
                        dataset: { sourceId },
                        text: '前往编辑此项',
                        onClick: () => {
                            this.closeDrawer();
                            this.choose(sourceId);
                        }
                    })
                )
            );
        }
        bodyNodes.push(el('pre', { tabIndex: 0, text: b.content || '' }));

        return el('details', { className: 'bw-block', open: !!open },
            el('summary', null,
                el('span', { text: b.title }),
                el('span', { className: 'bw-summary-meta' },
                    isChanged ? el('span', { className: 'bw-pill bw-pill-draft', text: '已修改' }) : null,
                    el('span', { text: roleLabel })
                )
            ),
            el('div', { className: 'bw-block-body' }, ...bodyNodes)
        );
    },

    openDrawer(title, toolbarNodes, bodyNodes) {
        const el = StudioUI.el;
        const s = this.state;
        const backdrop = s.body.querySelector('[data-drawer-backdrop]');
        if (!backdrop) return;
        const drawer = el('aside', {
            className: 'bw-drawer',
            role: 'dialog',
            'aria-label': title
        },
            el('header', { className: 'bw-drawer-header' },
                el('h3', { text: title }),
                el('button', {
                    type: 'button',
                    className: 'btn-close',
                    'aria-label': '关闭侧边面板',
                    onClick: () => this.closeDrawer()
                })
            ),
            toolbarNodes?.length ? el('div', { className: 'bw-drawer-toolbar' }, ...toolbarNodes) : null,
            el('div', { className: 'bw-drawer-body', dataset: { drawerBody: '' } }, ...bodyNodes)
        );
        backdrop.replaceChildren(drawer);
        backdrop.hidden = false;
    },

    async preview(overrideScene) {
        const el = StudioUI.el;
        const s = this.state;
        const scene = overrideScene || s.scene;
        s.scene = scene;
        s.drawerMode = 'preview';
        const seq = ++s.seq;

        const sceneSelect = el('select', {
            className: 'form-select form-select-sm',
            dataset: { scene: '' },
            value: scene,
            onChange: e => this.preview(e.target.value)
        },
            el('option', { value: 'reply', text: '主回复场景', selected: scene === 'reply' }),
            el('option', { value: 'decision', text: '主动接话判断场景', selected: scene === 'decision' })
        );

        this.openDrawer(
            '最终发送指令对比',
            [el('label', null, '请求场景', sceneSelect)],
            [el('div', { className: 'bw-loading', role: 'status' },
                el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
                '正在组装已保存配置与当前草稿…'
            )]
        );

        try {
            const requests = [this.request(false, scene), this.request(true, scene)];
            const results = await Promise.all(requests.map(body => API.post('/api/assistant/prompts/preview', body)));
            if (this.state !== s || seq !== s.seq) return;
            s.previewKey = JSON.stringify(requests);

            const versions = results.map(r => r.blocks || []);
            const ids = [...new Set(versions.flat().map(b => b.id))];
            const differences = ids.filter(id => versions[0].find(b => b.id === id)?.content !== versions[1].find(b => b.id === id)?.content);

            const summaryBadge = differences.length
                ? el('span', { className: 'bw-pill bw-pill-draft', text: `共有 ${differences.length} 个模块发生变化` })
                : el('span', { className: 'bw-pill bw-pill-active', text: '草稿与已保存配置完全一致' });
            const staleNote = el('small', { dataset: { previewNote: '' }, hidden: true, text: '配置已变更，可重新对比' });

            const compareGrid = el('div', { className: 'bw-compare' },
                versions.map((blocks, idx) => {
                    const isDraftCol = idx === 1;
                    return el('div', { className: `bw-compare-col${isDraftCol ? ' is-draft' : ''}` },
                        el('div', { className: 'bw-compare-col-title' },
                            el('span', { text: isDraftCol ? '当前草稿' : '已保存版本' }),
                            el('small', { text: `${blocks.length} 个模块` })
                        ),
                        ...blocks.map(b => {
                            const changed = differences.includes(b.id);
                            const shouldOpen = changed || (isDraftCol && b.id === 'base');
                            return this.buildPromptBlock(b, shouldOpen, changed);
                        })
                    );
                })
            );

            this.openDrawer(
                '最终发送指令对比',
                [
                    el('label', null, '请求场景', sceneSelect),
                    summaryBadge,
                    staleNote,
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-outline-secondary ms-auto',
                        text: '刷新对比',
                        onClick: () => this.preview(scene)
                    })
                ],
                [
                    el('p', { className: 'bw-scope mb-0', text: '仅在本地组装预览，不会调用模型或计费。展开任意模块可查看完整原文并跳转编辑。' }),
                    compareGrid
                ]
            );
            this.sync();
        } catch (e) {
            if (this.state === s && seq === s.seq) {
                this.openDrawer(
                    '最终发送指令对比',
                    [el('label', null, '请求场景', sceneSelect)],
                    [el('div', { className: 'tl-error', role: 'alert', text: `预览失败：${e.message}` })]
                );
            }
        }
    },

    async snapshots(overrideScene) {
        const el = StudioUI.el;
        const s = this.state;
        const scene = overrideScene || s.scene;
        s.scene = scene;
        s.drawerMode = 'snapshots';

        if (!s.chatId) {
            StudioUI.notifyError('请先在顶部选择一个参考聊天');
            return;
        }

        const seq = ++s.seq;
        const sceneSelect = el('select', {
            className: 'form-select form-select-sm',
            dataset: { scene: '' },
            value: scene,
            onChange: e => this.snapshots(e.target.value)
        },
            el('option', { value: 'reply', text: '主回复记录', selected: scene === 'reply' }),
            el('option', { value: 'decision', text: '主动接话判断记录', selected: scene === 'decision' })
        );

        this.openDrawer(
            '最近真实请求记录',
            [el('label', null, '场景', sceneSelect)],
            [el('div', { className: 'bw-loading', role: 'status' },
                el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
                '正在读取该聊天的真实请求快照…'
            )]
        );

        try {
            const list = await API.get(`/api/assistant/prompts/chats/${s.chatId}/snapshots`);
            if (this.state !== s || seq !== s.seq) return;
            const rows = (list.items || []).filter(i => i.scene === scene);
            if (!rows.length) {
                this.openDrawer(
                    '最近真实请求记录',
                    [el('label', null, '场景', sceneSelect)],
                    [
                        el('div', { className: 'bw-default' },
                            el('h3', { text: '暂无真实请求记录' }),
                            el('p', { text: '该聊天在此场景下尚未产生实际调用。在微信收到消息并完成一次回复后，这里会保留最近 20 次实际发送给模型的指令快照。' })
                        )
                    ]
                );
                return;
            }

            const timeSelect = el('select', {
                className: 'form-select form-select-sm',
                dataset: { snapshotSelect: '' }
            },
                ...rows.map(r => el('option', { value: r.id, text: StudioUI.formatDateTime(r.created) }))
            );
            const evidenceEl = el('div', { className: 'bw-evidence', dataset: { evidence: '' } });
            const contentHost = el('div', { className: 'd-flex flex-column gap-2', dataset: { snapshotContent: '' } });

            this.openDrawer(
                '最近真实请求记录',
                [
                    el('label', null, '场景', sceneSelect),
                    el('label', null, '请求时间', timeSelect)
                ],
                [
                    evidenceEl,
                    contentHost
                ]
            );

            const loadDetail = async id => {
                const token = ++s.seq;
                contentHost.replaceChildren(
                    el('div', { className: 'bw-loading', role: 'status' },
                        el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
                        '正在读取快照详情…'
                    )
                );
                try {
                    const p = await API.get(`/api/assistant/prompts/chats/${s.chatId}/snapshots/${encodeURIComponent(id)}`);
                    if (this.state !== s || s.seq !== token) return;
                    const base = p.base_instructions;
                    const currentFingerprint = s.items.find(i => i.id === `chatbase:${s.chatId}`)?.config?.composition?.fingerprint || s.base.fingerprint;
                    const isSame = base && base.fingerprint === currentFingerprint;

                    evidenceEl.replaceChildren(
                        el('div', { className: 'd-flex align-items-center flex-wrap gap-2 mb-1' },
                            el('strong', { text: `模型：${p.model || '未记录'}` }),
                            p.runtime_profile ? el('span', { className: 'bw-pill bw-pill-neutral', text: p.runtime_profile }) : null,
                            base
                                ? el('span', {
                                    className: `bw-pill ${isSame ? 'bw-pill-active' : 'bw-pill-warning'}`,
                                    text: isSame ? '基础指令与当前已保存配置一致' : '与当前配置不同（或待后续请求更新）'
                                })
                                : el('span', { className: 'bw-pill bw-pill-neutral', text: '未记录基础指令层' })
                        ),
                        el('div', {
                            className: 'bw-scope mb-0',
                            text: '这里展示实际发送给模型的提示词记录，用于核对配置是否已生效。'
                        })
                    );

                    const blocks = [
                        {
                            title: '实际基础指令',
                            role: 'baseInstructions',
                            content: base?.content || (base ? '采用运行环境原生默认指令（未提供原文）' : '本次请求未记录基础指令字段')
                        },
                        {
                            title: '实际行为与角色规则',
                            role: 'developer',
                            content: p.developer_instructions || '当前场景未记录此字段'
                        },
                        {
                            title: '完整原始快照（JSON）',
                            role: 'reference',
                            content: JSON.stringify(p, null, 2)
                        }
                    ];
                    contentHost.replaceChildren(
                        ...blocks.map((b, idx) => this.buildPromptBlock(b, idx === 1, false))
                    );
                } catch (e) {
                    if (this.state === s && s.seq === token) {
                        contentHost.replaceChildren(
                            el('div', { className: 'tl-error', role: 'alert', text: `读取快照失败：${e.message}` })
                        );
                    }
                }
            };

            timeSelect.onchange = e => loadDetail(e.target.value);
            await loadDetail(rows[0].id);
        } catch (e) {
            if (this.state === s) {
                this.openDrawer(
                    '最近真实请求记录',
                    [el('label', null, '场景', sceneSelect)],
                    [el('div', { className: 'tl-error', role: 'alert', text: `读取失败：${e.message}` })]
                );
            }
        }
    }
};
