/** The assistant defaults dialog owns the unsaved preference. */
class GeminiReplySettings {
    static endpoint = '/api/codex/profiles/wechat-final-author';
    static pendingReturn = null;

    constructor(modal) {
        this.modal = modal;
        const template = document.getElementById('geminiReplyTemplate');
        this.section = template.content.firstElementChild.cloneNode(true);
        modal.querySelector('#capabilitySettingsForm').prepend(this.section);
        const nav = document.createElement('button');
        nav.type = 'button';
        nav.className = 'cap-settings-nav-item';
        nav.dataset.settingsAnchor = this.section.id;
        nav.textContent = '微信回复';
        modal.querySelector('.cap-settings-nav').prepend(nav);

        this.el('Enabled').addEventListener('change', event => this.edit({enabled: event.target.checked}));
        this.el('Provider').addEventListener('change', event => this.edit({provider: event.target.value, profile: ''}));
        this.el('ApiSource').addEventListener('change', event => this.edit({api_source: event.target.value}));
        this.el('ApiModel').addEventListener('input', event => {
            this.draft.api_model = event.target.value;
            this.renderApiOptions();
        });
        this.el('Thinking').addEventListener('change', event => { this.draft.api_thinking_level = event.target.value; });
        this.el('Grounding').addEventListener('change', event => { this.draft.api_grounding = event.target.checked; });
        this.el('AddKey').addEventListener('click', () => {
            this.draft.api_keys.push({key: '', free: false});
            this.renderKeys();
            this.el('KeyList').lastElementChild.querySelector('input').focus();
        });
        this.el('Profile').addEventListener('change', event => this.edit({profile: event.target.value}));
        this.el('Retry').addEventListener('click', () => this.draft ? this.loadProfiles() : this.load());
        this.el('Manage').addEventListener('click', event => this.openProfiles(event));
    }

    el(id) {
        return this.section.querySelector('#geminiReply' + id);
    }

