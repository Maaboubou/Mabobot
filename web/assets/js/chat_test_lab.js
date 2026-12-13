// Continuous sandbox test conversations using the configuration captured at creation.
const ChatTestLab = {
    open(options = {}) { return AssistantStudio.open({ ...options, view: 'lab' }); },

    async mount(body, studio) {
        const el = StudioUI.el;
        const s = this.state = {
            body,
            studio,
            sessions: [],
            session: null,
            events: [],
            cursor: 0,
            seq: 0,
            pendingFiles: [],
            previewUrls: [],
            sessionDraftKeys: new Map(),
            lastRenderSig: ''
        };

        const closeListBtn = el('button', { type: 'button', className: 'btn btn-sm btn-link', dataset: { closeList: '' }, text: '收起' });
        const variantSelect = el('select', { className: 'form-select form-select-sm', dataset: { variant: '' } },
            el('option', { value: 'saved', text: '已保存配置' }),
            el('option', { value: 'draft', text: '当前未保存草稿' })
        );
        const createBtn = el('button', { type: 'button', className: 'btn btn-primary btn-sm w-100', dataset: { create: '' }, text: '新建测试会话' });
        const sessionListNav = el('nav', { className: 'tl-session-list', 'aria-label': '测试会话列表', dataset: { sessionList: '' } });

        const listToggleBtn = el('button', {
            type: 'button',
            className: 'btn btn-sm btn-outline-secondary',
            dataset: { listToggle: '' },
            'aria-expanded': 'false',
            text: '会话列表'
        });
        const headingEl = el('h3', { dataset: { heading: '' }, text: '对话测试' });
        const stateEl = el('small', { dataset: { state: '' } });
        const resetBtn = el('button', { type: 'button', dataset: { reset: '' } }, StudioUI.icon('arrow-counterclockwise'), '重置会话');
        const deleteBtn = el('button', { type: 'button', className: 'is-danger', dataset: { delete: '' } }, StudioUI.icon('trash'), '删除会话');
        const menuDetails = el('details', { className: 'tl-menu', hidden: true },
            el('summary', null, StudioUI.icon('three-dots'), '管理'),
            el('div', null, resetBtn, deleteBtn)
        );

        const draftBanner = el('div', { className: 'tl-draft-banner', dataset: { draftBanner: '' }, hidden: true });
        const transcriptEl = el('div', { className: 'tl-transcript', dataset: { transcript: '' }, 'aria-live': 'polite' });

        const quoteSenderInput = el('input', {
            className: 'form-control form-control-sm',
            dataset: { quoteSender: '' },
            'aria-label': '被引用发言人',
            placeholder: '被引用人（默认机器人）',
            maxLength: '160'
        });
        const quoteInput = el('input', {
            className: 'form-control form-control-sm',
            dataset: { quote: '' },
            'aria-label': '引用消息内容',
            placeholder: '输入被引用的消息内容…',
            maxLength: '12000'
        });
        const quoteRow = el('div', { className: 'tl-quote-row', dataset: { quoteRow: '' }, hidden: true }, quoteSenderInput, quoteInput);

        const messageInput = el('textarea', {
            id: 'tlMessage',
            className: 'form-control',
            rows: '2',
            maxLength: '20000',
            'aria-label': '测试消息',
            placeholder: '输入模拟发给机器人的消息…'
        });
        const fileChipsEl = el('div', { className: 'tl-file-chips', dataset: { fileChips: '' } });
        const fileInput = el('input', { type: 'file', multiple: true, dataset: { files: '' } });
        const kindSelect = el('select', { className: 'form-select form-select-sm tl-event-kind', 'aria-label': '模拟消息类型', dataset: { kind: '' } },
            el('option', { value: 'message', text: '普通消息' }),
            el('option', { value: 'mention', text: '@机器人' }),
            el('option', { value: 'quote', text: '引用消息' })
        );
        const senderInput = el('input', {
            className: 'form-control form-control-sm tl-sender-field',
            dataset: { sender: '' },
            value: '测试用户',
            maxLength: '160',
            'aria-label': '模拟发言人'
        });
        const senderWrap = el('label', { className: 'tl-sender-wrap', dataset: { senderWrap: '' } }, '发言人', senderInput);
        const stopBtn = el('button', { type: 'button', className: 'btn btn-outline-danger btn-sm', dataset: { stop: '' }, hidden: true, text: '停止生成' });
        const sendBtn = el('button', { type: 'button', className: 'btn btn-primary btn-sm', dataset: { send: '' }, text: '发送' });
        const statusEl = el('p', { className: 'tl-status', dataset: { status: '' }, role: 'status' });

        const composerEl = el('div', { className: 'tl-composer', dataset: { composer: '' }, hidden: true },
            quoteRow,
            messageInput,
            fileChipsEl,
            el('div', { className: 'tl-compose-footer' },
                el('label', { className: 'btn btn-sm btn-outline-secondary tl-upload', title: '添加测试附件（最多 4 个，单个不超过 6 MB）' },
                    StudioUI.icon('paperclip'),
                    el('span', { className: 'visually-hidden', text: '添加附件' }),
                    fileInput
                ),
                kindSelect,
                senderWrap,
                el('div', { className: 'tl-compose-actions' },
                    el('span', { className: 'tl-shortcut-hint', text: 'Ctrl + Enter 发送' }),
                    stopBtn,
                    sendBtn
                )
            ),
            statusEl
        );

        const aside = el('aside', { className: 'tl-sessions' },
            el('div', { className: 'tl-rail-title' },
                el('h3', { text: '测试会话' }),
                closeListBtn
            ),
            el('div', { className: 'tl-create-box' },
                el('label', { className: 'tl-variant' }, '新建时使用的配置', variantSelect),
                el('small', { className: 'test-config-source', dataset: { configSource: '' }, hidden: true }),
                createBtn
            ),
            sessionListNav,
            el('div', { className: 'tl-safety-note' },
                '沙箱隔离测试：自动带入当前聊天的近期上下文，不会向微信发送任何消息。测试会真实调用模型并计入用量；最多保留 4 个临时会话，服务重启后自动清空。'
            )
        );

        const main = el('main', { className: 'tl-conversation' },
            el('header', { className: 'tl-conversation-heading' },
                listToggleBtn,
                el('div', { className: 'tl-heading-text' }, headingEl, stateEl),
                menuDetails
            ),
            draftBanner,
            transcriptEl,
            composerEl
        );

        body.replaceChildren(el('div', { className: 'tl-grid' }, aside, main));
        s.el = name => body.querySelector('[data-' + name + ']');

        const toggleList = open => {
            body.classList.toggle('tl-show-list', open);
            listToggleBtn.setAttribute('aria-expanded', String(open));
            if (open) variantSelect.focus();
        };
        listToggleBtn.onclick = () => toggleList(!body.classList.contains('tl-show-list'));
        closeListBtn.onclick = () => { toggleList(false); listToggleBtn.focus(); };
        sessionListNav.onclick = e => {
            const button = e.target.closest('[data-session]');
            if (button && !this.mutating()) {
                toggleList(false);
                this.select(button.dataset.session);
            }
        };
        createBtn.onclick = () => this.create();
        kindSelect.onchange = () => {
            quoteRow.hidden = kindSelect.value !== 'quote';
            if (!quoteRow.hidden) quoteInput.focus();
        };
        sendBtn.onclick = () => this.send();
        stopBtn.onclick = () => this.stop();
        resetBtn.onclick = () => this.remove('reset');
        deleteBtn.onclick = () => this.remove('delete');

        fileInput.onchange = () => {
            const incoming = [...(fileInput.files || [])];
            if (!incoming.length) return;
            for (const f of incoming) {
                if (s.pendingFiles.length >= 4) {
                    this.status('最多支持添加 4 个附件');
                    break;
                }
                if (f.size > 6 * 1024 * 1024) {
                    this.status(`「${f.name}」超过 6 MB 限制，已跳过`);
                    continue;
                }
                s.pendingFiles.push(f);
            }
            fileInput.value = '';
            this.renderFileChips();
        };

        messageInput.onkeydown = e => {
            if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
                e.preventDefault();
                this.send();
            }
        };

        const onOutsideClick = e => {
            if (menuDetails.open && !menuDetails.contains(e.target)) menuDetails.open = false;
        };
        const onKeyDown = e => {
            if (e.key === 'Escape' && menuDetails.open) {
                e.stopPropagation();
                menuDetails.open = false;
            }
        };
        body.addEventListener('click', onOutsideClick);
        studio.modal.addEventListener('keydown', onKeyDown, true);
        studio.modal.addEventListener('hidden.bs.modal', () => {
            this.revokePreviewUrls();
            studio.modal.removeEventListener('keydown', onKeyDown, true);
        }, { once: true });

        this.syncVariant();
        this.render(true);
        try {
            await this.refreshList(s);
            if (this.state !== s) return;
            s.ready = true;
            this.changeChat();
        } catch (error) {
            if (this.state !== s) return;
            this.status('读取测试会话列表失败：' + error.message);
            const retry = el('button', {
                type: 'button',
                className: 'btn btn-sm btn-outline-secondary ms-2',
                text: '重试',
                onClick: () => this.mount(body, studio)
            });
            statusEl.append(retry);
        }
    },

    revokePreviewUrls() {
        const s = this.state;
        if (!s?.previewUrls) return;
        for (const url of s.previewUrls) URL.revokeObjectURL(url);
        s.previewUrls = [];
    },

    renderFileChips() {
        const el = StudioUI.el;
        const s = this.state;
        if (!s) return;
        this.revokePreviewUrls();
        const host = s.el('file-chips');
        if (!host) return;
        const chips = s.pendingFiles.map((file, idx) => {
            let thumb = null;
            if (file.type?.startsWith('image/')) {
                const url = URL.createObjectURL(file);
                s.previewUrls.push(url);
                thumb = el('img', { className: 'tl-file-chip-thumb', src: url, alt: file.name });
            }
            return el('span', { className: 'tl-file-chip' },
                thumb || StudioUI.icon('file-earmark'),
                el('span', { text: `${file.name} (${(file.size / 1024).toFixed(1)} KB)` }),
                el('button', {
                    type: 'button',
                    'aria-label': `移除附件 ${file.name}`,
                    text: '×',
                    onClick: () => {
                        s.pendingFiles.splice(idx, 1);
                        this.renderFileChips();
                    }
                })
            );
        });
        host.replaceChildren(...chips);
    },

    status(text) {
        const s = this.state;
        if (s) s.el('status').textContent = text;
    },

    mutating() {
        const s = this.state;
        return !!(s?.sending || s?.creating || s?.removing);
    },

    syncVariant() {
        const el = StudioUI.el;
        const s = this.state;
        if (!s) return;
        const draft = AssistantStudio.draftRequest();
        const draftItems = AssistantStudio.draftSummary();
        const select = s.el('variant');
        select.options[1].disabled = !draft;
        select.options[1].textContent = draft
            ? (draftItems.length ? `当前未保存草稿（${draftItems.length} 项改动）` : '当前未保存草稿')
            : '当前未保存草稿（暂无改动）';
        const snapshot = JSON.stringify(draft);
        if (s.draftKey !== snapshot) select.value = draft ? 'draft' : 'saved';
        s.draftKey = snapshot;
        const scope = s.el('config-source');
        const options = s.studio.options;
        const fromChat = options?.pendingChat && Number(options.chatId) === s.studio.chatId;
        const updateBtnLabel = () => {
            scope.hidden = !fromChat;
            if (fromChat) {
                scope.textContent = draft === options.request && select.value === 'draft'
                    ? `试用「${options.roleLabel}」的角色设定及回复方式。账号、权限等沿用已保存配置。`
                    : '未保存的聊天设置不会用于本次测试。';
            }
            const label = select.value === 'draft' ? '用当前草稿新建会话' : '用已保存配置新建会话';
            s.el('create').textContent = label;
            const first = s.el('first');
            if (first) first.textContent = label;
            const notice = s.el('first-source');
            if (notice) notice.textContent = scope.hidden ? '' : scope.textContent;
        };
        select.onchange = updateBtnLabel;
        updateBtnLabel();

        // Draft drift banner when viewing a session whose captured config differs from current unsaved draft
        const banner = s.el('draft-banner');
        if (banner) {
            const session = s.session;
            const capturedKey = session ? s.sessionDraftKeys.get(session.id) : undefined;
            const hasDraft = !!draft;
            const drifted = session && hasDraft && (session.variant !== 'draft' || (capturedKey !== undefined && capturedKey !== snapshot));
            if (drifted) {
                banner.hidden = false;
                const summary = draftItems.length ? `（${draftItems.slice(0, 3).join('、')}${draftItems.length > 3 ? '等' : ''}）` : '';
                banner.replaceChildren(
                    el('span', { text: `编辑器有未应用到本会话的草稿改动${summary}，当前会话仍沿用创建时配置。` }),
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-surface',
                        text: '用最新草稿新建会话',
                        onClick: () => this.create({ variant: 'draft', request: draft })
                    })
                );
            } else {
                banner.hidden = true;
                banner.replaceChildren();
            }
        }
    },

    async refreshList(s) {
        const r = await API.get('/api/assistant/test-lab/sessions');
        if (this.state !== s) return;
        s.sessions = (r.items || []).sort((a, b) => (b.updated || 0) - (a.updated || 0));
        this.list();
    },

    list() {
        const el = StudioUI.el;
        const s = this.state;
        const host = s.el('session-list');
        const filtered = s.sessions.filter(x => Number(x.chat_id) === s.studio.chatId);
        if (!filtered.length) {
            host.replaceChildren(el('p', { className: 'tl-muted', text: '暂无会话，点击上方按钮新建。' }));
            return;
        }
        host.replaceChildren(
            ...filtered.map(x => {
                const time = x.updated ? StudioUI.formatTime(x.updated) : '';
                const meta = [this.version(x), this.label(x.status), time].filter(Boolean).join(' · ');
                return el('button', {
                    type: 'button',
                    dataset: { session: x.id },
                    'aria-current': String(x.id === s.session?.id)
                },
                    el('strong', { text: x.chat_name || '测试会话' }),
                    el('span', { text: meta })
                );
            })
        );
    },

    version(r) { return r.variant === 'draft' ? '草稿快照' : '已保存配置'; },

    label(value) {
        return {
            loading: '读取中',
            preparing: '初始化中',
            idle: '就绪',
            running: '思考中',
            failed: '执行失败',
            cancelled: '已停止'
        }[value] || '';
    },

    changeChat() {
        const s = this.state;
        this.syncVariant();
        this.list();
        s.body.classList.remove('tl-show-list');
        s.el('list-toggle').setAttribute('aria-expanded', 'false');
        this.select(s.sessions.find(x => Number(x.chat_id) === s.studio.chatId)?.id);
    },

    controls() {
        const s = this.state;
        const busy = this.mutating();
        const status = s.session?.status;
        const hasSession = !!s.session;
        s.el('composer').hidden = !hasSession;
        s.el('send').disabled = busy || status !== 'idle';
        s.body.querySelector('#tlMessage').disabled = busy || !hasSession;
        s.el('files').disabled = busy || !hasSession;
        s.el('sender').disabled = busy || !hasSession;
        s.el('kind').disabled = busy || !hasSession;
        s.el('quote').disabled = busy || !hasSession;
        s.el('kind').querySelector('[value=mention]').disabled = !s.session?.is_group;
        s.el('sender-wrap').hidden = s.session && s.session.is_group === false;
        s.el('create').disabled = busy || !s.ready || !s.studio.chatId;
        s.el('stop').hidden = !['running', 'preparing'].includes(status);
        s.el('variant').disabled = busy;
        s.el('delete').disabled = s.el('reset').disabled = busy || !hasSession || ['running', 'preparing'].includes(status);
        s.studio.select.disabled = busy || BotWorkbench.state?.busy || !s.studio.overview.chats?.length;
    },

    clearInput() {
        const s = this.state;
        s.body.querySelector('#tlMessage').value = '';
        s.el('files').value = '';
        s.el('quote').value = '';
        s.el('quote-sender').value = '';
        s.pendingFiles = [];
        this.renderFileChips();
        this.status('');
    },

    async select(id) {
        const s = this.state;
        clearTimeout(this.timer);
        s.seq++;
        s.events = [];
        s.cursor = 0;
        s.lastRenderSig = '';
        s.session = id ? { ...s.sessions.find(x => x.id === id), id, status: 'loading', messages: [] } : null;
        s.el('kind').value = 'message';
        s.el('quote-row').hidden = true;
        this.clearInput();
        this.syncVariant();
        this.render(true);
        this.list();
        if (id) await this.poll(s, s.seq);
    },

    async poll(s, seq) {
        const id = s.session?.id;
        if (!id || seq !== s.seq || this.state !== s) return;
        clearTimeout(this.timer);
        try {
            const r = await API.get(`/api/assistant/test-lab/sessions/${id}?after=${s.cursor}`);
            if (this.state !== s || seq !== s.seq) return;
            s.session = r;
            s.events.push(...(r.events || []));
            s.events = s.events.slice(-2000);
            s.cursor = r.cursor;
            this.render(false);
            if (['preparing', 'running'].includes(r.status)) {
                this.timer = setTimeout(() => this.poll(s, seq), 1000);
            } else {
                await this.refreshList(s);
            }
        } catch (error) {
            if (this.state !== s || seq !== s.seq) return;
            if (error.status === 404) {
                await this.select(null);
                this.status('此测试会话已失效或被清理');
                await this.refreshList(s).catch(() => {});
                return;
            }
            this.status('同步会话状态失败：' + error.message);
            this.timer = setTimeout(() => this.poll(s, seq), 3000);
        }
    },

    async create(configuration) {
        const s = this.state;
        if (this.mutating() || !s.ready || !s.studio.chatId) return;
        const variant = configuration?.variant ?? s.el('variant').value;
        const request = configuration?.request ?? (variant === 'draft' ? AssistantStudio.draftRequest() : { chat_id: s.studio.chatId });
        if (!request) {
            this.syncVariant();
            return;
        }
        const capturedDraftKey = variant === 'draft' ? JSON.stringify(request) : '';
        s.creating = true;
        this.controls();
        this.status('正在建立沙箱测试会话…');
        try {
            const r = await API.post('/api/assistant/test-lab/sessions', { variant, request });
            if (this.state !== s) return;
            if (capturedDraftKey) s.sessionDraftKeys.set(r.id, capturedDraftKey);
            s.sessions.unshift(r);
            s.body.classList.remove('tl-show-list');
            s.el('list-toggle').setAttribute('aria-expanded', 'false');
            await this.select(r.id);
            if (s.studio.view === 'lab' && s.session?.id === r.id) s.body.querySelector('#tlMessage').focus();
        } catch (error) {
            if (this.state === s) {
                this.status('新建失败：' + error.message);
                StudioUI.notifyError('新建测试会话失败：' + error.message);
            }
        } finally {
            if (this.state === s) {
                s.creating = false;
                this.controls();
            }
        }
    },

    buildFilesNodes(files, id, preview = false) {
        const el = StudioUI.el;
        return (files || []).map(f => {
            const url = `/api/assistant/test-lab/sessions/${encodeURIComponent(id)}/files?path=${encodeURIComponent(f.path)}`;
            const isImage = preview && ['image/png', 'image/jpeg', 'image/webp', 'image/gif'].includes(f.mime_type);
            return el('a', { className: 'tl-file', download: '', href: url },
                isImage ? el('img', { className: 'tl-image', loading: 'lazy', alt: f.name, src: `${url}&preview=true` }) : null,
                StudioUI.icon('file-earmark'),
                el('span', { text: f.name }),
                el('small', { text: `${(f.bytes / 1024).toFixed(1)} KB` })
            );
        });
    },

    buildEventNodes(turn, openSet) {
        const el = StudioUI.el;
        const s = this.state;
        const filtered = s.events.filter(e => e.turn === turn && !['ready', 'turn_started', 'turn_completed', 'reply_completed'].includes(e.kind));
        return filtered.map(e => {
            const toolName = e.details?.tool || e.kind;
            const elapsed = e.details?.elapsed_ms != null ? `耗时 ${e.details.elapsed_ms} ms` : '';
            const statusText = e.kind === 'tool_completed' ? '已完成' : e.kind === 'tool_failed' ? '调用失败' : '';
            const summaryTitle = [toolName, statusText, elapsed].filter(Boolean).join(' · ');
            const key = 'e' + e.id;
            return el('details', { className: 'tl-detail', dataset: { detail: key }, open: openSet.has(key) },
                el('summary', { text: summaryTitle }),
                el('div', { className: 'tl-detail-body' },
                    e.details?.error
                        ? el('p', { className: 'tl-step-summary text-danger', text: `错误：${e.details.error}` })
                        : null,
                    el('pre', { text: JSON.stringify(e.details, null, 2) })
                )
            );
        });
    },

    render(force = false) {
        const el = StudioUI.el;
        const s = this.state;
        const r = s.session;
        const panel = s.el('transcript');
        const sig = r
            ? JSON.stringify([r.id, r.status, r.messages?.length || 0, r.cursor, r.error || '', r.actions?.length || 0, r.files?.length || 0, s.events.length])
            : 'empty:' + s.studio.chatId;

        s.el('heading').textContent = r?.chat_name || '对话测试';
        s.el('state').textContent = r ? `${this.version(r)} · ${this.label(r.status)}` : '';
        s.body.querySelector('.tl-menu').hidden = !r;

        if (!force && sig === s.lastRenderSig) {
            this.controls();
            return;
        }
        s.lastRenderSig = sig;

        const openSet = new Set([...panel.querySelectorAll('details[open]')].map(d => d.dataset.detail));
        const atBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 64;
        const detailBox = (key, title, ...bodyChildren) =>
            el('details', { className: 'tl-detail', dataset: { detail: String(key) }, open: openSet.has(String(key)) },
                el('summary', { text: title }),
                el('div', { className: 'tl-detail-body' }, ...bodyChildren)
            );

        const nodes = [];
        if (r) {
            const messages = r.messages || [];
            messages.forEach((m, index) => {
                if (m.role === 'notice') {
                    nodes.push(el('p', { className: 'tl-muted text-center', text: m.content }));
                    return;
                }
                const lastPart = messages[index + 1]?.turn !== m.turn;
                const actions = lastPart && m.role === 'assistant'
                    ? (r.actions || []).filter(a => a.turn === m.turn)
                    : [];
                const isUser = m.role === 'user';
                const stepNodes = isUser || !lastPart ? [] : this.buildEventNodes(m.turn, openSet);

                const msgChildren = [
                    el('div', { className: 'tl-message-head' },
                        el('span', { text: isUser ? (m.sender || '测试用户') : 'AI 助手' }),
                        m.kind === 'mention' ? el('span', { className: 'bw-pill bw-pill-neutral', text: '@机器人' }) : null
                    )
                ];
                if (m.kind === 'quote') {
                    msgChildren.push(el('blockquote', { text: `${m.quote_sender || '机器人'}：${m.quote}` }));
                }
                if (m.content) msgChildren.push(el('p', { text: m.content }));
                if (m.attachments?.length) {
                    msgChildren.push(el('small', { className: 'd-block', text: `附件：${m.attachments.join('、')}` }));
                }
                if (m.mentions?.length) {
                    msgChildren.push(el('small', { className: 'd-block', text: `@ ${m.mentions.join('、')}` }));
                }
                if (lastPart && !isUser) {
                    const events = s.events.filter(e => e.turn === m.turn);
                    const calls = events.filter(e => ['tool_completed', 'tool_failed', 'command_result'].includes(e.kind));
                    const tokens = events.find(e => e.kind === 'reply_completed')?.details?.tokens;
                    const facts = calls.map(e => {
                        const d = e.details || {};
                        return [d.tool, e.kind === 'tool_failed' && '失败', CapabilityCenter.metrics(d.metrics || {})].filter(Boolean).join(' · ');
                    });
                    msgChildren.push(detailBox('overview' + m.turn, '本轮概览 · ' + calls.length + ' 次工具调用',
                        el('p', {text: [r.model, tokens && tokens.toLocaleString() + ' tokens', '测试沙箱 · 未发送微信'].filter(Boolean).join(' · ')}),
                        ...facts.map(text => el('p', {className:'tl-step-summary', text}))));
                }
                if (stepNodes.length) {
                    msgChildren.push(detailBox(`turn${m.turn}`, `查看工具调用过程（${stepNodes.length} 步）`, ...stepNodes));
                }
                const fileNodes = this.buildFilesNodes(m.files, r.id, true);
                if (fileNodes.length) msgChildren.push(el('div', null, ...fileNodes));

                actions.forEach(a => {
                    const opLabel = ({ email: '模拟发送邮件（未真实发出）', business_write: '模拟数据写入（已拦截）', schedule: '模拟定时任务（测试用）' })[a.operation] || '模拟外部操作（已拦截）';
                    msgChildren.push(
                        detailBox(
                            `action${r.actions.indexOf(a)}`,
                            opLabel,
                            el('p', { className: 'tl-step-summary', text: a.target || '' }),
                            el('pre', { text: typeof a.content === 'string' ? a.content : JSON.stringify(a.content, null, 2) })
                        )
                    );
                });

                nodes.push(el('article', { className: `tl-message ${isUser ? 'user' : 'assistant'}` }, ...msgChildren));
            });

            if (!nodes.length) {
                const emptyText = {
                    loading: '正在读取测试会话…',
                    preparing: '正在初始化沙箱会话，请稍候…',
                    idle: '沙箱会话已就绪，请在下方输入测试消息开始多轮对话。',
                    failed: '会话初始化失败，请查看下方错误信息或尝试新建会话。',
                    cancelled: '会话已停止。',
                    running: '助手正在思考与调用工具…'
                };
                nodes.push(
                    el('div', { className: 'tl-empty' },
                        el('p', { className: 'tl-muted', text: emptyText[r.status] || '等待会话状态…' })
                    )
                );
            }

            if (['running', 'failed', 'cancelled'].includes(r.status)) {
                const last = messages.at(-1);
                if (last?.role === 'user') {
                    const liveSteps = this.buildEventNodes(last.turn, openSet);
                    if (liveSteps.length) nodes.push(...liveSteps);
                }
            }

            if (r.error) {
                nodes.push(el('div', { role: 'alert', className: 'tl-error', text: r.error }));
            }

            if (r.context && r.status !== 'preparing') {
                const accessLabel = ({ read_write: '可写', read_only: '只读', none: '关闭' })[r.workspace_access] || '按聊天配置';
                const summaryLine = `模型：${r.model || '默认'} · 文件权限：${accessLabel} · 生图：${r.image_mode?.startsWith('api') ? 'API' : '原生'} · 联网搜索：${r.online ? '开启' : '关闭'}`;
                const scopeNodes = (r.capabilities || []).map(c =>
                    el('p', { className: 'tl-step-summary' },
                        el('strong', { text: c.name }),
                        `（${c.mode}）：${c.detail}`
                    )
                );
                const infoChildren = [
                    el('p', { className: 'tl-step-summary', text: summaryLine }),
                    detailBox('scope', '沙箱隔离说明', ...(scopeNodes.length ? scopeNodes : [el('p', { className: 'tl-muted', text: '测试环境与正式微信消息完全隔离。' })])),
                    detailBox('context', '本次带入的聊天背景', el('pre', { text: r.context.history || '（无历史记录）' }))
                ];
                if (r.files?.length) {
                    infoChildren.push(detailBox('files', `会话生成的文件（${r.files.length}）`, ...this.buildFilesNodes(r.files, r.id, false)));
                }
                nodes.push(detailBox('info', '查看会话环境与背景详情', ...infoChildren));
            }
        } else {
            const chatName = s.studio.overview?.chats?.find(c => Number(c.id) === s.studio.chatId)?.chat_name;
            const scope = s.el('config-source');
            nodes.push(
                el('div', { className: 'tl-empty' },
                    el('div', { className: 'tl-empty-card' },
                        StudioUI.icon('chat-square-text'),
                        el('h4', { text: chatName ? `开始测试「${chatName}」` : '开始多轮对话测试' }),
                        el('p', {
                            text: chatName
                                ? '新建一个隔离测试会话，带入该聊天的真实历史背景进行连续多轮对话验证（不会发送到微信）。'
                                : '请先在顶部选择一个参考聊天，然后新建测试会话。'
                        }),
                        el('p', { dataset: { firstSource: '' }, text: scope.hidden ? '' : scope.textContent }),
                        el('button', {
                            type: 'button',
                            className: 'btn btn-sm btn-primary',
                            dataset: { first: '' },
                            disabled: !s.studio.chatId,
                            text: s.el('create').textContent,
                            onClick: () => this.create()
                        })
                    )
                )
            );
        }

        panel.replaceChildren(...nodes);
        if (atBottom) panel.scrollTop = panel.scrollHeight;
        this.controls();
    },

    async send() {
        const s = this.state;
        if (this.mutating() || s.session?.status !== 'idle') return;
        const text = s.body.querySelector('#tlMessage').value;
        const files = s.pendingFiles.slice();
        if (!text.trim() && !files.length) {
            this.status('请输入测试消息或添加附件');
            return;
        }
        if (files.length > 4 || files.some(f => f.size > 6 * 1024 * 1024)) {
            this.status('最多 4 个附件，单个不超过 6 MB');
            return;
        }
        const kind = s.el('kind').value;
        const quote = kind === 'quote' ? s.el('quote').value : '';
        if (kind === 'quote' && !quote.trim()) {
            this.status('请先填写被引用的消息内容');
            s.el('quote').focus();
            return;
        }
        const id = s.session.id;
        s.sending = true;
        clearTimeout(this.timer);
        s.seq++;
        this.controls();
        try {
            const uploads = await Promise.all(files.map(f => new Promise((resolve, reject) => {
                const reader = new FileReader();
                reader.onload = () => resolve({ name: f.name, data: String(reader.result).split(',')[1] });
                reader.onerror = reject;
                reader.readAsDataURL(f);
            })));
            const r = await API.post(`/api/assistant/test-lab/sessions/${id}/messages`, {
                content: text,
                kind,
                quote,
                quote_sender: kind === 'quote' ? s.el('quote-sender').value : '',
                sender: s.el('sender').value || '测试用户',
                files: uploads
            });
            if (this.state !== s) return;
            s.session = r;
            this.clearInput();
            this.render(true);
            await this.poll(s, s.seq);
        } catch (error) {
            if (this.state === s) {
                this.status('发送失败：' + error.message);
                StudioUI.notifyError('发送测试消息失败：' + error.message);
            }
        } finally {
            if (this.state === s) {
                s.sending = false;
                this.controls();
            }
        }
    },

    async stop() {
        const s = this.state;
        const id = s.session?.id;
        if (!id) return;
        try {
            await API.post(`/api/assistant/test-lab/sessions/${id}/stop`, {});
            if (this.state === s && s.session?.id === id) this.status('已请求停止生成');
        } catch (error) {
            if (this.state === s && s.session?.id === id) this.status('停止失败：' + error.message);
        }
    },

    async remove(action) {
        const s = this.state;
        const id = s.session?.id;
        if (!id || this.mutating()) return;
        s.body.querySelector('.tl-menu').open = false;
        const confirmed = await StudioUI.confirm(
            action === 'reset'
                ? '将清空当前测试会话的对话记录并重新初始化。确定继续吗？'
                : '将永久删除此测试会话及其生成的临时文件，此操作无法撤销。确定继续吗？',
            {
                title: action === 'reset' ? '重置测试会话' : '删除测试会话',
                confirmText: action === 'reset' ? '重置会话' : '删除会话',
                variant: 'danger'
            }
        );
        if (!confirmed || this.state !== s) return;
        s.removing = true;
        this.controls();
        try {
            const url = '/api/assistant/test-lab/sessions/' + id;
            const next = action === 'reset' ? await API.post(url + '/reset', {}) : await API.delete(url);
            if (this.state !== s) return;
            if (action === 'delete') s.sessionDraftKeys.delete(id);
            await this.refreshList(s);
            if (this.state === s) {
                await this.select(action === 'reset' ? next.id : s.sessions.find(x => Number(x.chat_id) === s.studio.chatId)?.id);
            }
        } catch (error) {
            if (this.state === s) {
                this.status('操作失败：' + error.message);
                StudioUI.notifyError('操作失败：' + error.message);
            }
        } finally {
            if (this.state === s) {
                s.removing = false;
                this.controls();
            }
        }
    }
};
