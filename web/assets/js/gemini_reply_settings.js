/** Global Gemini final-reply settings (AI Center), modal redirect, and per-chat overrides. */
class GeminiReplySettings {
    static endpoint = '/api/codex/profiles/wechat-final-author';
    static modelIdPattern = /^gemini-[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/;
    static groundingPattern = /^gemini-[34](?:[.-]|$)/;
    static thinkingLabels = {
        auto: '使用模型默认值',
        minimal: '极低',
        low: '低',
        medium: '中',
        high: '高',
        xhigh: '极高'
    };
    static defaultChatPolicy = {
        mode: 'inherit',
        provider: null,
        api_source: null,
        profile: null,
        api_model: null,
        api_thinking_level: null,
        api_grounding: null
    };
    static center = null;

    static elNode(tag, attrs = {}, children = []) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(attrs)) {
            if (value === undefined || value === null || value === false) continue;
            if (key === 'className') node.className = value;
            else if (key === 'textContent') node.textContent = value;
            else if (key === 'dataset') Object.assign(node.dataset, value);
            else if (key in node && key !== 'list') node[key] = value;
            else node.setAttribute(key, String(value));
        }
        for (const child of children) {
            if (child !== null && child !== undefined && child !== false) {
                node.append(child);
            }
        }
        return node;
    }

    static filterProfiles(profiles, provider) {
        const filtered = (profiles || []).filter(profile => profile.model?.startsWith('gemini-') && (
            provider === 'api'
                ? profile.api_provider === 'gemini' && profile.available
                : profile.engine === 'antigravity'
                    && profile.authentication?.status === 'last_check_connected'
                    && !profile.deployment_draining
                    && !profile.installation_dispatch_blocked
        ));
        if (provider === 'agy') {
            filtered.push({ name: '@installed', label: '本机 CLI 登录', model: 'gemini-3.8-flash' });
        }
        return filtered;
    }

    static normalizeChatPolicy(raw) {
        const src = raw && typeof raw === 'object' ? raw : {};
        const cleanStr = value => {
            if (value === null || value === undefined) return null;
            const trimmed = String(value).trim();
            return trimmed ? trimmed : null;
        };
        return {
            mode: ['inherit', 'enabled', 'disabled'].includes(src.mode) ? src.mode : 'inherit',
            provider: ['agy', 'api'].includes(src.provider) ? src.provider : null,
            api_source: ['profile', 'keys'].includes(src.api_source) ? src.api_source : null,
            profile: cleanStr(src.profile),
            api_model: cleanStr(src.api_model),
            api_thinking_level: ['auto', 'minimal', 'low', 'medium', 'high', 'xhigh'].includes(src.api_thinking_level)
                ? src.api_thinking_level : null,
            api_grounding: typeof src.api_grounding === 'boolean' ? src.api_grounding : null
        };
    }

    static hasChatOverrides(policy) {
        if (!policy) return false;
        return ['provider', 'api_source', 'profile', 'api_model', 'api_thinking_level', 'api_grounding']
            .some(key => policy[key] !== null && policy[key] !== undefined);
    }

    static isCustomChatPolicy(policy) {
        return Boolean(policy && (policy.mode !== 'inherit' || this.hasChatOverrides(policy)));
    }

    constructor(container) {
        this.container = container;
        this.dragKeyIndex = null;
        const template = document.getElementById('geminiReplyTemplate');
        this.section = template.content.firstElementChild.cloneNode(true);
        container.replaceChildren(this.section);

        this.el('Enabled').addEventListener('change', event => this.edit({ enabled: event.target.checked }));
        this.el('Provider').addEventListener('change', event => this.edit({ provider: event.target.value, profile: '' }));
        this.el('ApiSource').addEventListener('change', event => this.edit({ api_source: event.target.value }));
        this.section.querySelectorAll('[data-api-source]').forEach(btn => {
            btn.addEventListener('click', () => this.edit({ api_source: btn.dataset.apiSource }));
        });
        this.el('ApiModel').addEventListener('input', event => {
            this.draft.api_model = event.target.value;
            this.renderApiOptions();
            this.syncActionButtons();
        });
        this.el('Thinking').addEventListener('change', event => {
            this.draft.api_thinking_level = event.target.value;
            this.syncActionButtons();
        });
        this.el('Grounding').addEventListener('change', event => {
            this.draft.api_grounding = event.target.checked;
            this.syncActionButtons();
        });
        this.el('AddKey').addEventListener('click', () => {
            this.draft.api_keys.push({ key: '', free: false });
            this.renderKeys();
            this.syncActionButtons();
            this.el('KeyList').lastElementChild?.querySelector('input')?.focus();
        });
        this.el('Profile').addEventListener('change', event => this.edit({ profile: event.target.value }));
        this.el('Retry').addEventListener('click', () => (this.draft ? this.loadProfiles() : this.load()));
        this.el('Manage').addEventListener('click', () => {
            document.getElementById('codexProfilesTitle')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
        this.el('Reset').addEventListener('click', () => this.reset());
        this.el('Save').addEventListener('click', () => this.save());
    }

    el(id) {
        return this.section.querySelector('#geminiReply' + id);
    }

    async load() {
        if (this.loading) return this.loading;
        this.render('正在读取设置…');
        this.updateHeaderSummary('正在读取…');
        this.loading = (async () => {
            try {
                this.saved = await API.get(GeminiReplySettings.endpoint);
                this.resetDraft();
                this.render();
                this.updateHeaderSummary();
                if (!this.usesDirectKeys() && !this.profiles) {
                    await this.loadProfiles();
                }
            } catch (error) {
                this.render('设置加载失败。' + error.message, true);
                this.updateHeaderSummary('读取失败');
            } finally {
                this.loading = null;
            }
        })();
        return this.loading;
    }

    async loadProfiles() {
        if (this.loadingProfiles) return;
        this.loadingProfiles = true;
        this.render('正在读取 Profile…');
        try {
            this.profiles = (await API.aiProfiles.list()).profiles || [];
            this.profileError = '';
            this.selectDefaultProfile();
        } catch (error) {
            this.profileError = 'Profile 加载失败。' + error.message;
        } finally {
            this.loadingProfiles = false;
            this.render();
        }
    }

    syncProfiles(profiles) {
        this.profiles = Array.isArray(profiles) ? profiles : [];
        this.profileError = '';
        if (this.draft) {
            this.selectDefaultProfile();
            this.render();
        }
    }

    choices() {
        return GeminiReplySettings.filterProfiles(this.profiles, this.draft?.provider || 'api');
    }

    usesDirectKeys() {
        return this.draft?.provider === 'api' && this.draft.api_source === 'keys';
    }

    resetDraft() {
        const { api_thinking_levels, ...saved } = this.saved;
        this.thinkingLevels = api_thinking_levels || {};
        this.saved = {
            api_source: 'profile',
            api_model: 'gemini-3.8-flash',
            api_thinking_level: 'auto',
            api_grounding: true,
            api_keys: [],
            key_revision: '',
            agy_enabled: false,
            chat_override_count: 0,
            ...saved
        };
        this.draft = { ...this.saved, api_keys: this.saved.api_keys.map(entry => ({ ...entry })) };
        if (!this.saved.agy_enabled && !this.saved.enabled && this.draft.provider === 'agy') {
            this.draft.provider = 'api';
        }
        this.renderKeys();
    }

    reset() {
        if (!this.saved || this.saving) return;
        this.resetDraft();
        this.render();
    }

    selectDefaultProfile() {
        if (!this.usesDirectKeys() && this.draft?.enabled && !this.draft.profile && this.dirty()) {
            this.draft.profile = this.choices()[0]?.name || '';
        }
    }

    edit(update) {
        this.draft = { ...this.draft, ...update };
        this.selectDefaultProfile();
        this.render();
        if (!this.usesDirectKeys() && !this.profiles) this.loadProfiles();
    }

    keyPayload() {
        return this.draft.api_keys.flatMap(entry => {
            if (entry.id) return [{ id: entry.id, free: Boolean(entry.free) }];
            const key = entry.key.trim();
            return key ? [{ key, free: Boolean(entry.free) }] : [];
        });
    }

    keysChanged() {
        return JSON.stringify(this.keyPayload()) !== JSON.stringify(
            this.saved.api_keys.map(entry => ({ id: entry.id, free: Boolean(entry.free) }))
        );
    }

    dirty() {
        return Boolean(this.draft && (this.keysChanged() ||
            ['enabled', 'provider', 'profile', 'api_source', 'api_model', 'api_thinking_level', 'api_grounding']
                .some(key => this.draft[key] !== this.saved[key])));
    }

    updateHeaderSummary(overrideText = '') {
        const el = document.getElementById('codexGeminiReplySummary');
        if (!el) return;
        if (overrideText) {
            el.textContent = overrideText;
            return;
        }
        const saved = this.saved;
        if (!saved) {
            el.textContent = '尚未加载';
            return;
        }
        const parts = [saved.enabled ? '默认已开启' : '默认未开启'];
        if (saved.provider === 'api' && saved.api_source === 'keys') {
            parts.push(`共享 Key 池（${saved.api_keys.length} 个）· ${saved.api_model}`);
        } else {
            const label = saved.provider === 'agy' ? 'Antigravity CLI' : 'Gemini API';
            const profileName = saved.profile === '@installed' ? '本机 CLI 登录' : (saved.profile || '未选 Profile');
            parts.push(`${label} · ${profileName}`);
        }
        if (Number(saved.chat_override_count || 0) > 0) {
            parts.push(`${saved.chat_override_count} 个聊天已自定义`);
        }
        const dot = document.createElement('span');
        dot.className = `gemini-summary-dot ${saved.enabled ? 'is-on' : 'is-off'}`;
        dot.setAttribute('aria-hidden', 'true');
        el.replaceChildren(dot, document.createTextNode(parts.join(' · ')));
    }

    renderChatOverridesNote() {
        const note = this.el('ChatOverrides');
        if (!note) return;
        const count = Number(this.saved?.chat_override_count || 0);
        note.replaceChildren();
        if (!count) {
            note.hidden = true;
            return;
        }
        note.hidden = false;
        const text = document.createTextNode(`已有 ${count} 个聊天单独覆盖设置 · `);
        const link = GeminiReplySettings.elNode('button', {
            type: 'button',
            className: 'btn btn-link btn-sm p-0 align-baseline',
            textContent: '在聊天管理中查看'
        });
        link.addEventListener('click', () => window.UI?.switchTab('users'));
        note.append(text, link);
    }

    syncActionButtons() {
        const saveBtn = this.el('Save');
        const resetBtn = this.el('Reset');
        const dirty = this.dirty();
        if (saveBtn) {
            saveBtn.disabled = !dirty || Boolean(this.saving);
            saveBtn.textContent = this.saving ? '正在保存…' : '保存并生效';
        }
        if (resetBtn) {
            resetBtn.hidden = !dirty || Boolean(this.saving);
            resetBtn.disabled = Boolean(this.saving);
        }
    }

    moveKey(fromIndex, toIndex, focusHandle = false) {
        const entries = this.draft?.api_keys;
        if (!Array.isArray(entries)) return;
        if (fromIndex < 0 || fromIndex >= entries.length || toIndex < 0 || toIndex >= entries.length || fromIndex === toIndex) return;
        const [moved] = entries.splice(fromIndex, 1);
        entries.splice(toIndex, 0, moved);
        this.renderKeys();
        this.syncActionButtons();
        if (focusHandle) {
            this.el('KeyList')?.children[toIndex]?.querySelector('.gemini-reply-key-handle')?.focus();
        }
    }

    renderKeys() {
        const entries = this.draft.api_keys;
        const countEl = this.el('KeyCount');
        if (countEl) {
            countEl.textContent = entries.length ? `（${entries.length}）` : '';
        }
        const list = this.el('KeyList');
        const clearDropClasses = () => {
            list.querySelectorAll('.gemini-reply-key-row').forEach(item => {
                item.classList.remove('is-dragging', 'is-drop-before', 'is-drop-after');
            });
        };
        const clearDropTargets = () => {
            list.querySelectorAll('.gemini-reply-key-row').forEach(item => {
                item.classList.remove('is-drop-before', 'is-drop-after');
            });
        };
        list.replaceChildren();
        const canReorder = entries.length > 1;
        entries.forEach((entry, index) => {
            const row = document.createElement('li');
            row.className = canReorder ? 'gemini-reply-key-row is-draggable' : 'gemini-reply-key-row';
            row.draggable = canReorder;

            const handle = document.createElement('button');
            handle.type = 'button';
            handle.className = 'gemini-reply-key-handle';
            handle.disabled = !canReorder;
            handle.ariaLabel = `拖动或用上下方向键调整第 ${index + 1} 个 API Key 顺序`;
            handle.title = canReorder ? '拖动调整顺序' : '仅 1 个 Key';
            const handleIcon = document.createElement('i');
            handleIcon.className = 'bi bi-grip-vertical';
            handleIcon.ariaHidden = 'true';
            handle.append(handleIcon);
            handle.addEventListener('keydown', event => {
                if (event.key === 'ArrowUp' && index > 0) {
                    event.preventDefault();
                    this.moveKey(index, index - 1, true);
                } else if (event.key === 'ArrowDown' && index < entries.length - 1) {
                    event.preventDefault();
                    this.moveKey(index, index + 1, true);
                }
            });

            row.addEventListener('dragstart', event => {
                if (!canReorder || event.target.closest('input, label, .gemini-reply-key-remove')) {
                    event.preventDefault();
                    return;
                }
                this.dragKeyIndex = index;
                if (event.dataTransfer) {
                    event.dataTransfer.effectAllowed = 'move';
                    event.dataTransfer.setData('text/plain', String(index));
                }
                row.classList.add('is-dragging');
            });
            row.addEventListener('dragover', event => {
                if (this.dragKeyIndex === null) return;
                event.preventDefault();
                if (event.dataTransfer) {
                    event.dataTransfer.dropEffect = 'move';
                }
                clearDropTargets();
                if (this.dragKeyIndex === index) return;
                const rect = row.getBoundingClientRect();
                const placeAfter = event.clientY >= rect.top + rect.height / 2;
                row.classList.add(placeAfter ? 'is-drop-after' : 'is-drop-before');
            });
            row.addEventListener('dragleave', event => {
                if (!row.contains(event.relatedTarget)) {
                    row.classList.remove('is-drop-before', 'is-drop-after');
                }
            });
            row.addEventListener('drop', event => {
                event.preventDefault();
                const fromIndex = this.dragKeyIndex;
                this.dragKeyIndex = null;
                if (fromIndex === null) {
                    clearDropClasses();
                    return;
                }
                const rect = row.getBoundingClientRect();
                const placeAfter = event.clientY >= rect.top + rect.height / 2;
                let target = index + (placeAfter ? 1 : 0);
                if (fromIndex < target) target -= 1;
                clearDropClasses();
                if (target !== fromIndex) {
                    this.moveKey(fromIndex, target);
                }
            });
            row.addEventListener('dragend', () => {
                this.dragKeyIndex = null;
                clearDropClasses();
            });

            const order = document.createElement('span');
            order.className = 'gemini-reply-key-order';
            order.textContent = String(index + 1);
            const value = document.createElement(entry.id ? 'span' : 'input');
            if (entry.id) {
                value.className = 'gemini-reply-key-mask';
                value.textContent = entry.mask;
            } else {
                value.type = 'password';
                value.className = 'form-control';
                value.autocomplete = 'new-password';
                value.spellcheck = false;
                value.maxLength = 4096;
                value.placeholder = '粘贴 Gemini API Key';
                value.ariaLabel = `第 ${index + 1} 个 API Key`;
                value.value = entry.key;
                value.addEventListener('input', () => {
                    entry.key = value.value;
                    this.syncActionButtons();
                });
                value.addEventListener('paste', event => {
                    const keys = (event.clipboardData?.getData('text') || '').split(/\r?\n/).map(key => key.trim()).filter(Boolean);
                    if (keys.length < 2) return;
                    event.preventDefault();
                    entries.splice(index, 1, ...keys.map(key => ({ key, free: false })));
                    this.renderKeys();
                    this.syncActionButtons();
                    list.children[index + keys.length - 1]?.querySelector('input')?.focus();
                });
            }
            const freeLabel = document.createElement('label');
            freeLabel.className = 'form-check form-check-inline mb-0 small text-secondary d-inline-flex align-items-center gap-1';
            freeLabel.title = '仅统计 Token，不计入 API 预估费用';
            const freeInput = document.createElement('input');
            freeInput.type = 'checkbox';
            freeInput.className = 'form-check-input m-0';
            freeInput.checked = Boolean(entry.free);
            freeInput.ariaLabel = `第 ${index + 1} 个 API Key 为免费额度`;
            freeInput.addEventListener('change', () => {
                entry.free = freeInput.checked;
                this.syncActionButtons();
            });
            const freeText = document.createElement('span');
            freeText.textContent = '免费';
            freeLabel.append(freeInput, freeText);

            const removeBtn = document.createElement('button');
            removeBtn.type = 'button';
            removeBtn.className = 'btn btn-sm btn-outline-secondary gemini-reply-key-remove';
            removeBtn.ariaLabel = `移除第 ${index + 1} 个 API Key`;
            removeBtn.title = '移除';
            const removeIcon = document.createElement('i');
            removeIcon.className = 'bi bi-x-lg';
            removeIcon.ariaHidden = 'true';
            removeBtn.append(removeIcon);
            removeBtn.addEventListener('click', () => {
                entries.splice(index, 1);
                this.renderKeys();
                this.syncActionButtons();
                const nextBtn = list.children[Math.min(index, entries.length - 1)]?.querySelector('.gemini-reply-key-remove');
                (nextBtn || this.el('AddKey')).focus();
            });

            row.append(handle, order, value, freeLabel, removeBtn);
            list.append(row);
        });
    }

    renderApiOptions() {
        const draft = this.draft;
        const isApi = draft.provider === 'api';
        const thinkingField = this.el('ThinkingField');
        if (thinkingField) thinkingField.hidden = !isApi;
        this.el('ApiOptions').hidden = !isApi;
        if (!isApi) return;
        const model = this.usesDirectKeys()
            ? draft.api_model.trim()
            : this.choices().find(profile => profile.name === draft.profile)?.model;
        const levels = this.thinkingLevels[model] || [];
        const select = this.el('Thinking');
        select.replaceChildren(
            new Option(GeminiReplySettings.thinkingLabels.auto, 'auto'),
            ...levels.map(level => new Option(GeminiReplySettings.thinkingLabels[level] || level, level))
        );
        select.value = levels.includes(draft.api_thinking_level) ? draft.api_thinking_level : 'auto';
        select.disabled = !levels.length;
        this.el('ThinkingHint').hidden = !model || !!levels.length;

        const supportsGrounding = GeminiReplySettings.groundingPattern.test(model || '');
        this.el('Grounding').checked = supportsGrounding && draft.api_grounding;
        this.el('Grounding').disabled = !supportsGrounding;
        this.el('GroundingHint').textContent = model && !supportsGrounding
            ? '微信回复的搜索接地需要 Gemini 3 或 4 系列。'
            : 'Gemini 可按需搜索公开信息。';
    }

    render(message = '', retry = false) {
        const draft = this.draft;
        const enabled = this.el('Enabled');
        enabled.checked = !!draft?.enabled;
        enabled.disabled = !draft || Boolean(this.saving);
        this.el('Options').disabled = !draft || Boolean(this.saving);
        if (draft) {
            const options = this.choices();
            const providerSelect = this.el('Provider');
            const agyOption = providerSelect?.querySelector('option[value="agy"]');
            const showAgy = this.saved?.agy_enabled === true || draft.provider === 'agy';
            if (agyOption) {
                agyOption.hidden = !showAgy;
                agyOption.disabled = !showAgy;
            }
            const providerField = this.el('ProviderField');
            if (providerField) providerField.hidden = !showAgy;
            providerSelect.value = draft.provider;
            this.el('ApiSourceField').hidden = draft.provider !== 'api';
            this.el('ApiSource').value = draft.api_source;
            this.section.querySelectorAll('[data-api-source]').forEach(btn => {
                const active = btn.dataset.apiSource === draft.api_source;
                btn.classList.toggle('is-active', active);
                btn.setAttribute('aria-pressed', String(active));
            });
            this.el('ApiModel').value = draft.api_model;
            const directKeys = this.usesDirectKeys();
            const modelField = this.el('ModelField');
            if (modelField) modelField.hidden = !directKeys;
            this.el('DirectFields').hidden = !directKeys;
            this.el('ProfileFields').hidden = directKeys;
            this.el('Options').classList.toggle('is-single-col', !directKeys);
            const select = this.el('Profile');
            select.replaceChildren(new Option(this.loadingProfiles ? '正在读取 Profile…' : '选择 Profile', ''));
            for (const profile of options) {
                select.add(new Option((profile.label || profile.name) + ' · ' + profile.model, profile.name));
            }
            if (draft.profile && !options.some(profile => profile.name === draft.profile)) {
                select.add(new Option(draft.profile + (this.loadingProfiles ? '' : ' · 暂不可用'), draft.profile));
            }
            select.value = draft.profile;
            const hint = draft.provider === 'agy'
                ? '使用 Antigravity 订阅的 Gemini 模型。'
                : '使用所选 Profile 的 Gemini API Key，按 API 用量计费。';
            this.el('Hint').textContent = draft.provider === 'api' && this.profiles && !options.length
                ? '请在上方 Profiles 添加使用 Google Gemini 的 Profile，或切换为「共享 API Key 池」。' : hint;
            this.renderApiOptions();
            this.renderChatOverridesNote();
        }
        const profileError = !this.usesDirectKeys() && !this.loadingProfiles && this.profileError;
        this.el('Retry').hidden = !retry && !profileError;
        this.el('Status').textContent = message || profileError || '';
        this.syncActionButtons();
    }

    validate() {
        if (!this.dirty()) return true;
        if (this.usesDirectKeys()) {
            const model = this.draft.api_model.trim();
            if (!GeminiReplySettings.modelIdPattern.test(model)) {
                this.render('请填写有效的 Gemini 模型 ID。');
                this.el('ApiModel').focus();
                return false;
            }
            if (this.draft.enabled && !this.keyPayload().length) {
                this.render('默认开启共享 Key 池时，请至少添加一个 API Key。');
                this.el('AddKey').focus();
                return false;
            }
            return true;
        }
        if (this.draft.enabled && !this.choices().some(profile => profile.name === this.draft.profile)) {
            this.render('请选择可用的 Gemini Profile。');
            this.el('Profile').focus();
            return false;
        }
        return true;
    }

    async save() {
        if (!this.validate()) return false;
        this.saving = true;
        this.render('正在保存设置…');
        try {
            const { api_keys, chat_override_count, agy_enabled, ...payload } = this.draft;
            payload.api_model = (payload.api_model || 'gemini-3.8-flash').trim();
            if (payload.provider === 'api') payload.api_thinking_level = this.el('Thinking').value;
            if (this.keysChanged()) payload.api_keys = this.keyPayload();
            this.saved = await API.put(GeminiReplySettings.endpoint, payload);
            this.resetDraft();
            this.saving = false;
            this.render();
            this.updateHeaderSummary();
            window.UI?.showSuccess('Gemini 最终回复设置已保存并生效');
            return true;
        } catch (error) {
            this.saving = false;
            this.render('设置保存失败。' + error.message);
            return false;
        }
    }

    static getCenter() {
        const host = document.getElementById('codexGeminiReplyBody');
        if (!host) return null;
        if (!this.center || this.center.container !== host) {
            this.center = new GeminiReplySettings(host);
        }
        return this.center;
    }

    static loadCenter() {
        return this.getCenter()?.load();
    }

    static syncCenterProfiles(profiles) {
        this.center?.syncProfiles(profiles);
    }

    static async focusInCenter() {
        const section = document.getElementById('codexGeminiReplySection');
        const fold = document.getElementById('codexGeminiReplyFold');
        if (fold) fold.open = true;
        const editor = this.getCenter();
        if (editor && !editor.saved) {
            await editor.load();
        }
        if (section) {
            section.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            section.classList.remove('is-highlighted');
            void section.offsetWidth;
            section.classList.add('is-highlighted');
            window.setTimeout(() => section.classList.remove('is-highlighted'), 1800);
        }
        editor?.el('Enabled')?.focus({ preventScroll: true });
    }

    static mountGlobalRedirect(modalElement) {
        const form = modalElement?.querySelector('#capabilitySettingsForm');
        const nav = modalElement?.querySelector('.cap-settings-nav');
        if (!form || !nav) return;

        const navBtn = this.elNode('button', {
            type: 'button',
            className: 'cap-settings-nav-item',
            textContent: '微信回复'
        });
        navBtn.dataset.settingsAnchor = 'cap-settings-wechat-reply';
        nav.prepend(navBtn);

        const section = this.elNode('section', {
            className: 'cap-settings-section gemini-reply-section',
            id: 'cap-settings-wechat-reply'
        });
        section.setAttribute('data-settings-persistent', '');
        section.setAttribute('aria-labelledby', 'geminiReplyRedirectTitle');

        const title = this.elNode('h3', { id: 'geminiReplyRedirectTitle', textContent: '微信回复 · Gemini 最终回复' });
        const desc = this.elNode('p', {
            textContent: '全局默认配置和共享 API Key 池已集中到「AI 运行中心」；也可在「聊天管理」为单个聊天单独开启、关闭或覆盖模型参数。'
        });
        const header = this.elNode('header', {}, [this.elNode('div', {}, [title, desc])]);

        const field = this.elNode('div', { className: 'cap-settings-field gemini-reply-redirect-field' });
        field.dataset.settingsLevelValue = 'basic';
        field.dataset.settingsSearchValue = '微信回复 由 gemini 撰写最终回复 codex antigravity cli api profile 思考强度 grounding google 搜索';

        const statusLine = this.elNode('p', {
            className: 'gemini-reply-redirect-status mb-0',
            textContent: '正在读取当前全局状态…'
        });
        const openCenterBtn = this.elNode('button', {
            type: 'button',
            className: 'btn btn-sm btn-primary',
            textContent: '前往 AI 运行中心配置'
        });
        const openChatsBtn = this.elNode('button', {
            type: 'button',
            className: 'btn btn-sm btn-outline-secondary',
            textContent: '前往聊天管理'
        });
        const navigateAfterHide = callback => {
            const modal = window.bootstrap?.Modal.getInstance(modalElement);
            if (!modal) {
                callback();
                return;
            }
            modalElement.addEventListener('hidden.bs.modal', () => callback(), { once: true });
            modal.hide();
        };
        openCenterBtn.addEventListener('click', () => navigateAfterHide(() => window.App?.openGeminiReplySettings()));
        openChatsBtn.addEventListener('click', () => navigateAfterHide(() => window.UI?.switchTab('users')));

        const card = this.elNode('div', { className: 'gemini-reply-redirect-card' }, [
            statusLine,
            this.elNode('div', { className: 'gemini-reply-redirect-actions' }, [openCenterBtn, openChatsBtn])
        ]);
        field.append(card);
        section.append(header, field);
        form.prepend(section);

        API.get(this.endpoint).then(data => {
            if (!statusLine.isConnected) return;
            const modeText = data.enabled ? '默认已开启' : '默认未开启';
            const routeText = data.provider === 'api' && data.api_source === 'keys'
                ? `共享 Key 池（${(data.api_keys || []).length} 个）· ${data.api_model}`
                : `${data.provider === 'agy' ? 'Antigravity CLI' : 'Gemini API'} · ${data.profile === '@installed' ? '本机 CLI 登录' : (data.profile || '未选 Profile')}`;
            const overrideText = Number(data.chat_override_count || 0) > 0
                ? ` · ${data.chat_override_count} 个聊天已单独自定义`
                : '';
            statusLine.textContent = `当前全局：${modeText} · ${routeText}${overrideText}`;
        }).catch(() => {
            if (statusLine.isConnected) {
                statusLine.textContent = '请在「AI 运行中心」查看和修改全局 Gemini 最终回复设置。';
            }
        });
    }

    static mountChatEditor(form, rawPolicy, globalSettings, profilesData) {
        const host = form?.querySelector('[data-gemini-reply-mount]');
        if (!host) return;
        host.replaceChildren();

        const policy = this.normalizeChatPolicy(rawPolicy);
        const globalCfg = {
            enabled: false,
            provider: 'api',
            profile: '',
            api_source: 'profile',
            api_model: 'gemini-3.8-flash',
            api_thinking_level: 'auto',
            api_grounding: true,
            api_thinking_levels: {},
            api_keys: [],
            agy_enabled: false,
            ...(globalSettings || {})
        };
        const profiles = Array.isArray(profilesData?.profiles) ? profilesData.profiles : [];

        const hiddenInput = this.elNode('textarea', {
            hidden: true,
            name: 'gemini_final_reply',
            textContent: JSON.stringify(policy)
        });
        hiddenInput.setAttribute('data-gemini-policy-value', '');

        const scopePill = this.elNode('span', {
            className: 'chat-policy-plugin-scope',
            textContent: '本聊天已自定义'
        });
        const labelLeft = this.elNode('span', {}, [
            document.createTextNode('Gemini 最终回复'),
            scopePill
        ]);
        const globalLink = this.elNode('a', {
            href: '/ai-center#gemini-reply',
            textContent: '全局设置'
        });
        globalLink.addEventListener('click', event => {
            event.preventDefault();
            window.App?.openGeminiReplySettings();
        });
        const headLabel = this.elNode('div', { className: 'chat-field-label' }, [labelLeft, globalLink]);

        const modeSelect = this.elNode('select', {
            className: 'form-select',
            ariaLabel: 'Gemini 最终回复模式'
        });
        modeSelect.append(
            new Option(`跟随全局（当前：${globalCfg.enabled ? '已开启' : '未开启'}）`, 'inherit'),
            new Option('本聊天开启', 'enabled'),
            new Option('本聊天关闭', 'disabled')
        );
        modeSelect.value = policy.mode;

        const summaryEl = this.elNode('small', { className: 'chat-field-status' });
        const warningEl = this.elNode('small', { className: 'chat-field-status text-warning', hidden: true });

        const overrideBadge = this.elNode('span', { className: 'gemini-chat-override-badge' });
        const overrideSummary = this.elNode('summary', {}, [
            document.createTextNode('模型与参数覆盖'),
            overrideBadge
        ]);

        const providerSelect = this.elNode('select', { className: 'form-select' });
        const providerField = this.elNode('label', { className: 'gemini-chat-override-field' }, [
            this.elNode('span', { textContent: '调用方式' }),
            providerSelect
        ]);

        const apiSourceSelect = this.elNode('select', { className: 'form-select' });
        const apiSourceField = this.elNode('label', { className: 'gemini-chat-override-field' }, [
            this.elNode('span', { textContent: '凭据来源' }),
            apiSourceSelect
        ]);

        const profileSelect = this.elNode('select', { className: 'form-select' });
        const profileField = this.elNode('label', { className: 'gemini-chat-override-field' }, [
            this.elNode('span', { textContent: '回复 Profile' }),
            profileSelect
        ]);

        const apiModelInput = this.elNode('input', {
            type: 'text',
            className: 'form-control',
            maxLength: 128,
            spellcheck: false,
            autocomplete: 'off',
            placeholder: `跟随全局（${globalCfg.api_model || 'gemini-3.8-flash'}）`
        });
        const apiModelField = this.elNode('label', { className: 'gemini-chat-override-field' }, [
            this.elNode('span', { textContent: 'Gemini 模型 ID' }),
            apiModelInput
        ]);

        const thinkingSelect = this.elNode('select', { className: 'form-select' });
        const thinkingField = this.elNode('label', { className: 'gemini-chat-override-field' }, [
            this.elNode('span', { textContent: '思考强度' }),
            thinkingSelect
        ]);

        const groundingSelect = this.elNode('select', { className: 'form-select' });
        const groundingHint = this.elNode('small', { className: 'chat-field-status', hidden: true });
        const groundingField = this.elNode('label', { className: 'gemini-chat-override-field' }, [
            this.elNode('span', { textContent: 'Google 搜索接地' }),
            groundingSelect,
            groundingHint
        ]);

        const resetBtn = this.elNode('button', {
            type: 'button',
            className: 'btn btn-sm btn-link p-0 gemini-chat-reset',
            textContent: '恢复参数为跟随全局'
        });

        const grid = this.elNode('div', { className: 'gemini-chat-override-grid' }, [
            providerField,
            apiSourceField,
            profileField,
            apiModelField,
            thinkingField,
            groundingField
        ]);
        const details = this.elNode('details', {
            className: 'gemini-chat-overrides',
            open: this.hasChatOverrides(policy)
        }, [overrideSummary, grid, resetBtn]);

        host.append(hiddenInput, headLabel, modeSelect, summaryEl, warningEl, details);

        const state = form._geminiChatState = {
            policy,
            globalCfg,
            profiles,
            controls: {
                hiddenInput, scopePill, modeSelect, summaryEl, warningEl,
                details, overrideBadge, providerField, providerSelect,
                apiSourceField, apiSourceSelect, profileField, profileSelect,
                apiModelField, apiModelInput, thinkingField, thinkingSelect,
                groundingField, groundingSelect, groundingHint, resetBtn
            }
        };

        const sync = (notifyDirty = true) => {
            this.syncChatEditor(form);
            if (notifyDirty) {
                window.UI?.syncChatPolicyDirty(form);
            }
        };

        modeSelect.addEventListener('change', () => {
            state.policy.mode = modeSelect.value;
            sync();
        });
        providerSelect.addEventListener('change', () => {
            state.policy.provider = providerSelect.value || null;
            state.policy.profile = null;
            sync();
        });
        apiSourceSelect.addEventListener('change', () => {
            state.policy.api_source = apiSourceSelect.value || null;
            sync();
        });
        profileSelect.addEventListener('change', () => {
            state.policy.profile = profileSelect.value || null;
            sync();
        });
        apiModelInput.addEventListener('input', () => {
            const trimmed = apiModelInput.value.trim();
            state.policy.api_model = trimmed || null;
            sync();
        });
        thinkingSelect.addEventListener('change', () => {
            state.policy.api_thinking_level = thinkingSelect.value || null;
            sync();
        });
        groundingSelect.addEventListener('change', () => {
            state.policy.api_grounding = groundingSelect.value === '' ? null : groundingSelect.value === 'true';
            sync();
        });
        resetBtn.addEventListener('click', () => {
            Object.assign(state.policy, {
                provider: null,
                api_source: null,
                profile: null,
                api_model: null,
                api_thinking_level: null,
                api_grounding: null
            });
            apiModelInput.value = '';
            sync();
        });
        form.elements.codex_profile_id?.addEventListener('change', () => this.syncChatEditor(form));

        this.syncChatEditor(form);
    }

    static syncChatEditor(form) {
        const state = form?._geminiChatState;
        if (!state) return;
        const { policy, globalCfg, profiles, controls } = state;

        controls.hiddenInput.value = JSON.stringify(policy);
        const custom = this.isCustomChatPolicy(policy);
        const hasOverrides = this.hasChatOverrides(policy);
        controls.scopePill.hidden = !custom;
        controls.scopePill.classList.toggle('is-custom', custom);
        controls.overrideBadge.textContent = hasOverrides ? '已自定义参数' : '跟随全局参数';
        controls.overrideBadge.classList.toggle('is-custom', hasOverrides);
        controls.resetBtn.hidden = !hasOverrides;

        const effectiveEnabled = policy.mode === 'disabled'
            ? false
            : (policy.mode === 'enabled' ? true : Boolean(globalCfg.enabled));
        const globalProvider = globalCfg.provider || 'agy';
        const effectiveProvider = policy.provider || globalProvider;
        const effectiveApiSource = policy.api_source || globalCfg.api_source || 'profile';
        const effectiveProfile = policy.profile !== null
            ? policy.profile
            : (effectiveProvider === globalProvider ? (globalCfg.profile || '') : '');
        const effectiveApiModel = policy.api_model || globalCfg.api_model || 'gemini-3.8-flash';
        const directKeys = effectiveProvider === 'api' && effectiveApiSource === 'keys';

        controls.details.hidden = policy.mode === 'disabled';

        // Provider options
        const showProvider = Boolean(globalCfg.agy_enabled) || policy.provider === 'agy';
        controls.providerField.hidden = !showProvider;
        const globalProviderLabel = globalProvider === 'agy' ? 'Antigravity CLI' : 'Gemini API';
        controls.providerSelect.replaceChildren(
            new Option(`跟随全局（${globalProviderLabel}）`, ''),
            new Option('Gemini API · API Key', 'api'),
            new Option('Antigravity CLI · 订阅', 'agy')
        );
        controls.providerSelect.value = policy.provider || '';

        // API Source options
        controls.apiSourceField.hidden = effectiveProvider !== 'api';
        const globalSourceLabel = (globalCfg.api_source || 'profile') === 'keys' ? '共享 Key 池' : 'Profile';
        controls.apiSourceSelect.replaceChildren(
            new Option(`跟随全局（${globalSourceLabel}）`, ''),
            new Option('使用 Profile', 'profile'),
            new Option('共享 API Key 池', 'keys')
        );
        controls.apiSourceSelect.value = policy.api_source || '';

        // Profile vs Direct API Model
        controls.profileField.hidden = directKeys;
        controls.apiModelField.hidden = !directKeys;
        const availableProfiles = this.filterProfiles(profiles, effectiveProvider);
        if (!directKeys) {
            const globalProfileDisplay = effectiveProvider === globalProvider && globalCfg.profile
                ? (globalCfg.profile === '@installed' ? '本机 CLI 登录' : globalCfg.profile)
                : '未配置';
            controls.profileSelect.replaceChildren(
                new Option(
                    effectiveProvider === globalProvider
                        ? `跟随全局（${globalProfileDisplay}）`
                        : '请选择 Gemini Profile',
                    ''
                )
            );
            for (const item of availableProfiles) {
                controls.profileSelect.add(new Option(`${item.label || item.name} · ${item.model}`, item.name));
            }
            if (policy.profile && !availableProfiles.some(item => item.name === policy.profile)) {
                controls.profileSelect.add(new Option(`${policy.profile} · 暂不可用`, policy.profile));
            }
            controls.profileSelect.value = policy.profile || '';
        } else if (document.activeElement !== controls.apiModelInput) {
            controls.apiModelInput.value = policy.api_model || '';
        }

        // Effective model for thinking/grounding hints
        const resolvedModel = directKeys
            ? effectiveApiModel
            : (availableProfiles.find(item => item.name === effectiveProfile)?.model || '');
        const levels = globalCfg.api_thinking_levels?.[resolvedModel] || [];
        const globalThinking = globalCfg.api_thinking_level || 'auto';
        const globalThinkingLabel = this.thinkingLabels[globalThinking] || globalThinking;

        controls.thinkingField.hidden = effectiveProvider !== 'api';
        controls.thinkingSelect.replaceChildren(
            new Option(`跟随全局（${globalThinkingLabel}）`, ''),
            new Option(this.thinkingLabels.auto, 'auto'),
            ...levels.map(level => new Option(this.thinkingLabels[level] || level, level))
        );
        if (policy.api_thinking_level && policy.api_thinking_level !== 'auto' && !levels.includes(policy.api_thinking_level)) {
            controls.thinkingSelect.add(
                new Option(`${this.thinkingLabels[policy.api_thinking_level] || policy.api_thinking_level}（当前模型不支持）`, policy.api_thinking_level)
            );
        }
        controls.thinkingSelect.value = policy.api_thinking_level || '';

        controls.groundingField.hidden = effectiveProvider !== 'api';
        const globalGrounding = globalCfg.api_grounding !== false;
        controls.groundingSelect.replaceChildren(
            new Option(`跟随全局（${globalGrounding ? '开启' : '关闭'}）`, ''),
            new Option('开启', 'true'),
            new Option('关闭', 'false')
        );
        controls.groundingSelect.value = policy.api_grounding === null ? '' : String(policy.api_grounding);
        const supportsGrounding = !resolvedModel || this.groundingPattern.test(resolvedModel);
        controls.groundingSelect.disabled = !supportsGrounding;
        controls.groundingHint.hidden = supportsGrounding;
        if (!supportsGrounding) {
            controls.groundingHint.textContent = '搜索接地仅支持 Gemini 3 或 4 系列。';
        }

        // Summary & warnings
        if (!effectiveEnabled) {
            controls.summaryEl.textContent = policy.mode === 'disabled'
                ? '已在本聊天关闭，由 Codex 直接回复。'
                : '跟随全局（未开启），由 Codex 直接回复。';
        } else {
            const effectiveThinking = policy.api_thinking_level || (
                globalThinking === 'auto' || !resolvedModel || levels.includes(globalThinking) ? globalThinking : 'auto'
            );
            const effectiveGrounding = supportsGrounding && (policy.api_grounding !== null ? policy.api_grounding : globalGrounding);
            if (directKeys) {
                controls.summaryEl.textContent = `实际生效：共享 Key 池 · ${effectiveApiModel} · 思考 ${this.thinkingLabels[effectiveThinking] || effectiveThinking} · 搜索 ${effectiveGrounding ? '开启' : '关闭'}`;
            } else {
                const profileLabel = effectiveProfile === '@installed' ? '本机 CLI 登录' : (effectiveProfile || '未选 Profile');
                const apiTail = effectiveProvider === 'api'
                    ? ` · 思考 ${this.thinkingLabels[effectiveThinking] || effectiveThinking} · 搜索 ${effectiveGrounding ? '开启' : '关闭'}`
                    : '';
                controls.summaryEl.textContent = `实际生效：${effectiveProvider === 'agy' ? 'Antigravity CLI' : 'Gemini API'} · ${profileLabel}${apiTail}`;
            }
        }

        let warning = '';
        if (effectiveEnabled) {
            if (directKeys && !(globalCfg.api_keys || []).length) {
                warning = '全局尚未配置 Gemini API Key，保存开启前请先到「AI 运行中心」添加。';
            } else if (!directKeys && !availableProfiles.some(item => item.name === effectiveProfile)) {
                warning = '当前选择的 Gemini Profile 不可用，请先选择可用 Profile 或在「AI 运行中心」配置。';
            } else {
                const chatProfileId = form.elements.codex_profile_id?.value || '';
                const matchedChatProfile = profiles.find(item => item.name === chatProfileId);
                if (matchedChatProfile && matchedChatProfile.engine && matchedChatProfile.engine !== 'codex') {
                    warning = '当前聊天 AI Profile 非 Codex，此设置仅在使用 Codex 时生效。';
                }
            }
        }
        controls.warningEl.textContent = warning;
        controls.warningEl.hidden = !warning;
    }

    static updateChatProfiles(form, profilesData) {
        if (!form?._geminiChatState) return;
        form._geminiChatState.profiles = Array.isArray(profilesData?.profiles) ? profilesData.profiles : [];
        this.syncChatEditor(form);
    }

    static resume() {}
}

window.GeminiReplySettings = GeminiReplySettings;