    async load() {
        this.render('正在读取设置…');
        try {
            this.saved = await API.get(GeminiReplySettings.endpoint);
            this.resetDraft();
            this.render();
            if (this.draft.enabled && !this.usesDirectKeys()) this.loadProfiles();
        } catch (error) {
            this.render('设置加载失败。' + error.message, true);
        }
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

    choices() {
        const profiles = (this.profiles || []).filter(profile => profile.model?.startsWith('gemini-') && (
            this.draft.provider === 'api' ? profile.api_provider === 'gemini' && profile.available :
                profile.engine === 'antigravity' && profile.authentication?.status === 'last_check_connected'
                && !profile.deployment_draining && !profile.installation_dispatch_blocked));
        if (this.draft.provider === 'agy') {
            profiles.push({name: '@installed', label: '本机 CLI 登录', model: 'gemini-3.8-flash'});
        }
        return profiles;
    }

    usesDirectKeys() {
        return this.draft?.provider === 'api' && this.draft.api_source === 'keys';
    }

    resetDraft() {
        const {api_thinking_levels, ...saved} = this.saved;
        this.thinkingLevels = api_thinking_levels || {};
        this.saved = {api_source: 'profile', api_model: 'gemini-3.8-flash', api_thinking_level: 'auto',
            api_grounding: true, api_keys: [], key_revision: '', agy_enabled: false, ...saved};
        this.draft = {...this.saved, api_keys: this.saved.api_keys.map(entry => ({...entry}))};
        if (!this.saved.agy_enabled && !this.saved.enabled && this.draft.provider === 'agy') {
            this.draft.provider = 'api';
        }
        this.renderKeys();
    }

    selectDefaultProfile() {
        if (!this.usesDirectKeys() && this.draft.enabled && !this.draft.profile && this.dirty()) {
            this.draft.profile = this.choices()[0]?.name || '';
        }
    }

    edit(update) {
        this.draft = {...this.draft, ...update};
        this.selectDefaultProfile();
        this.render();
        if (this.draft.enabled && !this.usesDirectKeys() && !this.profiles) this.loadProfiles();
    }

    keyPayload() {
        return this.draft.api_keys.flatMap(entry => {
            if (entry.id) return [{id: entry.id, free: Boolean(entry.free)}];
            const key = entry.key.trim();
            return key ? [{key, free: Boolean(entry.free)}] : [];
        });
    }

    keysChanged() {
        return JSON.stringify(this.keyPayload()) !== JSON.stringify(
            this.saved.api_keys.map(entry => ({id: entry.id, free: Boolean(entry.free)}))
        );
    }

    dirty() {
        return Boolean(this.draft && (this.keysChanged() ||
            ['enabled', 'provider', 'profile', 'api_source', 'api_model', 'api_thinking_level', 'api_grounding']
                .some(key => this.draft[key] !== this.saved[key])));
    }

    renderKeys() {
        const entries = this.draft.api_keys;
        const list = this.el('KeyList');
        list.replaceChildren();
        entries.forEach((entry, index) => {
            const row = document.createElement('li');
            row.className = 'gemini-reply-key-row';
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
                value.addEventListener('input', () => { entry.key = value.value; });
                value.addEventListener('paste', event => {
                    const keys = (event.clipboardData?.getData('text') || '').split(/\r?\n/).map(key => key.trim()).filter(Boolean);
                    if (keys.length < 2) return;
                    event.preventDefault();
                    entries.splice(index, 1, ...keys.map(key => ({key, free: false})));
                    this.renderKeys();
                    list.children[index + keys.length - 1].querySelector('input').focus();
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
            freeInput.addEventListener('change', () => { entry.free = freeInput.checked; });
            const freeText = document.createElement('span');
            freeText.textContent = '免费';
            freeLabel.append(freeInput, freeText);
            const actions = document.createElement('div');
            actions.className = 'gemini-reply-key-actions';
            for (const [offset, label, icon] of [[-1, '上移', 'arrow-up'], [1, '下移', 'arrow-down'], [0, '移除', 'x-lg']]) {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'btn btn-sm btn-outline-secondary';
                button.ariaLabel = `${label}第 ${index + 1} 个 API Key`;
                button.title = label;
                button.disabled = index + offset < 0 || index + offset >= entries.length;
                const glyph = document.createElement('i');
                glyph.className = 'bi bi-' + icon;
                glyph.ariaHidden = 'true';
                button.append(glyph);
                button.addEventListener('click', () => {
                    entries.splice(index, 1);
                    if (offset) entries.splice(index + offset, 0, entry);
                    this.renderKeys();
                    const moved = list.children[index + offset];
                    const buttons = moved?.querySelectorAll('button:not(:disabled)');
                    (buttons?.[0] || this.el('AddKey')).focus();
                });
                actions.append(button);
            }
            row.append(order, value, freeLabel, actions);
            list.append(row);
        });
    }

    renderApiOptions() {
        const draft = this.draft;
        this.el('ApiOptions').hidden = draft.provider !== 'api';
        if (draft.provider !== 'api') return;
        const model = this.usesDirectKeys() ? draft.api_model.trim() : this.choices().find(profile => profile.name === draft.profile)?.model;
        const levels = this.thinkingLevels[model] || [];
        const labels = {minimal: '极低', low: '低', medium: '中', high: '高', xhigh: '极高'};
        const select = this.el('Thinking');
        select.replaceChildren(new Option('使用模型默认值', 'auto'), ...levels.map(level => new Option(labels[level], level)));
        select.value = levels.includes(draft.api_thinking_level) ? draft.api_thinking_level : 'auto';
        select.disabled = !levels.length;
        this.el('ThinkingHint').hidden = !model || !!levels.length;

        const supportsGrounding = /^gemini-[34](?:[.-]|$)/.test(model || '');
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
        enabled.disabled = !draft || this.saving;
        this.el('Options').hidden = !draft?.enabled;
        this.el('Options').disabled = this.saving;
        if (draft) {
            const options = this.choices();
            const providerSelect = this.el('Provider');
            const agyOption = providerSelect?.querySelector('option[value="agy"]');
            if (agyOption) {
                const showAgy = this.saved?.agy_enabled === true || draft.provider === 'agy';
                agyOption.hidden = !showAgy;
                agyOption.disabled = !showAgy;
            }
            providerSelect.value = draft.provider;
            this.el('ApiSourceField').hidden = draft.provider !== 'api';
            this.el('ApiSource').value = draft.api_source;
            this.el('ApiModel').value = draft.api_model;
            this.el('DirectFields').hidden = !this.usesDirectKeys();
            this.el('ProfileFields').hidden = this.usesDirectKeys();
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
                ? '请在 AI 运行中心添加使用 Gemini API Key 的 Profile。' : hint;
            this.renderApiOptions();
        }
        const profileError = draft?.enabled && !this.usesDirectKeys() && !this.loadingProfiles && this.profileError;
        this.el('Retry').hidden = !retry && !profileError;
        this.el('Status').textContent = message || profileError || '';
    }

    validate() {
        if (!this.dirty() || !this.draft.enabled) return true;
        if (this.usesDirectKeys()) {
            if (this.keyPayload().length && this.draft.api_model.trim()) return true;
            this.render('请填写 Gemini 模型 ID，并至少添加一个 API Key。');
        } else {
            if (this.choices().some(profile => profile.name === this.draft.profile)) return true;
            this.render('请选择可用的 Gemini Profile。');
        }
        const search = this.modal.querySelector('#capabilitySettingsSearch');
        if (search?.value) {
            search.value = '';
            search.dispatchEvent(new Event('input'));
        }
        UI.focusCapabilitySettingsGroup(this.modal, 'wechat-reply');
        return false;
    }

    async save() {
        this.saving = true;
        this.render('正在保存微信回复设置…');
        try {
            const {api_keys, ...payload} = this.draft;
            if (payload.enabled && payload.provider === 'api') payload.api_thinking_level = this.el('Thinking').value;
            if (this.keysChanged()) payload.api_keys = this.keyPayload();
            this.saved = await API.put(GeminiReplySettings.endpoint, payload);
            this.resetDraft();
            this.saving = false;
            this.render();
            return true;
        } catch (error) {
            this.saving = false;
            this.render('微信回复设置保存失败。' + error.message);
            UI.focusCapabilitySettingsGroup(this.modal, 'wechat-reply');
            return false;
        }
    }

    openProfiles(event) {
        if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        if (this.saving || this.navigating) return;
        this.navigating = true;
        const path = window.location.pathname;
        const dialog = bootstrap.Modal.getInstance(this.modal);
        this.modal.addEventListener('hidden.bs.modal', () => {
            this.navigating = false;
            GeminiReplySettings.pendingReturn = {editor: this, path};
            document.getElementById('geminiReplyReturn').hidden = false;
            UI.switchTab('codex');
            window.history.replaceState({...window.history.state, replySettingsReturn: true}, '', window.location.href);
            document.getElementById('geminiReplyReturn').focus();
        }, {once: true});
        dialog.hide();
    }

    static resume() {
        const pending = this.pendingReturn;
        if (!pending) return;
        if (window.history.state?.replySettingsReturn && window.location.pathname !== pending.path) {
            window.history.back();
            return;
        }
        this.pendingReturn = null;
        document.getElementById('geminiReplyReturn').hidden = true;
        if (window.location.pathname !== pending.path) {
            window.history.pushState({tab: 'roles'}, '', pending.path);
            UI.switchTab('roles', {history: false});
        }
        if (!pending.editor.section.isConnected) {
            App.showAssistantGlobalSettings({focusGroup: 'wechat-reply'});
            return;
        }
        const {editor} = pending;
        editor.modal.addEventListener('shown.bs.modal', () => {
            editor.el('Profile').focus({preventScroll: true});
        }, {once: true});
        bootstrap.Modal.getOrCreateInstance(editor.modal).show();
        UI.focusCapabilitySettingsGroup(editor.modal, 'wechat-reply');
        editor.loadProfiles();
    }
}

window.GeminiReplySettings = GeminiReplySettings;
window.addEventListener('popstate', () => {
    if (window.location.pathname === GeminiReplySettings.pendingReturn?.path) GeminiReplySettings.resume();
});
