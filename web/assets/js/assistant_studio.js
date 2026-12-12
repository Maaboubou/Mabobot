// Assistant Studio shell, shared DOM builder and inline quick check.
const StudioUI = {
    el(tag, attrs = null, ...children) {
        const node = document.createElement(tag);
        if (attrs) {
            for (const [key, value] of Object.entries(attrs)) {
                if (value === undefined || value === null || value === false) continue;
                if (key === 'className') node.className = value;
                else if (key === 'text') node.textContent = String(value);
                else if (key === 'dataset') {
                    for (const [dk, dv] of Object.entries(value)) {
                        if (dv !== undefined && dv !== null) node.dataset[dk] = String(dv);
                    }
                } else if (key.startsWith('on') && typeof value === 'function') {
                    node.addEventListener(key.slice(2).toLowerCase(), value);
                } else if (key in node && ['value', 'checked', 'disabled', 'hidden', 'readOnly', 'required', 'open', 'multiple', 'selected', 'tabIndex'].includes(key)) {
                    node[key] = value;
                } else {
                    node.setAttribute(key, value === true ? '' : String(value));
                }
            }
        }
        for (const child of children.flat(Infinity)) {
            if (child === undefined || child === null || child === false) continue;
            node.append(child instanceof Node ? child : document.createTextNode(String(child)));
        }
        return node;
    },
    icon(name, extra = '') {
        return this.el('i', { className: `bi bi-${name}${extra ? ' ' + extra : ''}`, 'aria-hidden': 'true' });
    },
    formatNumber(value) {
        const num = Number(value);
        if (!Number.isFinite(num)) return '—';
        if (typeof UI !== 'undefined' && typeof UI.formatNumber === 'function') return UI.formatNumber(num);
        return num.toLocaleString('zh-CN');
    },
    formatDateTime(epochSeconds) {
        if (!epochSeconds) return '—';
        const date = new Date(epochSeconds * 1000);
        if (typeof UI !== 'undefined' && typeof UI.formatDateTime === 'function') return UI.formatDateTime(date.toISOString());
        return date.toLocaleString('zh-CN', { hour12: false });
    },
    formatTime(epochSeconds) {
        if (!epochSeconds) return '';
        const date = new Date(epochSeconds * 1000);
        if (typeof UI !== 'undefined' && typeof UI.formatTimeOfDay === 'function') return UI.formatTimeOfDay(date.toISOString());
        return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false });
    },
    async confirm(message, options = {}) {
        if (typeof UI !== 'undefined' && typeof UI.confirm === 'function') {
            const promise = UI.confirm(message, options);
            requestAnimationFrame(() => {
                const backdrops = document.querySelectorAll('.modal-backdrop');
                if (backdrops.length > 1) backdrops[backdrops.length - 1].style.zIndex = '1080';
            });
            return promise;
        }
        return false;
    },
    notifySuccess(message) {
        if (typeof UI !== 'undefined' && typeof UI.showSuccess === 'function') UI.showSuccess(message);
    },
    notifyError(message) {
        if (typeof UI !== 'undefined' && typeof UI.showError === 'function') UI.showError(message);
    }
};

