/** Shared AI Profile setup and runtime surface; native Codex controls stay scoped. */
const CodexCenter = {
    jobsLoading: false,
    profilesRequestId: 0,
    profileEditorBound: false,
    profiles: [],
    enabledEngines: ['codex', 'opencode'],
    localAuth: { available: false, storage: 'unavailable', reason: '本机登录不可导入' },
    editingProfile: null,
    catalogProviders: [],
    profileCatalogModels: [],
    profileCatalogRequestId: 0,
    geminiCatalogTimer: null,
    geminiCatalogStatus: '',
    oauthProfile: '',
    oauthMakeDefault: false,
    oauthSetupDraft: false,
    oauthAuthSource: '',
    oauthPollTimer: null,
    oauthRequestId: 0,
    oauthModels: [],
    oauthEditingProfile: false,
    profileProviderBases: {
        openai: 'https://api.openai.com/v1',
        deepseek: 'https://api.deepseek.com',
        openrouter: 'https://openrouter.ai/api/v1',
        xai: 'https://api.x.ai/v1',
        groq: 'https://api.groq.com/openai/v1',
        mistral: 'https://api.mistral.ai/v1',
        together_ai: 'https://api.together.xyz/v1',
        fireworks_ai: 'https://api.fireworks.ai/inference/v1',
        perplexity: 'https://api.perplexity.ai',
        cerebras: 'https://api.cerebras.ai/v1'
    },

    escape(value) {
        return UI.escapeHtml(value);
    },

    async load({ quiet = false } = {}) {
        if (quiet) return this.loadJobs({ quiet });
        CodexPermissions.loadDefaults();
        GeminiReplySettings.loadCenter();
        await Promise.all([this.loadJobs(), this.loadProfiles()]);
    },

    async loadJobs({ quiet = false } = {}) {
        if (this.jobsLoading) return;
        this.jobsLoading = true;
        try {
            const response = await API.get('/api/ai/jobs');
            const jobs = response.data || {};
            const runs = document.getElementById('codexJobsList-tab');
            if (runs) {
                const count = jobs.active?.length || 0;
                if (count) runs.dataset.activeJobs = String(count);
                else delete runs.dataset.activeJobs;
                runs.setAttribute('aria-label', count ? `运行与会话，${count} 个任务执行中` : '运行与会话');
            }
            LLMManager.renderCodexJobs(
                jobs.active || [], jobs.recent || [], jobs.stats || {},
                jobs.sessions || [], jobs.session_stats || {}, jobs.runtime || {},
                jobs.upgrade || {}, jobs.file_tools || {}
            );
            LLMManager.scheduleCodexJobsPoll(
                (jobs.active || []).length,
                Boolean(jobs.upgrade?.operation_running)
            );
        } catch (error) {
            LLMManager.scheduleCodexJobsPoll();
            if (!quiet) this.showLoadFailure('codexJobsList', '任务列表', error);
        } finally {
            this.jobsLoading = false;
        }
    },

    async loadProfiles() {
        const requestId = ++this.profilesRequestId;
        try {
            const profiles = await API.aiProfiles.list();
            if (requestId !== this.profilesRequestId) return;
            this.renderProfiles(profiles);
            window.GeminiReplySettings?.syncCenterProfiles(profiles.profiles || []);
            window.App?.updateManagedChatProfiles(profiles);
        } catch (error) {
            if (requestId !== this.profilesRequestId) return;
            this.showLoadFailure(this.profiles.length ? '' : 'codexProfilesGrid', 'Profile 列表', error);
        }
    },

    showLoadFailure(id, label, error) {
        const message = `${label}加载失败：${error.message}`;
        UI.showError(message);
        const element = document.getElementById(id);
        if (element) element.innerHTML = `<div class="alert alert-danger mb-0">${this.escape(message)}</div>`;
    },

    renderProfiles(data) {
        const profiles = data.profiles || [];
        const notice = document.getElementById('aiProfilesNotice');
        if (notice) { notice.textContent = data.warning || ''; notice.classList.toggle('d-none', !data.warning); }
        this.profiles = profiles;
        if (Array.isArray(data.enabled_engines)) {
            this.enabledEngines = data.enabled_engines;
        }
        this.syncProfileEngineOptions();
        this.localAuth = data.local_auth || this.localAuth;
        this.updateLocalAuthChoice();
        const container = document.getElementById('codexProfilesGrid');
        if (!container) return;
        const setupCard = data.default_profile_id ? '' : `
            <article class="codex-profile-card codex-profile-setup-card">
                <header class="codex-profile-card-head">
                    <strong>尚未配置默认 Profile</strong>
                    <span class="codex-profile-status warning">待配置</span>
                </header>
                <p>Assistant 需要一个已完成凭据配置的 Profile。</p>
                <footer class="codex-profile-card-actions">
                    <button class="btn btn-sm btn-primary" type="button" data-open-profile>新建 Profile</button>
                </footer>
            </article>`;
        const cards = profiles.map(profile => {
            const selected = profile.name === data.default_profile_id;
            if (profile.engine === 'antigravity') {
                const runtime = profile.runtime === 'wsl' ? 'WSL2' : 'Linux';
                const ready = Boolean(profile.available);
                const needsLogin = profile.authentication?.status === 'relogin_required';
                return `
                    <article class="codex-profile-card ${ready ? 'ready' : 'not-ready'}">
                        <header class="codex-profile-card-head">
                            <div class="codex-profile-card-identity">
                                <strong>${this.escape(profile.name)}</strong>
                                <span class="codex-profile-kind">Antigravity</span>
                            </div>
                            <span class="codex-profile-status ${ready ? 'ready' : 'warning'}">${ready ? '可用' : needsLogin ? '需检查登录' : '待验收'}</span>
                        </header>
                        <div class="codex-profile-card-model">${this.escape(profile.model)}</div>
                        <div class="codex-profile-card-meta">${this.escape(runtime)} · ${this.escape(profile.version)} · ${this.escape(profile.provider_name)}</div>
                        ${profile.quota_source === 'google_ai_pro' ? '<p class="form-text">原生订阅额度 · 余量未知 · 额外 AI Credits 已关闭</p>' : ''}
                        ${profile.release_message ? `<p class="form-text">${this.escape(profile.release_message)}</p>` : ''}
                        <footer class="codex-profile-card-actions">
                            <button class="btn btn-sm btn-outline-secondary" type="button" data-edit-profile="${this.escape(profile.name)}">查看与编辑</button>
                            <button class="btn btn-sm btn-outline-secondary codex-profile-delete-action" type="button" data-delete-profile="${this.escape(profile.name)}">删除</button>
                        </footer>
                    </article>`;
            }
            const ready = Boolean(profile.available);
            const opencode = profile.engine === 'opencode';
            const official = profile.auth_type === 'chatgpt';
            const contextWindow = Number(profile.context_window || 0);
            const contextLabel = contextWindow >= 1_000_000
                ? `${(contextWindow / 1_000_000).toFixed(contextWindow % 1_000_000 ? 1 : 0)}M`
                : (contextWindow >= 1000 ? `${Math.round(contextWindow / 1000)}K` : '自动');
            const sourceLabel = profile.auth_source === 'local_cache'
                ? '本机登录副本'
                : (official ? 'ChatGPT 登录' : (profile.provider_name || 'Responses API'));
            const localCache = profile.auth_source === 'local_cache';
            const syncStatus = String(profile.auth_sync_status || '');
            const syncWarning = localCache && syncStatus && syncStatus !== 'synced';
            const syncStatusLabel = syncStatus === 'outdated'
                ? '登录待同步'
                : (syncStatus === 'missing'
                    ? '登录未同步'
                    : (syncStatus === 'unavailable' || syncStatus === 'invalid' ? '登录需检查' : ''));
            return `
                <article class="codex-profile-card ${selected ? 'selected' : ''} ${ready ? '' : 'not-ready'}" ${selected ? 'aria-current="true"' : ''}>
                    <header class="codex-profile-card-head">
                        <div class="codex-profile-card-identity">
                            <strong title="${this.escape(profile.name)}">${this.escape(profile.name)}</strong>
                            <span class="codex-profile-kind">${opencode ? 'OpenCode' : official ? 'Codex' : 'Codex · API'}</span>
                        </div>
                        <div class="codex-profile-card-statuses">
                            ${selected ? '<span class="codex-profile-status selected">默认</span>' : ''}
                            <span class="codex-profile-status ${ready ? 'ready' : 'warning'}">${ready ? '可用' : opencode && (profile.auth_type === 'api_key' || profile.authentication?.status === 'connected') ? '待验证' : '需登录'}</span>
                            ${syncWarning ? `<span class="codex-profile-status warning" title="${this.escape(profile.auth_sync_reason || syncStatusLabel)}">${syncStatusLabel}</span>` : ''}
                        </div>
                    </header>
                    <div class="codex-profile-card-model" title="${this.escape(profile.model)}">${this.escape(profile.model)}</div>
                    <div class="codex-profile-card-meta" aria-label="Profile 配置摘要">
                        ${ready ? `<span><b>推理</b>${profile.reasoning_effort && profile.reasoning_effort !== 'inherit' ? this.escape(profile.reasoning_effort) : '默认'}</span>${opencode && !contextWindow ? '' : `<span><b>上下文</b>${contextLabel}</span>`}` : '<span class="warning">完成凭据配置后可使用</span>'}
                        ${profile.supports_vision && !opencode ? '<span>图片</span>' : ''}
                        ${profile.supports_web_search ? '<span>搜索</span>' : ''}
                        ${profile.fast_mode ? '<span>Fast mode</span>' : ''}
                    </div>
                    <footer class="codex-profile-card-actions">
                        <span class="codex-profile-card-source" title="${this.escape(sourceLabel)}">${this.escape(sourceLabel)}</span>
                        <div>
                        ${opencode ? `<button class="btn btn-sm btn-outline-secondary" type="button" data-opencode-verify="${this.escape(profile.name)}">验证连接</button>` : `<button class="btn btn-sm btn-outline-secondary" type="button" data-profile-skills="${this.escape(profile.name)}" title="管理此 Profile 的 Skills"><i class="bi bi-tools me-1"></i>Skills</button>`}
                        <button class="btn btn-sm btn-outline-secondary codex-profile-icon-action" type="button" data-edit-profile="${this.escape(profile.name)}" aria-label="编辑 ${this.escape(profile.name)}" title="编辑"><i class="bi bi-pencil"></i></button>
                        ${localCache ? `<button class="btn btn-sm ${syncWarning ? 'btn-outline-warning' : 'btn-outline-secondary'} codex-profile-icon-action" type="button" data-sync-local-auth="${this.escape(profile.name)}" aria-label="同步 ${this.escape(profile.name)} 的本机登录" title="同步本机登录"><i class="bi bi-arrow-repeat"></i></button>` : ''}
                        ${official && !ready
                            ? (localCache ? '' : `<button class="btn btn-sm btn-outline-primary" type="button" data-profile-login="${this.escape(profile.name)}">完成登录</button>`)
                            : (selected ? '' : `<button class="btn btn-sm btn-outline-primary" type="button" data-default-profile="${this.escape(profile.name)}" ${ready ? '' : 'disabled'}>设为默认</button>`)}
                        <button class="btn btn-sm btn-outline-secondary codex-profile-icon-action codex-profile-delete-action" type="button" data-delete-profile="${this.escape(profile.name)}" aria-label="${opencode ? '停用' : '删除'} ${this.escape(profile.name)}" title="${opencode ? '停用' : '删除'}"><i class="bi bi-trash3"></i></button>
                        </div>
                    </footer>
                </article>`;
        }).join('');
        const headActions = document.getElementById('codexProfilesHeadActions');
        if (headActions) {
            headActions.innerHTML = `<button class="codex-profile-add" type="button" onclick="CodexCenter.openProfileModal()"><i class="bi bi-plus-lg"></i><span>新建 Profile</span></button>`;
        }
        container.innerHTML = setupCard + cards;
        container.querySelectorAll('[data-default-profile]').forEach(button => {
            button.addEventListener('click', () => this.setDefault(button.dataset.defaultProfile || ''));
        });
        container.querySelector('[data-open-profile]')?.addEventListener('click', () => this.openProfileModal());
        container.querySelectorAll('[data-profile-login]').forEach(button => {
            button.addEventListener('click', () => this.profiles.find(p => p.name === button.dataset.profileLogin)?.engine === 'opencode' ? EngineCenter.login(button.dataset.profileLogin) : this.startOAuth(button.dataset.profileLogin || '', false));
        });
        container.querySelectorAll('[data-sync-local-auth]').forEach(button => {
            button.addEventListener('click', () => this.syncLocalAuth(button.dataset.syncLocalAuth || '', button));
        });
        container.querySelectorAll('[data-edit-profile]').forEach(button => {
            button.addEventListener('click', () => this.openProfileModal(button.dataset.editProfile || ''));
        });
        container.querySelectorAll('[data-profile-skills]').forEach(button => {
            button.addEventListener('click', () => CodexSkills.open(button.dataset.profileSkills || ''));
        });
        container.querySelectorAll('[data-opencode-verify]').forEach(button => button.addEventListener('click', () => EngineCenter.verify(button.dataset.opencodeVerify, false)));
        container.querySelectorAll('[data-delete-profile]').forEach(button => {
            button.addEventListener('click', () => this.deleteProfile(button.dataset.deleteProfile || '', button));
        });
    },

    setupProfileEditor() {
        if (this.profileEditorBound) return;
        const form = document.getElementById('codexProfileForm');
        if (!form) return;
        this.profileEditorBound = true;
        form.querySelectorAll('input[name="profile_source"]').forEach(input => {
            input.addEventListener('change', () => this.setProfileSource(input.value));
        });
        document.getElementById('codexProfileCatalogProvider')?.addEventListener('change', event => {
            this.selectProfileProvider(event.target.value, { forceProvider: true });
        });
        const modelInput = document.getElementById('codexProfileModel');
        form.elements.api_key.addEventListener('input', () => {
            if (this.getProfileSource() !== 'gemini') return;
            clearTimeout(this.geminiCatalogTimer);
            ++this.profileCatalogRequestId;
            this.profileCatalogModels = [];
            this.geminiCatalogStatus = '正在准备获取模型列表…';
            this.renderProfileCatalog(modelInput.value);
            this.geminiCatalogTimer = setTimeout(() => this.loadGeminiCatalog(), 450);
        });
        const capabilityInputs = [
            document.getElementById('codexProfileSupportsVision'),
            document.getElementById('codexProfileSupportsWebSearch')
        ].filter(Boolean);
        modelInput?.addEventListener('focus', () => {
            if (['catalog', 'gemini'].includes(this.getProfileSource())) this.openProfileCatalog();
        });
        modelInput?.addEventListener('input', () => {
            capabilityInputs.forEach(input => {
                if (input.dataset.autoModel && input.dataset.autoModel !== modelInput.value) {
                    input.checked = false;
                    delete input.dataset.autoModel;
                }
            });
            if (['catalog', 'gemini'].includes(this.getProfileSource())) this.renderProfileCatalog(modelInput.value);
        });
        modelInput?.addEventListener('keydown', event => {
            if (event.key === 'Escape') this.closeProfileCatalog();
        });
        form.addEventListener('submit', event => {
            event.preventDefault();
            this.saveProfile();
        });
        capabilityInputs.forEach(input => input.addEventListener('change', event => {
            if (event.isTrusted) delete event.target.dataset.autoModel;
        }));
        document.addEventListener('click', event => {
            if (!event.target.closest('.codex-profile-model-picker')) this.closeProfileCatalog();
        });
        document.getElementById('codexProfileModal')?.addEventListener('hidden.bs.modal', () => {
            clearTimeout(this.geminiCatalogTimer);
            ++this.profileCatalogRequestId;
            this.antigravityProbe = null;
            this.antigravityBrowserInstall = null;
            const secret = document.getElementById('codexProfileApiKey');
            if (secret) {
                secret.value = '';
                secret.type = 'password';
            }
            this.editingProfile = null;
            this.closeProfileCatalog();
            if (!document.getElementById('addModelModal')?.classList.contains('show')
                && typeof LLMManager !== 'undefined') {
                LLMManager.clearLiteLLMUpdatePoll();
            }
        });
        window.addEventListener('beforeunload', () => {
            if (!this.oauthSetupDraft || !this.oauthProfile) return;
            navigator.sendBeacon(
                `/api/codex/profiles/${encodeURIComponent(this.oauthProfile)}/setup/cancel`
            );
        });
    },

    getProfileEngine() {
        return document.getElementById('aiProfileEngine')?.value || 'codex';
    },

    syncProfileEngineOptions({ includeAntigravity = false } = {}) {
        const select = document.getElementById('aiProfileEngine');
        const option = select?.querySelector('option[value="antigravity"]');
        if (!option) return;
        const visible = includeAntigravity || this.enabledEngines.includes('antigravity');
        option.hidden = !visible;
        option.disabled = !visible;
        if (!visible && select.value === 'antigravity') {
            select.value = 'codex';
        }
    },

    getProfileSource() {
        return document.querySelector('#codexProfileForm input[name="profile_source"]:checked')?.value || 'oauth';
    },

    updateLocalAuthChoice() {
        const input = document.querySelector('#codexProfileForm input[name="auth_source"][value="local_cache"]');
        const hint = document.getElementById('codexLocalAuthHint');
        const choice = document.getElementById('codexLocalAuthChoice');
        const available = Boolean(this.localAuth?.available) && this.getProfileEngine() !== 'opencode';
        if (hint) hint.textContent = this.localAuth?.reason || (available ? '可导入本机 Codex 登录' : '本机登录不可导入');
        if (choice) choice.classList.toggle('opacity-50', !available);
        if (!input) return;
        input.disabled = Boolean(this.editingProfile) || !available;
        if (!this.editingProfile && !available && input.checked) {
            const device = document.querySelector('#codexProfileForm input[name="auth_source"][value="device_code"]');
            if (device) device.checked = true;
        }
    },

    async setProfileSource(source, { load = true } = {}) {
        const form = document.getElementById('codexProfileForm');
        if (!form) return;
        clearTimeout(this.geminiCatalogTimer);
        ++this.profileCatalogRequestId;
        const oauthMode = source === 'oauth';
        const catalogMode = source === 'catalog';
        const geminiMode = source === 'gemini';
        document.getElementById('codexGeminiCatalogStatus').classList.toggle('d-none', !geminiMode);
        const sourceEngine = this.getProfileEngine();
        const officialWizard = oauthMode && !this.editingProfile;
        form.classList.toggle('codex-profile-mode-manual', !catalogMode && !oauthMode);
        form.classList.toggle('codex-profile-mode-oauth', oauthMode);
        form.querySelectorAll('.codex-profile-api-field').forEach(element => {
            element.classList.toggle('d-none', oauthMode);
        });
        form.querySelectorAll('.codex-profile-endpoint-field').forEach(element => {
            element.classList.toggle('d-none', oauthMode || geminiMode);
        });
        form.querySelectorAll('.codex-profile-oauth-field').forEach(element => {
            element.classList.toggle('d-none', !oauthMode);
        });
        form.querySelectorAll('.codex-profile-catalog-field').forEach(element => {
            element.classList.toggle('d-none', !catalogMode);
        });
        document.getElementById('codexProfileCatalogToggle').classList.toggle('d-none', !catalogMode && !geminiMode);
        form.querySelectorAll('.codex-profile-final-config-field').forEach(element => {
            element.classList.toggle('d-none', officialWizard);
        });
        const modelInput = document.getElementById('codexProfileModel');
        const baseUrl = document.getElementById('codexProfileBaseUrl');
        const apiKey = document.getElementById('codexProfileApiKey');
        const nameInput = document.getElementById('codexProfileName');
        const nameField = form.querySelector('.codex-profile-name-field');
        const saveButton = document.getElementById('saveCodexProfileButton');
        if (modelInput) modelInput.required = !oauthMode;
        if (baseUrl) {
            baseUrl.required = !oauthMode && !geminiMode;
            baseUrl.disabled = geminiMode;
        }
        if (apiKey) apiKey.required = !oauthMode && !this.editingProfile;
        if (nameInput) {
            nameInput.required = !geminiMode;
            nameInput.placeholder = geminiMode ? '留空使用模型 ID' : oauthMode ? '例如 chatgpt-main' : '例如 deepseek-main';
        }
        nameField?.classList.toggle('col-md-5', !officialWizard);
        nameField?.classList.toggle('col-12', officialWizard);
        if (saveButton && !this.editingProfile) {
            saveButton.textContent = officialWizard ? '下一步' : '创建 Profile';
        }
        EngineCenter.updateProfileFields();
        if (geminiMode && !this.editingProfile) {
            for (const name of ['reasoning_effort', 'context_window']) {
                form.elements[name].closest('.codex-profile-final-config-field').classList.add('d-none');
            }
            form.elements.supports_vision.closest('label').classList.add('d-none');
        }
        if (oauthMode) {
            this.updateLocalAuthChoice();
            this.closeProfileCatalog();
            return;
        }
        if (modelInput) {
            modelInput.placeholder = catalogMode
                ? '输入或从 LiteLLM 目录选择'
                : geminiMode ? '选择或输入 Gemini 模型 ID' : '例如 deepseek-chat';
        }
        if (geminiMode) {
            this.closeProfileCatalog();
            void this.loadGeminiCatalog();
            return;
        }
        if (!catalogMode) {
            this.closeProfileCatalog();
            return;
        }
        if (!load) return;
        if (typeof LLMManager !== 'undefined') {
            void LLMManager.loadLiteLLMUpdateStatus({ quiet: true });
        }
        if (!this.catalogProviders.length) await this.loadProfileCatalogProviders();
        if (this.getProfileSource() !== 'catalog' || this.getProfileEngine() !== sourceEngine) return;
        const providerSelect = document.getElementById('codexProfileCatalogProvider');
        const providerKey = providerSelect?.value
            || (this.catalogProviders.some(provider => provider.id === 'openai') ? 'openai' : this.catalogProviders[0]?.id || '');
        if (providerSelect && providerKey) providerSelect.value = providerKey;
        if (providerKey) await this.selectProfileProvider(providerKey, { resetModel: false });
    },

    async loadGeminiCatalog() {
        const form = document.getElementById('codexProfileForm');
        const status = document.getElementById('codexGeminiCatalogStatus');
        const key = form.elements.api_key.value.trim();
        const profileId = this.editingProfile?.api_provider === 'gemini' ? this.editingProfile.name : '';
        const requestId = ++this.profileCatalogRequestId;
        this.profileCatalogModels = [];
        this.geminiCatalogStatus = key || profileId ? '正在从 Google 获取模型列表…' : '填写 Gemini API Key 后自动加载';
        status.textContent = this.geminiCatalogStatus;
        this.renderProfileCatalog(form.elements.model.value);
        if (!key && !profileId) return;
        try {
            const data = await API.post('/api/codex/profiles/gemini/models', { profile_id: profileId, api_key: key });
            if (requestId !== this.profileCatalogRequestId) return;
            this.profileCatalogModels = data.models || [];
            this.geminiCatalogStatus = this.profileCatalogModels.length ? '' : 'Google 未返回可用于此 Profile 的模型';
        } catch (error) {
            if (requestId !== this.profileCatalogRequestId) return;
            this.geminiCatalogStatus = error.message;
        }
        status.textContent = this.geminiCatalogStatus || `已获取 ${this.profileCatalogModels.length} 个模型，可在模型 ID 下拉列表选择`;
        this.renderProfileCatalog(this.geminiCatalogQuery());
    },

    geminiCatalogQuery() {
        const value = document.getElementById('codexProfileModel').value;
        return this.profileCatalogModels.some(item => item.id === value) ? '' : value;
    },

    async loadProfileCatalogProviders() {
        const engine = this.getProfileEngine();
        const select = document.getElementById('codexProfileCatalogProvider');
        if (select) {
            select.disabled = true;
            select.innerHTML = '<option value="">正在读取目录…</option>';
        }
        try {
            const response = await fetch(engine === 'opencode' ? '/api/ai/profiles/opencode/catalog' : '/api/llm/models/catalog');
            const result = await response.json();
            if (engine !== this.getProfileEngine()) return;
            if (!response.ok || (engine !== 'opencode' && result.status !== 'success')) {
                throw new Error(result.detail || result.message || '目录加载失败');
            }
            const providers = engine === 'opencode' ? result.providers : result.data?.providers;
            this.catalogProviders = Array.isArray(providers) ? providers : [];
            if (!this.catalogProviders.length) throw new Error('LiteLLM 目录没有可用供应商');
        } catch (error) {
            if (engine !== this.getProfileEngine()) return;
            console.warn('Profile providers unavailable:', error);
            this.catalogProviders = [
                { id: 'openai', label: 'OpenAI', model_count: 0 },
                { id: 'deepseek', label: 'DeepSeek', model_count: 0 },
                { id: 'openrouter', label: 'OpenRouter', model_count: 0 }
            ];
        } finally {
            if (select && engine === this.getProfileEngine()) {
                const selected = select.value;
                select.innerHTML = this.catalogProviders.map(provider => `
                    <option value="${this.escape(provider.id)}">${this.escape(provider.label)}${provider.model_count ? ` · ${UI.formatNumber(provider.model_count)} 个模型` : ''}</option>`).join('');
                const next = this.catalogProviders.some(provider => provider.id === selected)
                    ? selected
                    : (this.catalogProviders.some(provider => provider.id === 'openai') ? 'openai' : this.catalogProviders[0]?.id || '');
                select.value = next;
                select.disabled = false;
            }
        }
    },

    getProfileProviderLabel(providerKey) {
        return this.catalogProviders.find(provider => provider.id === providerKey)?.label
            || String(providerKey || '').replaceAll('_', ' ').replace(/\b\w/g, character => character.toUpperCase());
    },

    async selectProfileProvider(providerKey, { resetModel = true, forceProvider = false } = {}) {
        if (!providerKey) return;
        const providerName = document.getElementById('codexProfileProviderName');
        const baseUrl = document.getElementById('codexProfileBaseUrl');
        const modelInput = document.getElementById('codexProfileModel');
        const label = this.getProfileProviderLabel(providerKey);
        const provider = this.catalogProviders.find(item => item.id === providerKey);
        const suggestedBase = provider?.base_url || this.profileProviderBases[providerKey] || '';
        if (this.getProfileEngine() === 'opencode') {
            document.getElementById('opencodeProfileProtocol').value = provider?.protocol || (providerKey === 'openai' ? 'responses' : 'chat_completions');
            EngineCenter.syncProtocol();
        }
        if (providerName) {
            const previousAuto = providerName.dataset.autoValue || '';
            if (forceProvider || !providerName.value || providerName.value === previousAuto) providerName.value = label;
            providerName.dataset.autoValue = label;
        }
        if (baseUrl) {
            const previousAuto = baseUrl.dataset.autoValue || '';
            if (forceProvider || !baseUrl.value || baseUrl.value === previousAuto) baseUrl.value = suggestedBase;
            baseUrl.dataset.autoValue = suggestedBase;
        }
        if (resetModel && modelInput) modelInput.value = '';
        if (resetModel) {
            [
                document.getElementById('codexProfileSupportsVision'),
                document.getElementById('codexProfileSupportsWebSearch')
            ].filter(Boolean).forEach(input => {
                input.checked = false;
                delete input.dataset.autoModel;
            });
        }
        await this.loadProfileCatalog(providerKey);
    },

    async loadProfileCatalog(providerKey) {
        const requestId = ++this.profileCatalogRequestId;
        try {
            const response = await fetch(`/api/llm/models/catalog?provider=${encodeURIComponent(providerKey)}&limit=300`);
            const result = await response.json();
            if (requestId !== this.profileCatalogRequestId) return;
            if (!response.ok || result.status !== 'success') {
                throw new Error(result.detail || result.message || '模型目录加载失败');
            }
            this.profileCatalogModels = Array.isArray(result.data?.models) ? result.data.models : [];
        } catch (error) {
            if (requestId !== this.profileCatalogRequestId) return;
            console.warn(`Codex Profile catalog unavailable for ${providerKey}:`, error);
            this.profileCatalogModels = [];
        }
        this.renderProfileCatalog(document.getElementById('codexProfileModel')?.value || '');
    },

    getNativeProfileModelId(item) {
        const modelId = String(item?.provider_model_id || item?.id || '');
        const providerKey = document.getElementById('codexProfileCatalogProvider')?.value || '';
        const prefix = `${providerKey}/`;
        return providerKey && modelId.startsWith(prefix) ? modelId.slice(prefix.length) : modelId;
    },

    formatTokenCount(value) {
        const count = Number(value || 0);
        if (!count) return '';
        if (count >= 1000000) return `${(count / 1000000).toFixed(count % 1000000 ? 1 : 0)}M`;
        if (count >= 1000) return `${Math.round(count / 1000)}K`;
        return UI.formatNumber(count);
    },

    renderProfileCatalog(query = '') {
        const menu = document.getElementById('codexProfileCatalogMenu');
        if (!menu) return;
        const gemini = this.getProfileSource() === 'gemini';
        const needle = String(query || '').trim().toLowerCase();
        const matches = this.profileCatalogModels.filter(item => {
            const nativeId = this.getNativeProfileModelId(item);
            return !needle || nativeId.toLowerCase().includes(needle)
                || String(item.display_name || item.id || '').toLowerCase().includes(needle);
        }).slice(0, 40);
        if (!matches.length) {
            menu.innerHTML = `
                <div class="model-catalog-empty">
                    <i class="bi bi-pencil-square"></i>
                    <strong>${this.escape(gemini && this.geminiCatalogStatus || (this.profileCatalogModels.length ? '目录中没有匹配项' : '当前没有可用目录'))}</strong>
                    <span>${gemini ? '可以继续手动输入 Gemini 模型 ID。' : '可以继续手动输入 Responses API 接受的模型 ID。'}</span>
                </div>`;
            return;
        }
        menu.innerHTML = matches.map(item => {
            const modelId = this.getNativeProfileModelId(item);
            const capabilities = [];
            if (item.supports_reasoning) capabilities.push('推理');
            if (item.supports_vision) capabilities.push('图片');
            if (item.supports_web_search) capabilities.push('搜索');
            const context = item.max_input_tokens ? `上下文 ${this.formatTokenCount(item.max_input_tokens)}` : '';
            return `
                <button type="button" class="model-catalog-item" role="option" data-codex-profile-model="${this.escape(modelId)}">
                    <span class="model-catalog-item-main"><strong>${this.escape(modelId)}</strong><small>${this.escape(gemini ? item.display_name || modelId : item.recommended ? '常用名称' : '版本/预览模型')}${context ? ` · ${context}` : ''}</small></span>
                    <span class="model-catalog-capabilities">${capabilities.map(value => `<em>${value}</em>`).join('')}</span>
                </button>`;
        }).join('');
        menu.querySelectorAll('[data-codex-profile-model]').forEach(button => {
            button.addEventListener('click', () => this.selectProfileCatalogModel(button.dataset.codexProfileModel));
        });
    },

    selectProfileCatalogModel(modelId) {
        const item = this.profileCatalogModels.find(candidate => this.getNativeProfileModelId(candidate) === modelId);
        const modelInput = document.getElementById('codexProfileModel');
        const contextInput = document.querySelector('#codexProfileForm [name="context_window"]');
        const nameInput = document.getElementById('codexProfileName');
        const visionInput = document.getElementById('codexProfileSupportsVision');
        const webSearchInput = document.getElementById('codexProfileSupportsWebSearch');
        if (modelInput) modelInput.value = modelId;
        if (contextInput && item?.max_input_tokens) contextInput.value = item.max_input_tokens;
        [
            [visionInput, item?.supports_vision],
            [webSearchInput, item?.supports_web_search]
        ].forEach(([input, supported]) => {
            if (!input || typeof supported !== 'boolean') return;
            input.checked = supported;
            input.dataset.autoModel = modelId;
        });
        if (nameInput && !nameInput.value) {
            nameInput.value = String(modelId).toLowerCase()
                .replace(/[^a-z0-9_-]+/g, '-')
                .replace(/^-+|-+$/g, '')
                .slice(0, 48);
        }
        this.closeProfileCatalog();
    },

    openProfileCatalog() {
        if (!['catalog', 'gemini'].includes(this.getProfileSource())) return;
        const menu = document.getElementById('codexProfileCatalogMenu');
        const input = document.getElementById('codexProfileModel');
        if (!menu || !input) return;
        this.renderProfileCatalog(this.getProfileSource() === 'gemini' ? this.geminiCatalogQuery() : input.value);
        menu.classList.remove('d-none');
        input.setAttribute('aria-expanded', 'true');
    },

    closeProfileCatalog() {
        document.getElementById('codexProfileCatalogMenu')?.classList.add('d-none');
        document.getElementById('codexProfileModel')?.setAttribute('aria-expanded', 'false');
    },

    toggleProfileCatalog() {
        const menu = document.getElementById('codexProfileCatalogMenu');
        if (!menu) return;
        if (menu.classList.contains('d-none')) {
            this.openProfileCatalog();
            document.getElementById('codexProfileModel')?.focus();
        } else {
            this.closeProfileCatalog();
        }
    },

    async openProfileModal(profileName = '') {
        const form = document.getElementById('codexProfileForm');
        if (!form) return;
        this.setupProfileEditor();
        const profile = profileName
            ? this.profiles.find(item => item.name === profileName)
            : null;
        if (profileName && !profile) {
            UI.showError('Codex Profile 不存在，请刷新后重试');
            return;
        }
        if (profile?.engine === 'antigravity') {
            this.editingProfile = profile;
            form.reset();
            this.syncProfileEngineOptions({ includeAntigravity: true });
            document.getElementById('aiProfileEngine').disabled = true;
            EngineCenter.setProfileEngine('antigravity');
            bootstrap.Modal.getOrCreateInstance(document.getElementById('codexProfileModal')).show();
            return;
        }
        if (profile?.engine === 'opencode' && profile.auth_type === 'chatgpt') {
            await EngineCenter.configureModels(profile.name, Boolean(profile.is_default));
            return;
        }
        if (profile?.auth_type === 'chatgpt') {
            await this.startOAuth(
                profile.name,
                Boolean(profile.is_default),
                false,
                null,
                {
                    authSource: profile.auth_source || 'device_code',
                    editingConfiguration: true
                }
            );
            return;
        }
        this.editingProfile = profile;
        form.reset();
        this.syncProfileEngineOptions();
        EngineCenter.setProfileEngine(profile?.engine || 'codex', { refresh: false });
        document.getElementById('aiProfileEngine').disabled = Boolean(profile);
        this.profileCatalogModels = [];
        form.querySelectorAll('input[name="profile_source"]').forEach(input => {
            input.disabled = false;
        });
        form.querySelectorAll('input[name="auth_source"]').forEach(input => {
            input.disabled = false;
        });
        const providerName = document.getElementById('codexProfileProviderName');
        const baseUrl = document.getElementById('codexProfileBaseUrl');
        const nameInput = document.getElementById('codexProfileName');
        const modelInput = document.getElementById('codexProfileModel');
        const apiKey = document.getElementById('codexProfileApiKey');
        const apiKeyHint = document.getElementById('codexProfileApiKeyHint');
        const visionInput = document.getElementById('codexProfileSupportsVision');
        const webSearchInput = document.getElementById('codexProfileSupportsWebSearch');
        const modalTitle = document.getElementById('codexProfileModalTitle');
        const modalSubtitle = document.getElementById('codexProfileModalSubtitle');
        const saveButton = document.getElementById('saveCodexProfileButton');
        if (providerName) delete providerName.dataset.autoValue;
        if (baseUrl) delete baseUrl.dataset.autoValue;
        if (visionInput) delete visionInput.dataset.autoModel;
        if (webSearchInput) delete webSearchInput.dataset.autoModel;
        if (nameInput) nameInput.readOnly = Boolean(profile);
        if (apiKey) apiKey.placeholder = '';

        let source = 'oauth';
        if (profile) {
            source = profile.auth_type === 'chatgpt' ? 'oauth' : profile.api_provider === 'gemini' ? 'gemini' : 'manual';
            if (profile.engine === 'opencode') document.getElementById('opencodeProfileProtocol').value = profile.protocol || 'responses';
            if (nameInput) nameInput.value = profile.name || '';
            if (modelInput) modelInput.value = profile.model || '';
            if (providerName) providerName.value = profile.provider_name || '';
            if (baseUrl) baseUrl.value = profile.base_url || '';
            if (form.elements.reasoning_effort) form.elements.reasoning_effort.value = profile.reasoning_effort || 'high';
            if (form.elements.model_verbosity) form.elements.model_verbosity.value = profile.model_verbosity || 'inherit';
            if (form.elements.fast_mode) form.elements.fast_mode.checked = Boolean(profile.fast_mode);
            if (form.elements.context_window) form.elements.context_window.value = Number(profile.context_window || 128000);
            if (form.elements.make_default) {
                form.elements.make_default.checked = Boolean(profile.is_default);
                form.elements.make_default.disabled = Boolean(profile.is_default);
            }
            if (visionInput) visionInput.checked = Boolean(profile.supports_vision);
            if (webSearchInput) webSearchInput.checked = Boolean(profile.supports_web_search);
            form.querySelectorAll('input[name="profile_source"]').forEach(input => {
                input.checked = input.value === source;
                input.disabled = profile.auth_type === 'chatgpt' || input.value === 'oauth'
                    || (source === 'gemini' ? input.value !== 'gemini' : input.value === 'gemini');
            });
            form.querySelectorAll('input[name="auth_source"]').forEach(input => {
                input.checked = input.value === (profile.auth_source || 'device_code');
                input.disabled = true;
            });
            if (apiKey) apiKey.placeholder = '留空则继续使用当前 API Key';
            if (apiKeyHint) apiKeyHint.textContent = '留空不会修改现有密钥；输入新 Key 后保存即可完成轮换。密钥只保存在对应 Profile 的私有目录。';
            if (modalTitle) modalTitle.textContent = `编辑 ${profile.engine === 'opencode' ? 'OpenCode' : 'Codex'} Profile · ${profile.name}`;
            if (modalSubtitle) modalSubtitle.textContent = profile.auth_type === 'chatgpt'
                ? '调整模型参数；如需更换账号，请重新完成 ChatGPT 授权。'
                : source === 'gemini' ? '可调整模型或轮换 Google AI Studio API Key。' : '可修改接口、模型参数或轮换 API Key。';
            if (saveButton) saveButton.textContent = '保存更改';
        } else {
            const oauthSource = form.querySelector('input[name="profile_source"][value="oauth"]');
            if (oauthSource) oauthSource.checked = true;
            if (form.elements.make_default) {
                form.elements.make_default.checked = true;
                form.elements.make_default.disabled = false;
            }
            if (apiKeyHint) apiKeyHint.textContent = '密钥通过标准输入交给 WSL，并存入权限为 0600 的独立文件；不会写入 Profile 清单或返回网页。';
            if (modalTitle) modalTitle.textContent = '新建 Profile';
            if (modalSubtitle) modalSubtitle.textContent = '选择执行引擎，再配置对应账号和模型。';
            if (saveButton) saveButton.textContent = '创建 Profile';
        }
        this.updateLocalAuthChoice();
        await this.setProfileSource(source, { load: false });
        bootstrap.Modal.getOrCreateInstance(document.getElementById('codexProfileModal')).show();
    },

    showAntigravityProfileFields(show) {
        const nativeFields = document.getElementById('codexProfileFields');
        const fields = document.getElementById('antigravityProfileFields');
        if (!fields) return;
        nativeFields.disabled = show;
        nativeFields.classList.toggle('d-none', show);
        fields.disabled = !show;
        fields.classList.toggle('d-none', !show);
        this.antigravityProbe = null;
        this.antigravityBrowserInstall = null;
        const save = document.getElementById('saveCodexProfileButton');
        document.getElementById('antigravitySaveStatus').hidden = true;
        save.disabled = show;
        if (!show) {
            document.getElementById('codexProfileModalTitle').textContent = '新建 Profile';
            document.getElementById('codexProfileModalSubtitle').textContent = '选择执行引擎，再配置对应账号和模型。';
            save.textContent = '创建 Profile';
            return;
        }
        const profile = this.editingProfile;
        document.getElementById('codexProfileModalTitle').textContent = profile ? '编辑 Antigravity Profile' : '新建 Antigravity Profile';
        document.getElementById('codexProfileModalSubtitle').textContent = '使用 Antigravity CLI 的 Google 登录。保存后可在微信私聊的聊天设置中选择此 Profile。';
        const name = document.getElementById('antigravityProfileName');
        name.value = profile?.name || '';
        name.readOnly = Boolean(profile);
        document.getElementById('antigravityHistoryTools').checked = profile?.history_tools === true;
        document.getElementById('antigravityBrowserTools').checked = profile?.browser_tools === true;
        document.getElementById('antigravityNativeBrowserTools').checked = profile?.native_browser_tools === true;
        document.getElementById('antigravityOptionalSettings').open = false;
        document.getElementById('antigravityBrowserInstallButton').disabled = false;
        this.updateAntigravityBrowserAvailability();
        document.getElementById('antigravityWorkspaceMode').value = profile?.workspace_mode || 'read_write';
        document.getElementById('antigravityProfileModel').replaceChildren();
        document.getElementById('antigravityProfileEffort').replaceChildren();
        document.getElementById('antigravityProfileModel').disabled = true;
        document.getElementById('antigravityProfileEffort').disabled = true;
        document.getElementById('antigravityProbeButton').disabled = false;
        document.getElementById('antigravityProfileStatus').textContent = '检查登录后可选择当前账号提供的模型。';
        this.renderAntigravityCapabilities(profile?.capability_manifest);
        save.textContent = profile ? '保存更改' : '创建 Profile';
    },

    updateAntigravityBrowserAvailability(available) {
        const browser = document.getElementById('antigravityNativeBrowserTools');
        const status = document.getElementById('antigravityNativeBrowserStatus');
        document.getElementById('antigravityBrowserInstallButton').hidden = available === true;
        const wasEnabled = this.editingProfile?.native_browser_tools === true;
        browser.disabled = available !== true && !wasEnabled;
        if (available === false && !wasEnabled) browser.checked = false;
        status.textContent = available === undefined ? '检查原生登录时会同时检测浏览器运行包。'
            : available ? '已检测到 WSL 浏览器运行包。'
            : wasEnabled ? 'WSL 浏览器运行包未就绪。可以保留或关闭当前授权。'
            : 'WSL 浏览器运行包未就绪。可在此安装，也可以直接创建普通 Profile。';
    },

    async installAntigravityBrowser() {
        if (this.antigravityBrowserInstall) return;
        const install = document.getElementById('antigravityBrowserInstallButton');
        const status = document.getElementById('antigravityNativeBrowserStatus');
        const save = document.getElementById('saveCodexProfileButton');
        const probe = document.getElementById('antigravityProbeButton');
        const model = document.getElementById('antigravityProfileModel');
        const effort = document.getElementById('antigravityProfileEffort');
        const previous = [save, probe, model, effort].map(field => field.disabled);
        const effortValue = effort.value;
        const request = {};
        this.antigravityBrowserInstall = request;
        for (const field of [install, save, probe, model, effort]) field.disabled = true;
        status.textContent = '正在下载并校验 WSL 浏览器运行包，请保持窗口打开…';
        try {
            await API.aiProfiles.installAntigravityBrowser();
            if (this.antigravityBrowserInstall !== request) return;
            status.textContent = '运行包已安装，正在检查可用性…';
            const available = await this.probeAntigravity(model.value || '');
            if (this.antigravityBrowserInstall !== request) return;
            if (Array.from(effort.options).some(option => option.value === effortValue)) effort.value = effortValue;
            if (available) {
                document.getElementById('antigravityNativeBrowserTools').checked = true;
                status.textContent = 'WSL 浏览器已安装并启用。保存 Profile 即可。';
            } else {
                status.textContent = 'WSL 浏览器已安装。请根据上方检查结果重试检测。';
            }
        } catch (error) {
            if (this.antigravityBrowserInstall !== request) return;
            [save, probe, model, effort].forEach((field, index) => { field.disabled = previous[index]; });
            status.textContent = error.message;
        } finally {
            if (this.antigravityBrowserInstall === request) {
                this.antigravityBrowserInstall = null;
                install.disabled = false;
            }
        }
    },

    renderAntigravityCapabilities(manifest) {
        const details = document.getElementById('antigravityCapabilities');
        if (!details) return;
        const list = details.querySelector('ul');
        details.classList.toggle('d-none', !manifest);
        list.replaceChildren();
        if (!manifest) return;
        details.querySelector('summary').textContent = manifest.protocol === 1 ? '原生能力 · ACP v1' : '原生能力';
        const labels = {
            session_new: '新会话', session_load: '加载历史', session_resume: '续接会话', session_close: '关闭会话',
            text: '文本回复', image_input: '图片输入', embedded_context: '嵌入上下文', resource_link: '原生文件链接',
            model: '模型选项', effort: '推理强度', mode: '受管 Default 模式', native_commands: '原生命令目录',
            mcp: 'MCP 回调', permission: '权限审批', form: '结构化表单', url: '网址确认', url_completion: '外部步骤完成通知',
            steering: '运行中补充', hook: '生命周期 Hook', root_binding: '根会话映射', root_idle: '根会话空闲',
            scope_reclaim: '进程范围回收', sandbox: '沙箱', file_boundary: '文件范围', native_background: '后台执行',
            subagents: '子代理事件', native_browser: '原生浏览器', native_image: '原生图像生成',
            teamwork_review_dependencies: 'Teamwork 文档审核依赖',
            host_file_callbacks: 'ACP 宿主文件回调', host_terminal_callbacks: 'ACP 宿主终端回调'
        };
        const states = {supported: '支持', unsupported: '不可用', unverified: '待验证'};
        const sources = {advertised: '协议声明', probe: '已探测', trace: '已实测'};
        const auth = manifest.authentication;
        const rows = [
            [auth?.method === 'oauth-personal' ? '当前原生登录 · 个人 Google OAuth' : '当前原生登录方式',
                {status: auth?.method_status, source: auth?.method_source}],
            ['Google AI Pro 订阅', manifest.subscription],
            ...Object.entries(labels).map(([key, label]) => [label, manifest.entries?.[key]]),
        ];
        for (const [label, entry] of rows) {
            if (!entry) continue;
            const item = document.createElement('li');
            item.textContent = [label, states[entry.status], sources[entry.source]].filter(Boolean).join(' · ');
            list.append(item);
        }
    },

    async probeAntigravity(modelId = this.editingProfile?.model || '', {reverify = false} = {}) {
        const request = {};
        this.antigravityProbe = request;
        const button = document.getElementById('antigravityProbeButton');
        const install = document.getElementById('antigravityBrowserInstallButton');
        const status = document.getElementById('antigravityProfileStatus');
        const save = document.getElementById('saveCodexProfileButton');
        const model = document.getElementById('antigravityProfileModel');
        const effort = document.getElementById('antigravityProfileEffort');
        button.disabled = true;
        install.disabled = true;
        save.disabled = true;
        effort.disabled = true;
        status.textContent = '正在检查 ACP 会话…';
        try {
            let report = await API.aiProfiles.doctorAntigravity(modelId, {reverify});
            if (this.antigravityProbe !== request) return;
            const unavailable = modelId && report.error_code === 'option_unavailable';
            if (unavailable) report = await API.aiProfiles.doctorAntigravity('', {reverify});
            if (this.antigravityProbe !== request) return;
            this.renderAntigravityCapabilities(report.capability_manifest);
            if (report.error_code === 'auth_required') {
                throw new Error('请在配置的 WSL 用户下运行 agy acp --login，然后重新检查原生登录。');
            }
            if (report.ok && report.login_dispatch_blocked) {
                throw new Error('派发仍暂停。请重新检查当前安装的原生登录与资源关闭状态。');
            }
            if (report.error_code === 'rate_limited') {
                const delay = report.retry_after_seconds;
                throw new Error(Number.isFinite(delay) && delay > 0
                    ? `Antigravity 订阅额度耗尽或服务限流。原生服务建议在收到限流后等待 ${delay} 秒。`
                    : 'Antigravity 订阅额度耗尽或服务限流，恢复时间未知。');
            }
            if (!report.ok) throw new Error(report.error || 'ACP 诊断失败');
            if (report.tier?.id !== 'g1-pro-tier') throw new Error('ACP 未报告 Google AI Pro 订阅');
            if (report.extra_credits === true) throw new Error('请先在 Antigravity CLI 中关闭额外 AI Credits');
            this.updateAntigravityBrowserAvailability(report.native_browser_installed === true);
            const models = report.config_options?.model;
            if (!models?.options?.length) throw new Error('ACP 未返回可选模型');
            model.replaceChildren(...models.options.map(option => new Option(option.name, option.value)));
            model.disabled = false;
            if (unavailable) {
                model.value = '';
                effort.replaceChildren();
                status.textContent = `原生会话已不再提供 ${modelId}，请选择另一款可用模型。`;
                return;
            }
            model.value = models.current;
            const efforts = report.config_options?.thought_level?.options || [];
            effort.replaceChildren(new Option('跟随当前模型', ''),
                ...efforts.map(option => new Option(option.name, option.value)));
            effort.value = model.value === this.editingProfile?.model &&
                efforts.some(option => option.value === this.editingProfile?.reasoning_effort)
                ? this.editingProfile.reasoning_effort : '';
            effort.disabled = efforts.length === 0;
            status.textContent = `${report.tier.name} 已连接 · agy ${report.version}。 ${report.release_message}。`;
            save.disabled = false;
            return report.native_browser_installed === true;
        } catch (error) {
            if (this.antigravityProbe === request) status.textContent = error.message;
        } finally {
            if (this.antigravityProbe === request) {
                button.disabled = false;
                if (!this.antigravityBrowserInstall) install.disabled = false;
            }
        }
    },

    async saveAntigravity() {
        const form = document.getElementById('codexProfileForm');
        const button = document.getElementById('saveCodexProfileButton');
        if (button.disabled || !form.reportValidity()) return;
        const status = document.getElementById('antigravitySaveStatus');
        status.hidden = true;
        const payload = {
            name: document.getElementById('antigravityProfileName').value.trim(),
            model: document.getElementById('antigravityProfileModel').value,
            reasoning_effort: document.getElementById('antigravityProfileEffort').value,
            history_tools: document.getElementById('antigravityHistoryTools').checked,
            browser_tools: document.getElementById('antigravityBrowserTools').checked,
            native_browser_tools: document.getElementById('antigravityNativeBrowserTools').checked,
            workspace_mode: document.getElementById('antigravityWorkspaceMode').value
        };
        const probe = this.antigravityProbe;
        button.disabled = true;
        try {
            await API.aiProfiles.saveAntigravity(payload, Boolean(this.editingProfile));
            if (this.antigravityProbe === probe) bootstrap.Modal.getInstance(document.getElementById('codexProfileModal'))?.hide();
            await this.loadProfiles();
            UI.showSuccess('Antigravity Profile 已保存');
        } catch (error) {
            if (this.antigravityProbe !== probe) return;
            if (error.detail?.code === 'native_browser_unavailable') {
                this.updateAntigravityBrowserAvailability(false);
                document.getElementById('antigravityOptionalSettings').open = true;
                status.textContent = 'WSL 浏览器运行包已不可用。已取消本次勾选，请再次保存。';
            } else {
                status.textContent = error.message;
            }
            status.hidden = false;
            button.disabled = false;
        }
    },

    async saveProfile() {
        if (this.getProfileEngine() === 'antigravity') {
            await this.saveAntigravity();
            return;
        }
        if (document.getElementById('aiProfileEngine')?.value === 'opencode') {
            await EngineCenter.saveProfile();
            return;
        }
        if (this.editingProfile) {
            await this.updateProfile(this.editingProfile);
            return;
        }
        await this.createProfile();
    },

    async updateProfile(profile) {
        const form = document.getElementById('codexProfileForm');
        if (!profile || !form?.reportValidity()) return;
        const values = new FormData(form);
        const payload = {
            reasoning_effort: String(values.get('reasoning_effort') || 'high'),
            fast_mode: values.get('fast_mode') === 'on',
            model_verbosity: String(values.get('model_verbosity') || 'inherit'),
            context_window: Number(values.get('context_window') || 128000),
            supports_vision: values.get('supports_vision') === 'on',
            supports_web_search: values.get('supports_web_search') === 'on'
        };
        const secret = String(values.get('api_key') || '');
        if (profile.auth_type === 'api_key') {
            payload.model = String(values.get('model') || '').trim();
            if (profile.api_provider !== 'gemini') {
                payload.provider_name = String(values.get('provider_name') || '').trim();
                payload.base_url = String(values.get('base_url') || '').trim();
            }
            if (secret) payload.api_key = secret;
        }
        const button = document.getElementById('saveCodexProfileButton');
        if (button) button.disabled = true;
        try {
            await API.codexProfiles.update(profile.name, payload);
            await API.aiProfiles.syncCodex(profile.name);
            if (form.elements.make_default?.checked && !profile.is_default) {
                await API.aiProfiles.setDefault(profile.name);
            }
            const modalElement = document.getElementById('codexProfileModal');
            const modal = bootstrap.Modal.getInstance(modalElement);
            const hidden = modalElement && modalElement.classList.contains('show')
                ? new Promise(resolve => modalElement.addEventListener('hidden.bs.modal', resolve, { once: true }))
                : Promise.resolve();
            modal?.hide();
            await hidden;
            await this.load();
            UI.showSuccess(secret ? 'Codex Profile 已更新，新的 API Key 已保存' : 'Codex Profile 已更新');
        } catch (error) {
            UI.showError(`更新 Profile 失败：${error.message}`);
        } finally {
            if (button) button.disabled = false;
            const apiKey = form.elements.api_key;
            if (apiKey) apiKey.value = '';
        }
    },

    async createProfile() {
        const form = document.getElementById('codexProfileForm');
        if (!form?.reportValidity()) return;
        const values = new FormData(form);
        const source = this.getProfileSource();
        const oauthMode = source === 'oauth';
        const geminiMode = source === 'gemini';
        const model = oauthMode ? '' : String(values.get('model') || '').trim();
        const name = String(values.get('name') || '').trim();
        const payload = {
            name: name || (geminiMode ? model.replaceAll('.', '-').slice(0, 48) : ''),
            auth_type: oauthMode ? 'chatgpt' : 'api_key',
            api_provider: geminiMode ? 'gemini' : 'responses',
            auth_source: oauthMode ? String(values.get('auth_source') || 'device_code') : 'device_code',
            model,
            provider_name: oauthMode ? 'ChatGPT 官方登录' : String(values.get('provider_name') || '').trim(),
            base_url: oauthMode ? '' : String(values.get('base_url') || '').trim(),
            api_key: oauthMode ? '' : String(values.get('api_key') || ''),
            reasoning_effort: String(values.get('reasoning_effort') || 'high'),
            model_verbosity: String(values.get('model_verbosity') || 'inherit'),
            context_window: geminiMode
                ? (this.profileCatalogModels.find(item => item.id === model)?.max_input_tokens || undefined)
                : Number(values.get('context_window') || 128000),
            supports_vision: geminiMode || oauthMode || values.get('supports_vision') === 'on',
            supports_web_search: oauthMode || values.get('supports_web_search') === 'on',
            make_default: oauthMode ? false : values.get('make_default') === 'on',
            setup_pending: oauthMode,
            fast_mode: values.get('fast_mode') === 'on'
        };
        const button = document.getElementById('saveCodexProfileButton');
        if (button) button.disabled = true;
        if (button && geminiMode) button.textContent = '正在准备 Gemini 接入…';
        try {
            const result = await API.codexProfiles.create(payload);
            const profileModalElement = document.getElementById('codexProfileModal');
            const profileModal = bootstrap.Modal.getInstance(profileModalElement);
            const hidden = profileModalElement && profileModalElement.classList.contains('show')
                ? new Promise(resolve => profileModalElement.addEventListener('hidden.bs.modal', resolve, { once: true }))
                : Promise.resolve();
            profileModal?.hide();
            await hidden;
            if (oauthMode && result.oauth_status) {
                await this.startOAuth(
                    result.profile?.name || payload.name,
                    true,
                    false,
                    result.oauth_status,
                    { setupDraft: true, authSource: payload.auth_source }
                );
            } else if (oauthMode && result.requires_login) {
                await this.startOAuth(
                    result.profile?.name || payload.name,
                    true,
                    false,
                    null,
                    { setupDraft: true, authSource: payload.auth_source }
                );
            } else {
                if (payload.make_default) await API.aiProfiles.setDefault(result.profile?.name || payload.name);
                await this.load();
                UI.showSuccess('Codex Profile 已创建');
            }
        } catch (error) {
            UI.showError(`创建 Profile 失败：${error.message}`);
        } finally {
            if (button) button.disabled = false;
            if (button && geminiMode) button.textContent = '创建 Profile';
            const secret = form.elements.api_key;
            if (secret) secret.value = '';
        }
    },

    async setDefault(profileId) {
        if (!profileId) return;
        try {
            await API.aiProfiles.setDefault(profileId);
            UI.showSuccess(`默认回复账号已切换为 ${profileId}，单独指定账号的聊天保持原设置。`);
            await this.load();
        } catch (error) {
            UI.showError(`切换失败：${error.message}`);
        }
    },

    async syncLocalAuth(profileName, button = null) {
        if (!profileName) return;
        if (button) button.disabled = true;
        try {
            await API.codexProfiles.syncLocalAuth(profileName);
            await this.load();
            UI.showSuccess(`已同步并验证 ${profileName} 的本机 Codex 登录`);
        } catch (error) {
            UI.showError(`同步本机登录失败：${error.message}`);
            if (button) button.disabled = false;
        }
    },

    async deleteProfile(profileName, button = null) {
        if (this.profiles.find(p => p.name === profileName)?.engine === 'antigravity') {
            if (!await UI.confirm(`删除 Antigravity Profile “${profileName}”？`, { title: '删除 Profile', confirmText: '删除' })) return;
            try {
                await API.aiProfiles.deleteAntigravity(profileName);
                await this.loadProfiles();
                UI.showSuccess('Antigravity Profile 已删除');
            } catch (error) {
                UI.showError(error.message);
            }
            return;
        }
        if (this.profiles.find(p => p.name === profileName)?.engine === 'opencode') {
            await EngineCenter.retire(profileName);
            return;
        }
        const profile = this.profiles.find(item => item.name === profileName);
        if (!profile) {
            UI.showError('Codex Profile 不存在，请刷新后重试');
            return;
        }
        const defaultNotice = profile.is_default
            ? '\n它当前是默认 Profile；删除后会自动选择另一个可用 Profile，如无可用项则需要重新配置。'
            : '';
        const confirmed = await UI.confirm(
            `确定永久删除 Codex Profile “${profileName}”吗？${defaultNotice}\n引用它的聊天会恢复为继承默认 Profile。此操作无法撤销。`,
            {
                title: '删除 Codex Profile',
                confirmText: '永久删除',
                variant: 'danger'
            }
        );
        if (!confirmed) return;
        if (button) button.disabled = true;
        try {
            const result = await API.aiProfiles.deleteCodex(profileName);
            if (result.retiring) {
                await this.load();
                UI.showSuccess('Profile 已停用；已有任务释放引用后可清理账号。');
                return;
            }
            await this.load();
            const resetCount = Number(result.chat_bindings_cleared || 0)
                + Number(result.model_bindings_cleared || 0);
            UI.showSuccess(
                resetCount
                    ? `Codex Profile 已删除，并重置 ${resetCount} 处引用`
                    : 'Codex Profile 已删除'
            );
        } catch (error) {
            UI.showError(`删除 Profile 失败：${error.message}`);
            if (button) button.disabled = false;
        }
    },

    resetOAuthView() {
        clearTimeout(this.oauthPollTimer);
        this.oauthPollTimer = null;
        this.oauthModels = [];
        document.getElementById('codexOAuthAlert')?.classList.add('d-none');
        document.getElementById('codexOAuthLoading')?.classList.remove('d-none');
        document.getElementById('codexOAuthPending')?.classList.add('d-none');
        document.getElementById('codexOAuthConnected')?.classList.add('d-none');
        document.getElementById('codexOAuthFinish')?.classList.add('d-none');
        const localLogin = this.oauthAuthSource === 'local_cache';
        const loadingText = document.getElementById('codexOAuthLoadingText');
        if (loadingText) loadingText.textContent = this.oauthEditingProfile
            ? '正在加载账号模型目录…'
            : (localLogin ? '正在验证本机登录并加载模型目录…' : '正在准备 ChatGPT 授权…');
        const loadingHint = document.getElementById('codexOAuthLoadingHint');
        if (loadingHint) loadingHint.textContent = localLogin && !this.oauthEditingProfile
            ? '读取当前登录副本，完成后即可选择模型'
            : '正在连接 Codex 服务，请稍候';
        const cancel = document.getElementById('codexOAuthCancel');
        if (cancel) cancel.textContent = this.oauthEditingProfile ? '取消' : '取消授权';
        const finish = document.getElementById('codexOAuthFinish');
        if (finish) finish.textContent = this.oauthSetupDraft
            ? '完成创建'
            : (this.oauthEditingProfile ? '保存更改' : '保存并使用');
        const editingProfile = this.oauthEditingProfile
            ? this.profiles.find(item => item.name === this.oauthProfile)
            : null;
        const makeDefault = document.getElementById('codexOAuthMakeDefault');
        if (makeDefault) {
            makeDefault.checked = this.oauthMakeDefault;
            makeDefault.disabled = Boolean(editingProfile?.is_default);
        }
        const verbosity = document.getElementById('codexOAuthVerbosity');
        if (verbosity) verbosity.value = editingProfile?.model_verbosity || 'inherit';
        const fastMode = document.getElementById('codexOAuthFastMode');
        if (fastMode) fastMode.checked = Boolean(this.profiles.find(item => item.name === this.oauthProfile)?.fast_mode);
    },

    async startOAuth(
        profileName,
        makeDefault = false,
        force = false,
        initialStatus = null,
        { setupDraft = false, authSource = '', editingConfiguration = false } = {}
    ) {
        if (!profileName) return;
        this.oauthProfile = profileName;
        this.oauthMakeDefault = Boolean(makeDefault);
        this.oauthSetupDraft = Boolean(setupDraft);
        this.oauthEditingProfile = Boolean(editingConfiguration);
        const profile = this.profiles.find(item => item.name === profileName);
        this.oauthAuthSource = authSource || profile?.auth_source || 'device_code';
        const requestId = ++this.oauthRequestId;
        this.resetOAuthView();
        const importedLogin = this.oauthAuthSource === 'local_cache';
        const title = document.getElementById('codexOAuthModalTitle');
        if (title) title.textContent = this.oauthSetupDraft
            ? '配置官方 Codex Profile'
            : (this.oauthEditingProfile ? `编辑官方 Profile · ${profileName}` : '绑定 ChatGPT');
        const subtitle = document.getElementById('codexOAuthSubtitle');
        if (subtitle) subtitle.textContent = this.oauthEditingProfile
            ? `${profileName} · 从当前 ChatGPT 账号的可用目录选择模型`
            : (importedLogin
                ? `${profileName} · 导入并验证本机 Codex 登录副本`
                : `${profileName} · 扫码完成 Codex 官方授权`);
        bootstrap.Modal.getOrCreateInstance(document.getElementById('codexOAuthModal')).show();
        try {
            const status = editingConfiguration
                ? { ...(await API.codexProfiles.getModels(profileName)), status: 'connected' }
                : initialStatus || await API.codexProfiles.startOAuth(profileName, force);
            if (requestId !== this.oauthRequestId) return;
            this.renderOAuthStatus(status);
        } catch (error) {
            if (requestId !== this.oauthRequestId) return;
            this.showOAuthError(error.message);
        }
    },

    renderOAuthStatus(status) {
        document.getElementById('codexOAuthLoading')?.classList.add('d-none');
        const state = String(status?.status || 'idle');
        if (state === 'pending') {
            document.getElementById('codexOAuthPending')?.classList.remove('d-none');
            const loginId = String(status.login_id || '');
            const link = document.getElementById('codexOAuthLink');
            if (link) link.href = status.verification_url || '#';
            const code = document.getElementById('codexOAuthCode');
            if (code) code.textContent = status.user_code || '';
            const qr = document.getElementById('codexOAuthQr');
            if (qr && loginId) {
                qr.src = `/api/codex/profiles/${encodeURIComponent(this.oauthProfile)}/oauth/qr?login_id=${encodeURIComponent(loginId)}`;
            }
            const seconds = Math.max(0, Number(status.expires_in || 0));
            const countdown = document.getElementById('codexOAuthCountdown');
            if (countdown) countdown.textContent = `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')} 后过期`;
            this.oauthPollTimer = setTimeout(() => this.pollOAuth(), 1200);
            return;
        }
        clearTimeout(this.oauthPollTimer);
        this.oauthPollTimer = null;
        if (state === 'connected') {
            document.getElementById('codexOAuthPending')?.classList.add('d-none');
            document.getElementById('codexOAuthConnected')?.classList.remove('d-none');
            const account = status.account || {};
            const accountLabel = [account.email, account.plan_type].filter(Boolean).join(' · ') || 'ChatGPT 账号';
            const accountElement = document.getElementById('codexOAuthAccount');
            if (accountElement) accountElement.textContent = accountLabel;
            const subtitle = document.getElementById('codexOAuthSubtitle');
            if (subtitle && this.oauthSetupDraft) {
                subtitle.textContent = `${this.oauthProfile} · 登录完成，请选择账号可用配置`;
            }
            this.oauthModels = Array.isArray(status.models) ? status.models : [];
            const editingProfile = this.oauthEditingProfile
                ? this.profiles.find(item => item.name === this.oauthProfile)
                : null;
            const configuredModelId = String(editingProfile?.model || '');
            const hasConfiguredModel = this.oauthModels.some(model => model.id === configuredModelId);
            const select = document.getElementById('codexOAuthModel');
            if (select) {
                select.innerHTML = this.oauthModels.map(model => `<option value="${this.escape(model.id)}" ${model.is_default ? 'selected' : ''}>${this.escape(model.display_name || model.id)} · ${this.escape(model.id)}</option>`).join('');
                if (hasConfiguredModel) select.value = configuredModelId;
                select.disabled = !this.oauthModels.length;
            }
            this.syncOAuthModelConfig({ preserveProfile: hasConfiguredModel });
            const finish = document.getElementById('codexOAuthFinish');
            finish?.classList.remove('d-none');
            if (finish) finish.disabled = !this.oauthModels.length;
            const cancel = document.getElementById('codexOAuthCancel');
            if (cancel) cancel.textContent = this.oauthSetupDraft
                ? '放弃创建'
                : (this.oauthEditingProfile ? '取消' : '稍后使用');
            return;
        }
        this.showOAuthError(status?.error || (state === 'expired' ? '授权已过期，请重新发起登录。' : 'ChatGPT 授权未完成。'));
    },

    async pollOAuth() {
        if (!this.oauthProfile) return;
        const requestId = this.oauthRequestId;
        const profileName = this.oauthProfile;
        try {
            const status = await API.codexProfiles.getOAuth(profileName);
            if (requestId !== this.oauthRequestId) return;
            this.renderOAuthStatus(status);
        } catch (error) {
            if (requestId !== this.oauthRequestId) return;
            this.showOAuthError(error.message);
        }
    },

    showOAuthError(message) {
        clearTimeout(this.oauthPollTimer);
        this.oauthPollTimer = null;
        document.getElementById('codexOAuthLoading')?.classList.add('d-none');
        const alert = document.getElementById('codexOAuthAlert');
        if (alert) {
            alert.textContent = message || 'ChatGPT 授权失败';
            alert.classList.remove('d-none');
        }
        const cancel = document.getElementById('codexOAuthCancel');
        if (cancel) cancel.textContent = '关闭';
    },

    async copyOAuthCode() {
        const code = document.getElementById('codexOAuthCode')?.textContent || '';
        if (!code) return;
        try {
            await navigator.clipboard.writeText(code);
            UI.showSuccess('验证码已复制');
        } catch (error) {
            UI.showError('复制失败，请手动输入验证码');
        }
    },

    syncOAuthModelConfig({ preserveProfile = false } = {}) {
        const modelId = document.getElementById('codexOAuthModel')?.value || '';
        const model = this.oauthModels.find(item => item.id === modelId) || {};
        const efforts = Array.isArray(model.supported_reasoning_efforts)
            ? model.supported_reasoning_efforts.filter(Boolean)
            : [];
        const defaultEffort = efforts.includes(model.default_reasoning_effort)
            ? model.default_reasoning_effort
            : (efforts[0] || model.default_reasoning_effort || 'high');
        const editingProfile = preserveProfile && this.oauthEditingProfile
            ? this.profiles.find(item => item.name === this.oauthProfile)
            : null;
        const configuredEffort = String(editingProfile?.reasoning_effort || '');
        const selectedEffort = configuredEffort && (!efforts.length || efforts.includes(configuredEffort))
            ? configuredEffort
            : defaultEffort;
        const reasoning = document.getElementById('codexOAuthReasoning');
        if (reasoning) {
            const values = efforts.length ? efforts : [selectedEffort];
            reasoning.innerHTML = values.map(value => `<option value="${this.escape(value)}">${this.escape(value)}</option>`).join('');
            reasoning.value = selectedEffort;
            reasoning.disabled = !modelId;
        }
        const contextWindow = Number(model.context_window || 0);
        const context = document.getElementById('codexOAuthContextWindow');
        if (context) context.value = contextWindow >= 4096
            ? `${UI.formatNumber(contextWindow)} tokens`
            : '由 Codex 账号配置决定';
        const capabilities = [];
        if ((model.input_modalities || []).includes('image')) capabilities.push('图片输入');
        if (model.supports_web_search) capabilities.push('原生 Web 搜索');
        const capabilityElement = document.getElementById('codexOAuthCapabilities');
        if (capabilityElement) capabilityElement.textContent = capabilities.length
            ? `账号目录声明的能力：${capabilities.join(' · ')}`
            : '账号目录未声明额外能力。';
        const description = document.getElementById('codexOAuthModelDescription');
        if (description) description.textContent = model.description
            || '模型来自当前账号的 Codex 目录。';
    },

    async cancelOAuth() {
        ++this.oauthRequestId;
        clearTimeout(this.oauthPollTimer);
        this.oauthPollTimer = null;
        const profileName = this.oauthProfile;
        const setupDraft = this.oauthSetupDraft;
        const loading = !document.getElementById('codexOAuthLoading')?.classList.contains('d-none');
        const pending = !document.getElementById('codexOAuthPending')?.classList.contains('d-none')
            || (loading && this.oauthAuthSource !== 'local_cache');
        if (profileName) {
            try {
                if (setupDraft) {
                    await API.codexProfiles.cancelSetup(profileName);
                } else if (pending && !this.oauthEditingProfile) {
                    await API.codexProfiles.cancelOAuth(profileName);
                }
            } catch (error) {
                if (setupDraft) {
                    this.showOAuthError(`清理未完成的 Profile 失败：${error.message}`);
                    return;
                }
                // The app-server may already have completed or expired the login.
            }
        }
        this.oauthSetupDraft = false;
        this.oauthEditingProfile = false;
        this.oauthProfile = '';
        bootstrap.Modal.getInstance(document.getElementById('codexOAuthModal'))?.hide();
        await this.load();
    },

    async closeOAuth() {
        await this.cancelOAuth();
    },

    async finishOAuth() {
        const profileName = this.oauthProfile;
        const editingConfiguration = this.oauthEditingProfile;
        const modelId = document.getElementById('codexOAuthModel')?.value || '';
        const button = document.getElementById('codexOAuthFinish');
        if (!profileName || !modelId) {
            this.showOAuthError('当前账号没有返回可用的 Codex 模型。');
            return;
        }
        const model = this.oauthModels.find(item => item.id === modelId) || {};
        const payload = {
            model: modelId,
            reasoning_effort: document.getElementById('codexOAuthReasoning')?.value || model.default_reasoning_effort || 'high',
            model_verbosity: document.getElementById('codexOAuthVerbosity')?.value || 'inherit',
            fast_mode: Boolean(document.getElementById('codexOAuthFastMode')?.checked),
            make_default: Boolean(document.getElementById('codexOAuthMakeDefault')?.checked)
        };
        if (Number(model.context_window || 0) >= 4096) payload.context_window = Number(model.context_window);
        payload.supports_vision = (model.input_modalities || []).includes('image');
        // Missing model metadata must not clear an existing capability setting.
        if (typeof model.supports_web_search === 'boolean') {
            payload.supports_web_search = model.supports_web_search;
        }
        if (button) button.disabled = true;
        try {
            let result = null;
            if (this.oauthSetupDraft) {
                result = await API.codexProfiles.finalizeSetup(profileName, {
                    model: payload.model,
                    reasoning_effort: payload.reasoning_effort,
                    model_verbosity: payload.model_verbosity,
                    fast_mode: payload.fast_mode,
                    make_default: payload.make_default
                });
            } else {
                await API.codexProfiles.update(profileName, payload);
            }
            await API.aiProfiles.syncCodex(profileName);
            if (payload.make_default) await API.aiProfiles.setDefault(profileName);
            const madeDefault = payload.make_default
                || result?.default_profile_id === profileName;
            this.oauthSetupDraft = false;
            this.oauthEditingProfile = false;
            this.oauthProfile = '';
            bootstrap.Modal.getInstance(document.getElementById('codexOAuthModal'))?.hide();
            UI.showSuccess(editingConfiguration
                ? '官方 Codex Profile 已更新'
                : (madeDefault ? 'ChatGPT 已连接并设为默认 Profile' : 'ChatGPT Profile 已创建'));
            await this.load();
        } catch (error) {
            this.showOAuthError(error.message);
        } finally {
            if (button) button.disabled = false;
        }
    }
};