const AssistantStudio = {
    async open(options = {}) {
        if (this.state) return this.show(options.view || 'edit');
        const el = StudioUI.el;
        const editTab = el('button', { type: 'button', dataset: { view: 'edit' }, 'aria-pressed': 'false' },
            StudioUI.icon('sliders2'), '指令与行为');
        const labTab = el('button', { type: 'button', dataset: { view: 'lab' }, 'aria-pressed': 'false' },
            StudioUI.icon('chat-dots'), '对话测试');
        const select = el('select', {
            className: 'form-select form-select-sm',
            'aria-label': '参考聊天',
            dataset: { studioChat: '' },
            disabled: true
        });
        const closeBtn = el('button', {
            type: 'button',
            className: 'btn-close',
            'data-bs-dismiss': 'modal',
            'aria-label': '关闭工作区'
        });
        const header = el('header', { className: 'studio-header' },
            el('div', { className: 'studio-title-group' },
                el('h2', { id: 'studioTitle', text: '指令与测试' }),
                el('nav', { className: 'studio-tabs', 'aria-label': '工作区视图' }, editTab, labTab)
            ),
            el('label', { className: 'studio-chat-picker' },
                el('span', { className: 'studio-chat-picker-label', text: '参考聊天' }),
                select
            ),
            closeBtn
        );
        const editSection = el('section', { id: 'botWorkbench', className: 'modal-body bw-body', 'aria-label': '指令与行为', hidden: true });
        const labSection = el('section', { id: 'chatTestLab', className: 'modal-body tl-body tl-shell', 'aria-label': '对话测试', hidden: true });
        const loading = el('div', { className: 'bw-loading', role: 'status', dataset: { loading: '' } },
            el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
            '正在读取聊天与配置…'
        );
        const modal = el('div', {
            id: 'assistantStudio',
            className: 'modal fade',
            tabIndex: -1,
            'aria-labelledby': 'studioTitle'
        },
            el('div', { className: 'modal-dialog modal-fullscreen' },
                el('div', { className: 'modal-content bw-shell studio-shell' },
                    header, editSection, labSection, loading
                )
            )
        );
        document.body.append(modal);

        const s = this.state = {
            modal, options, opener: document.activeElement,
            chatId: 0, view: options.view || 'edit', select, forceClose: false, confirmingClose: false
        };
        const instance = bootstrap.Modal.getOrCreateInstance(modal);
        const warn = event => { if (BotWorkbench.dirty()) event.preventDefault(); };
        window.addEventListener('beforeunload', warn);

        modal.addEventListener('hide.bs.modal', event => {
            if (s.forceClose) return;
            if (BotWorkbench.state?.busy || ChatTestLab.mutating()) {
                event.preventDefault();
                return;
            }
            if (BotWorkbench.dirty()) {
                event.preventDefault();
                if (s.confirmingClose) return;
                s.confirmingClose = true;
                const labels = BotWorkbench.dirtyLabels ? BotWorkbench.dirtyLabels() : [];
                const detail = labels.length
                    ? `以下 ${labels.length} 项有未保存的修改：\n· ${labels.join('\n· ')}\n\n关闭后未保存的草稿将会丢失，确定继续吗？`
                    : '有尚未保存的修改。关闭后未保存的草稿将会丢失，确定继续吗？';
                StudioUI.confirm(detail, {
                    title: '放弃未保存的修改？',
                    confirmText: '放弃并关闭',
                    cancelText: '继续编辑',
                    variant: 'danger'
                }).then(confirmed => {
                    s.confirmingClose = false;
                    if (confirmed && this.state === s) {
                        s.forceClose = true;
                        instance.hide();
                    }
                });
            }
        });

        modal.addEventListener('hidden.bs.modal', () => {
            window.removeEventListener('beforeunload', warn);
            clearTimeout(ChatTestLab.timer);
            ChatTestLab.state = null;
            BotWorkbench.state = null;
            this.state = null;
            instance.dispose();
            modal.remove();
            if (s.opener?.isConnected) s.opener.focus();
        }, { once: true });

        editTab.onclick = () => this.show('edit');
        labTab.onclick = () => this.show('lab');
        instance.show();

        const load = async () => {
            loading.replaceChildren(
                el('span', { className: 'spinner-border spinner-border-sm', 'aria-hidden': 'true' }),
                '正在读取聊天与配置…'
            );
            try {
                const overview = await API.assistant.getOverview();
                if (this.state !== s) return;
                const chats = overview.chats || [];
                const bound = options.kind && chats.find(c => c[options.kind]?.id === options.id);
                s.chatId = Number(options.chatId || bound?.id || chats[0]?.id || 0);
                s.overview = overview;
                select.replaceChildren();
                if (chats.length) {
                    chats.forEach(c => select.append(el('option', { value: String(Number(c.id)), text: c.chat_name })));
                } else {
                    select.append(el('option', { value: '0', text: '暂无已配置聊天' }));
                }
                select.value = String(s.chatId);
                select.disabled = !chats.length;
                select.onchange = () => this.setChat(Number(select.value));
                loading.hidden = true;
                await this.show(s.view);
            } catch (error) {
                if (this.state !== s) return;
                const retryBtn = el('button', {
                    type: 'button',
                    className: 'btn btn-sm btn-outline-secondary',
                    text: '重新加载',
                    onClick: load
                });
                loading.replaceChildren(
                    el('span', { text: `加载失败：${error.message}` }),
                    retryBtn
                );
            }
        };
        await load();
    },

    setChat(id) {
        const s = this.state;
        if (!s || id === s.chatId) return;
        s.chatId = id;
        s.select.value = String(id);
        if (BotWorkbench.state?.body) BotWorkbench.changeChat(id);
        if (ChatTestLab.state?.ready) ChatTestLab.changeChat();
    },

    async show(view) {
        const s = this.state;
        if (!s) return;
        s.view = view;
        if (!s.overview) return;
        const edit = s.modal.querySelector('#botWorkbench');
        const lab = s.modal.querySelector('#chatTestLab');
        edit.hidden = view !== 'edit';
        lab.hidden = view !== 'lab';
        s.modal.querySelectorAll('[data-view]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.view === view)));
        if (view === 'edit' && !BotWorkbench.state) await BotWorkbench.mount(edit, s);
        if (view === 'lab') {
            if (!ChatTestLab.state) await ChatTestLab.mount(lab, s);
            else if (ChatTestLab.state.ready) ChatTestLab.syncVariant();
        }
    },

    draftRequest() {
        const s = this.state;
        if (!s) return null;
        if (BotWorkbench.state?.body) {
            const req = BotWorkbench.request(true, 'reply');
            if (BotWorkbench.hasReplyDraft()) return req;
        }
        return Number(s.options.request?.chat_id) === s.chatId ? s.options.request : null;
    },

    draftSummary() {
        const s = this.state;
        if (!s) return [];
        if (BotWorkbench.state?.body && BotWorkbench.hasReplyDraft()) {
            return BotWorkbench.replyDraftLabels();
        }
        if (Number(s.options.request?.chat_id) === s.chatId) {
            return [s.options.roleLabel ? '角色 · ' + s.options.roleLabel : '未保存草稿'];
        }
        return [];
    },

    async startTest() {
        const s = this.state;
        if (!s) return;
        const chatId = s.chatId;
        const draft = this.draftRequest();
        await this.show('lab');
        if (this.state !== s || s.chatId !== chatId || s.view !== 'lab' || !ChatTestLab.state?.ready) return;
        await ChatTestLab.create({
            variant: draft ? 'draft' : 'saved',
            request: draft || { chat_id: chatId }
        });
    }
};

// Shared by the behavior workbench and the role/judge edit modals.
const BehaviorCheck = {
    mount(host, context) {
        const el = StudioUI.el;
        const titleEl = el('h3', { dataset: { checkTitle: '' } });
        const contextEl = el('div', { className: 'studio-check-context', dataset: { checkContext: '' } });
        const blockEl = el('div', { className: 'studio-check-block', dataset: { checkBlock: '' }, hidden: true });
        const messageEl = el('textarea', {
            className: 'form-control',
            rows: '2',
            maxLength: '20000',
            placeholder: '输入一句模拟用户发来的消息，例如：周末一起打游戏吗？',
            dataset: { checkMessage: '' }
        });

        const versionSelect = el('select', { className: 'form-select form-select-sm', dataset: { version: '' } },
            el('option', { value: 'draft', text: '当前草稿' }),
            el('option', { value: 'saved', text: '已保存版本' })
        );
        const timingFields = [
            ['message_count', '模拟新增消息数', 5],
            ['elapsed_minutes', '距上次回复（分）', 10],
            ['cooldown_message_count', '冷却后新增消息', 5],
            ['cooldown_elapsed_minutes', '已冷却时长（分）', 10]
        ];
        const timingGrid = el('div', { className: 'studio-timing' },
            timingFields.map(([key, label, value]) =>
                el('label', null,
                    label,
                    el('input', {
                        type: 'number',
                        className: 'form-control form-control-sm',
                        dataset: { time: key },
                        min: '0',
                        max: '100000',
                        value: String(value)
                    })
                )
            )
        );
        const cooldownCheck = el('input', { type: 'checkbox', className: 'form-check-input', dataset: { cooldown: '' } });
        const ignoreCheck = el('input', { type: 'checkbox', className: 'form-check-input', dataset: { ignore: '' } });
        const judgeOptionsEl = el('div', { className: 'studio-check-options', dataset: { judgeOptions: '' }, hidden: true },
            el('label', null, '测试版本', versionSelect),
            el('details', null,
                el('summary', { text: '调整模拟触发条件' }),
                timingGrid,
                el('div', { className: 'studio-check-checks' },
                    el('label', null, cooldownCheck, '模拟当前处于冷却期'),
                    el('label', null, ignoreCheck, '忽略条数与间隔，仅测试语义判断')
                )
            )
        );

        const inputWrap = el('div', { dataset: { checkInput: '' } },
            el('label', { className: 'd-block mb-2' },
                el('span', { className: 'visually-hidden', text: '测试消息' }),
                messageEl
            ),
            judgeOptionsEl
        );

        const runBtn = el('button', {
            type: 'button',
            className: 'btn btn-outline-primary btn-sm w-100',
            dataset: { checkRun: '' }
        });
        const noteEl = el('small', { className: 'studio-check-note', dataset: { checkNote: '' } });
        const stateEl = el('p', { role: 'status', dataset: { checkState: '' } });
        const resultEl = el('div', { className: 'studio-check-results', dataset: { checkResult: '' } });

        const root = el('section', { className: 'studio-check' },
            el('div', { className: 'studio-check-heading' }, titleEl),
            contextEl,
            blockEl,
            inputWrap,
            el('div', { className: 'studio-check-action-row' }, runBtn, noteEl),
            stateEl,
            resultEl
        );
        host.replaceChildren(root);

        const results = new Map();
        const pending = new Set();
        const messages = new Map();
        let chatId;

        const current = () => {
            const c = context();
            if (chatId !== c.request.chat_id) {
                if (chatId !== undefined) messages.set(chatId, messageEl.value);
                chatId = c.request.chat_id;
                messageEl.value = messages.get(chatId) || '';
            }
            const body = { ...c.request, content: messageEl.value };
            if (c.mode === 'decision') {
                if (versionSelect.value === 'saved') {
                    for (const field of ['rule_draft', 'draft', 'chat_base_mode', 'chat_base_content', 'global_base_mode', 'global_base_content', 'profile_base_draft']) {
                        delete body[field];
                    }
                }
                body.ignore_timing = ignoreCheck.checked;
                body.in_cooldown = cooldownCheck.checked;
                host.querySelectorAll('[data-time]').forEach(e => { body[e.dataset.time] = Number(e.value); });
            }
            const key = JSON.stringify([body.chat_id, c.item, c.mode]);
            return { c, body, key, signature: JSON.stringify([body, c.revision]) };
        };

        const renderBlockNotice = c => {
            if (!c.block) {
                blockEl.hidden = true;
                blockEl.replaceChildren();
                return;
            }
            blockEl.hidden = false;
            const nodes = [el('div', { text: c.block })];
            if (c.suggestedChats?.length && typeof c.onSwitchChat === 'function') {
                const buttons = c.suggestedChats.slice(0, 4).map(ch =>
                    el('button', {
                        type: 'button',
                        className: 'btn btn-sm btn-surface',
                        text: `切换到「${ch.chat_name}」`,
                        onClick: () => c.onSwitchChat(Number(ch.id))
                    })
                );
                nodes.push(el('div', { className: 'studio-check-switch-list' }, buttons));
            }
            blockEl.replaceChildren(...nodes);
        };

        const renderResultNode = record => {
            if (!record) {
                resultEl.replaceChildren();
                return;
            }
            if (record.error) {
                resultEl.replaceChildren(
                    el('div', { className: 'tl-error', role: 'alert', text: `测试失败：${record.error}` })
                );
                return;
            }
            const nodes = [
                el('div', { className: 'studio-check-caption', text: record.caption })
            ];
            if (record.kind === 'decision') {
                const r = record.data;
                const badgeClass = r.result.state === 'skipped'
                    ? 'is-skip'
                    : r.result.should_reply ? 'is-yes' : 'is-no';
                const answer = r.result.state === 'skipped'
                    ? '未满足触发条件，已跳过模型判断'
                    : r.result.should_reply ? '建议接话' : '建议保持安静';
                const timingText = `触发条件：${r.timing_met ? '已满足' : '未满足'}${record.ignoreTiming ? '（本次测试已忽略条件）' : ''}`;
                nodes.push(
                    el('article', { className: 'studio-check-card' },
                        el('span', { className: `studio-check-decision-badge ${badgeClass}`, text: answer }),
                        el('div', { className: 'studio-check-context mb-1', text: timingText }),
                        el('p', { text: r.result.reason || '模型未返回详细理由。' })
                    )
                );
            } else {
                const r = record.data;
                for (const variant of ['saved', 'draft']) {
                    const part = r[variant] || {};
                    const isDraft = variant === 'draft';
                    const elapsed = part.elapsed_seconds != null ? `${part.elapsed_seconds} 秒` : '';
                    nodes.push(
                        el('article', { className: `studio-check-card${isDraft ? ' is-draft' : ''}` },
                            el('div', { className: 'studio-check-card-head' },
                                el('strong', { text: isDraft ? '当前草稿' : '已保存版本' }),
                                elapsed ? el('span', { text: elapsed }) : null
                            ),
                            el('p', { text: part.text || part.error || '（空回复）' })
                        )
                    );
                }
                if (r.same_configuration) {
                    nodes.push(el('small', { className: 'studio-check-note', text: '提示：当前草稿与已保存版本完全一致。' }));
                }
                if (r.context?.history) {
                    nodes.push(
                        el('details', { className: 'tl-detail' },
                            el('summary', { text: '查看本次带入的聊天背景' }),
                            el('div', { className: 'tl-detail-body' },
                                el('pre', { text: r.context.history })
                            )
                        )
                    );
                }
            }
            resultEl.replaceChildren(...nodes);
        };

        function refresh() {
            const { c, key, signature } = current();
            const preview = c.mode === 'preview';
            titleEl.textContent = { preview: '快速预览', compare: '单轮回复对比', decision: '接话条件试测' }[c.mode] || '快速测试';
            contextEl.textContent = c.label || '';
            contextEl.hidden = !c.label;
            renderBlockNotice(c);
            inputWrap.hidden = preview;
            judgeOptionsEl.hidden = c.mode !== 'decision';
            runBtn.textContent = pending.has(key)
                ? '正在测试…'
                : { preview: '查看完整发送指令', compare: '对比「已保存」与「草稿」回复', decision: '模拟接话判断' }[c.mode];
            runBtn.disabled = pending.has(key) || !!c.block;
            noteEl.textContent = c.block
                ? ''
                : {
                    preview: '仅本地组装，不调用模型',
                    compare: '带入该聊天近期记录，分别用两版配置生成回复（调用 2 次模型，不发微信）',
                    decision: '按设定的消息条数与间隔模拟判断（不发微信）'
                }[c.mode];

            const record = results.get(key);
            const stale = record && record.signature !== signature;
            stateEl.textContent = stale ? '配置或测试消息已变更，可重新测试以刷新结果' : '';
            stateEl.classList.toggle('studio-check-state-warn', !!stale);
            if (resultEl._record !== record) {
                renderResultNode(record);
                resultEl._record = record;
            }
        }

        runBtn.onclick = async () => {
            const { c, body, key, signature } = current();
            if (c.block || pending.has(key)) return;
            if (c.mode === 'preview') return c.preview?.();
            if (!body.content.trim()) {
                messageEl.focus();
                stateEl.textContent = '请先输入一条测试消息';
                return;
            }
            if (c.mode === 'decision' && [...host.querySelectorAll('[data-time]')].some(e => !e.reportValidity())) return;
            pending.add(key);
            refresh();
            try {
                const data = await API.post('/api/assistant/prompts/' + (c.mode === 'decision' ? 'trial' : 'compare-replies'), body);
                const variantLabel = c.mode === 'decision' ? (body.draft ? '当前草稿' : '已保存版本') : '已保存 vs 草稿';
                results.set(key, {
                    signature,
                    kind: c.mode,
                    data,
                    ignoreTiming: !!body.ignore_timing,
                    caption: [c.label, variantLabel].filter(Boolean).join(' · ')
                });
            } catch (error) {
                results.set(key, { signature, error: error.message });
            } finally {
                pending.delete(key);
                if (host.isConnected) refresh();
            }
        };

        host.addEventListener('input', refresh);
        refresh();
        return refresh;
    }
};
