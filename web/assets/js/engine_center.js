/** Engine-specific actions inside the shared Profile and task components. */
const EngineCenter = {
    loginTimer: null,
    loginRequest: 0,
    escape(value) { return UI.escapeHtml(String(value ?? '')); },

    setProfileEngine(engine, { refresh = true } = {}) {
        document.getElementById('aiProfileEngine').value = engine;
        const form = document.getElementById('codexProfileForm');
        CodexCenter.showAntigravityProfileFields(engine === 'antigravity');
        if (engine === 'antigravity') return;
        const geminiChoice = document.getElementById('codexGeminiSource');
        geminiChoice.classList.toggle('d-none', engine === 'opencode');
        const geminiRadio = geminiChoice.querySelector('input');
        if (engine === 'opencode' && geminiRadio.checked) {
            form.querySelector('[name="profile_source"][value="oauth"]').checked = true;
        }
        document.getElementById('codexProfileFields').disabled = false;
        document.getElementById('codexProfileFields').classList.remove('d-none');
        CodexCenter.catalogProviders = [];
        CodexCenter.profileCatalogModels = [];
        ++CodexCenter.profileCatalogRequestId;
        const effort = form.elements.reasoning_effort;
        let automatic = effort.querySelector('[data-opencode-default]');
        if (engine === 'opencode' && !automatic) {
            automatic = new Option('跟随模型默认', 'default'); automatic.dataset.opencodeDefault = 'true'; effort.prepend(automatic);
        } else if (engine !== 'opencode') automatic?.remove();
        if (refresh && !CodexCenter.editingProfile) effort.value = engine === 'opencode' ? 'default' : 'high';
        if (refresh) void CodexCenter.setProfileSource(CodexCenter.getProfileSource());
    },

    updateProfileFields() {
        const form = document.getElementById('codexProfileForm');
        const opencode = CodexCenter.getProfileEngine() === 'opencode';
        const source = CodexCenter.getProfileSource();
        const oauth = source === 'oauth';
        const gemini = source === 'gemini';
        const editing = Boolean(CodexCenter.editingProfile);
        document.getElementById('codexLocalAuthChoice')?.classList.toggle('d-none', opencode);
        if (opencode) form.querySelector('[name="auth_source"][value="device_code"]').checked = true;
        document.getElementById('profileAuthSourceHint').textContent = opencode
            ? '扫码完成 OpenCode 独立授权，随后选择此账号可用的模型。' : '导入只会复制文件型登录缓存到此 Profile，不会移动或退出本机 Codex 账号。';
        document.getElementById('profileOAuthSourceHint').textContent = opencode ? '扫码连接 ChatGPT 账号' : '导入本机登录或扫码连接';
        document.getElementById('profileManualSourceHint').textContent = opencode ? '配置接口地址、协议和 API Key' : '直接配置 Responses 兼容接口';
        document.getElementById('profileBaseUrlLabel').textContent = opencode ? 'API Base URL' : 'Responses API Base URL';
        document.getElementById('profileProtocolHint').textContent = opencode
            ? '目录会回填接口与协议，也可以按供应商文档调整。' : '目录只负责快速选型；接口本身必须兼容 OpenAI Responses API。';
        const contextHint = document.getElementById('profileContextWindowHint');
        if (contextHint) contextHint.textContent = opencode
            ? '用于此 Profile 的上下文窗口，不会改变供应商的硬限制；每轮按聊天历史建立上下文。'
            : '官方登录和 API 均生效；自动压缩阈值为此值的 90%。运行时可用窗口可能扣除预留空间。';
        const protocol = document.getElementById('opencodeProfileProtocol');
        protocol.disabled = !opencode || oauth;
        protocol.closest('.opencode-protocol-field').classList.toggle('d-none', !opencode || oauth);
        for (const name of ['model_verbosity', 'fast_mode']) {
            const input = form.elements[name]; input.disabled = opencode;
            input.closest('.codex-profile-final-config-field').classList.toggle('d-none', opencode || (oauth && !editing));
        }
        form.elements.supports_vision.disabled = opencode;
        form.elements.supports_vision.closest('label').classList.toggle('d-none', opencode);
        form.elements.supports_web_search.disabled = opencode || gemini;
        form.elements.supports_web_search.closest('label').classList.toggle('d-none', opencode || gemini);
        if (gemini) {
            for (const name of ['model_verbosity', 'fast_mode']) {
                const input = form.elements[name];
                input.disabled = true;
                input.closest('.codex-profile-final-config-field').classList.add('d-none');
            }
        }
        form.elements.reasoning_effort.disabled = opencode && !oauth && protocol.value === 'anthropic';
        if (opencode) {
            document.getElementById('codexProfileApiKeyHint').textContent = editing
                ? '留空保留当前 API Key；更换密钥后会重新验证连接。' : 'API Key 保存在此 OpenCode Profile 的私有目录，不会返回页面。';
            document.getElementById('saveCodexProfileButton').textContent = editing ? '保存并验证' : oauth ? '下一步' : '创建并验证';
        }
    },

    syncProtocol() {
        const form = document.getElementById('codexProfileForm');
        if (CodexCenter.getProfileEngine() !== 'opencode') return;
        form.elements.reasoning_effort.value = 'default';
        this.updateProfileFields();
    },

    async saveProfile() {
        const form = document.getElementById('codexProfileForm');
        if (!form.reportValidity()) return;
        const source = CodexCenter.getProfileSource();
        const oauth = source === 'oauth';
        const payload = { name: form.elements.name.value.trim(), auth_type: oauth ? 'chatgpt' : 'api_key', source,
            model: oauth ? '' : form.elements.model.value.trim(),
            reasoning_effort: oauth ? 'high' : form.elements.reasoning_effort.value || 'default',
            provider_name: oauth ? '' : form.elements.provider_name.value.trim(),
            catalog_provider: source === 'catalog' ? document.getElementById('codexProfileCatalogProvider').value : '',
            protocol: document.getElementById('opencodeProfileProtocol').value,
            base_url: oauth ? '' : form.elements.base_url.value.trim(), api_key: oauth ? '' : form.elements.api_key.value,
            context_window: oauth ? null : Number(form.elements.context_window.value || 128000), supports_vision: !oauth && !form.elements.supports_vision.disabled && form.elements.supports_vision.checked };
        const makeDefault = form.elements.make_default.checked;
        const editing = Boolean(CodexCenter.editingProfile);
        const button = document.getElementById('saveCodexProfileButton');
        button.disabled = true;
        let saved = false;
        try {
            if (editing) await API.request(`/api/ai/profiles/opencode/${encodeURIComponent(payload.name)}`, {
                method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
            });
            else await API.post('/api/ai/profiles/opencode', payload);
            saved = true;
            form.elements.api_key.value = '';
            payload.api_key = '';
            button.disabled = false;
            const element = document.getElementById('codexProfileModal');
            const hidden = new Promise(resolve => element.addEventListener('hidden.bs.modal', resolve, { once: true }));
            bootstrap.Modal.getInstance(element).hide();
            await hidden;
            await CodexCenter.load();
            if (oauth) await this.login(payload.name, makeDefault);
            else await this.verify(payload.name, makeDefault);
        } catch (error) { UI.showError(`保存 Profile 失败：${error.message}`); }
        finally {
            if (!saved) { button.disabled = false; form.elements.api_key.value = ''; }
        }
    },

    connectionModal(profileId, makeDefault) {
        clearTimeout(this.loginTimer);
        const request = ++this.loginRequest;
        let element = document.getElementById('aiProfileConnectionModal');
        if (!element) {
            element = document.createElement('div');
            element.id = 'aiProfileConnectionModal';
            element.className = 'modal fade';
            element.tabIndex = -1;
            element.setAttribute('aria-labelledby', 'aiProfileConnectionTitle');
            element.innerHTML = `<div class="modal-dialog modal-dialog-centered"><div class="modal-content">
                <div class="modal-header"><div><h5 class="modal-title" id="aiProfileConnectionTitle">连接 OpenCode</h5><p class="modal-subtitle mb-0" data-connection-profile></p></div><button class="btn-close" type="button" data-bs-dismiss="modal" aria-label="关闭"></button></div>
                <div class="modal-body"><div class="ai-connection-status" data-connection-status role="status" aria-live="polite"></div><div data-connection-code-box class="mt-3 d-none"><div class="small text-muted mb-1">授权码（点击复制）</div><button type="button" class="codex-oauth-code fs-4" data-connection-code title="点击复制授权码"></button></div><div data-connection-link class="mt-3"></div><div data-connection-models class="mt-3"></div></div>
                <div class="modal-footer"><button class="btn btn-outline-secondary" type="button" data-connection-login>重新登录</button><button class="btn btn-outline-primary" type="button" data-connection-verify>重试验证</button><button class="btn btn-secondary" type="button" data-bs-dismiss="modal">关闭</button></div>
            </div></div>`;
            document.body.appendChild(element);
            element.querySelector('[data-connection-code]').onclick = async event => {
                const code = event.currentTarget.textContent;
                if (!code) return;
                try { await navigator.clipboard.writeText(code); UI.showSuccess('授权码已复制'); }
                catch (_) { UI.showError('复制失败，请手动输入上方授权码'); }
            };
            element.addEventListener('hidden.bs.modal', () => {
                ++this.loginRequest; clearTimeout(this.loginTimer);
                element.querySelector('[data-connection-code]').textContent = '';
                element.querySelector('[data-connection-code-box]').classList.add('d-none');
            });
        }
        element.querySelectorAll('[data-connection-login], [data-connection-verify]').forEach(button => { button.disabled = false; });
        element.querySelector('[data-connection-verify]').classList.remove('d-none');
        element.querySelector('[data-connection-profile]').textContent = profileId;
        element.querySelector('[data-connection-code]').textContent = '';
        element.querySelector('[data-connection-code-box]').classList.add('d-none');
        element.querySelector('[data-connection-link]').replaceChildren();
        element.querySelector('[data-connection-models]').replaceChildren();
        const apiProfile = CodexCenter.profiles.find(profile => profile.name === profileId)?.auth_type === 'api_key';
        element.querySelector('[data-connection-login]').classList.toggle('d-none', apiProfile);
        element.querySelector('[data-connection-login]').onclick = () => this.login(profileId, makeDefault);
        element.querySelector('[data-connection-verify]').onclick = () => this.verify(profileId, makeDefault);
        bootstrap.Modal.getOrCreateInstance(element).show();
        return { element, request, status: element.querySelector('[data-connection-status]') };
    },

    async login(profileId, makeDefault = false) {
        const view = this.connectionModal(profileId, makeDefault);
        view.status.textContent = '正在启动 OpenCode 授权…';
        view.element.querySelector('[data-connection-verify]').classList.add('d-none');
        const update = async status => {
            if (view.request !== this.loginRequest) return;
            if (status.status === 'connected') { await this.configureModels(profileId, makeDefault); return; }
            if (status.status !== 'waiting') {
                view.element.querySelector('[data-connection-code]').textContent = '';
                view.element.querySelector('[data-connection-code-box]').classList.add('d-none');
                view.status.textContent = '登录未完成，请重新登录。';
                return;
            }
            const code = String(status.user_code || '');
            view.element.querySelector('[data-connection-code]').textContent = code;
            view.element.querySelector('[data-connection-code-box]').classList.toggle('d-none', !code);
            view.status.textContent = code
                ? (status.url ? '请扫码或打开授权页面，输入下方授权码。' : '授权码已就绪，正在获取授权地址…')
                : (status.url ? '授权地址已就绪，正在等待授权码…' : '正在获取授权信息…');
            const box = view.element.querySelector('[data-connection-link]');
            box.replaceChildren();
            if (status.url) {
                const url = new URL(status.url);
                if (url.protocol === 'https:' && ['auth.openai.com', 'chatgpt.com'].includes(url.hostname)) {
                    const link = document.createElement('a');
                    link.href = url.href; link.target = '_blank'; link.rel = 'noopener';
                    const frame = document.createElement('div'); frame.className = 'codex-oauth-qr-frame mx-auto mb-3';
                    const qr = document.createElement('img'); qr.alt = 'OpenCode 授权二维码';
                    qr.src = `/api/ai/profiles/opencode/${encodeURIComponent(profileId)}/login/qr?v=${encodeURIComponent(status.started || '')}`;
                    qr.onerror = () => frame.remove(); frame.appendChild(qr); box.appendChild(frame);
                    link.className = 'btn btn-primary'; link.textContent = '打开授权页面'; box.appendChild(link);
                }
            }
            this.loginTimer = setTimeout(async () => {
                try { await update(await API.get(`/api/engines/profiles/${encodeURIComponent(profileId)}/login`)); }
                catch (error) { if (view.request === this.loginRequest) view.status.textContent = error.message; }
            }, 2000);
        };
        try { await update(await API.post(`/api/engines/profiles/${encodeURIComponent(profileId)}/login`, {})); }
        catch (error) { if (view.request === this.loginRequest) view.status.textContent = error.message; }
    },

    async configureModels(profileId, makeDefault = false) {
        const view = this.connectionModal(profileId, makeDefault);
        view.status.textContent = '正在读取此账号可用的模型…';
        view.element.querySelector('[data-connection-verify]').classList.add('d-none');
        try {
            const inventory = await API.get(`/api/ai/profiles/opencode/${encodeURIComponent(profileId)}/models`);
            if (view.request !== this.loginRequest) return;
            if (!inventory.authenticated || !inventory.models?.length) throw new Error('尚未读取到已登录账号的模型，请重新登录后重试。');
            const esc = value => this.escape(value);
            const box = view.element.querySelector('[data-connection-models]');
            box.innerHTML = `<label class="form-label" for="aiConnectedModel">模型</label><select class="form-select mb-3" id="aiConnectedModel">${inventory.models.map(model => `<option value="${esc(model.id)}">${esc(model.name || model.id)}</option>`).join('')}</select>
                <label class="form-label" for="aiConnectedEffort">推理强度</label><select class="form-select mb-3" id="aiConnectedEffort"></select>
                <label class="form-label" for="aiConnectedContextWindow">上下文窗口（Token）</label><input class="form-control" id="aiConnectedContextWindow" type="number" min="4096" max="10000000" placeholder="跟随模型默认"><div class="form-text mb-3">留空跟随模型默认。设置会传入 OpenCode，不会改变供应商的硬限制；每轮按聊天历史建立上下文。</div>
                <label class="form-check form-switch mb-3"><input class="form-check-input" type="checkbox" data-connected-default ${makeDefault ? 'checked' : ''}><span class="form-check-label">设为默认 Profile</span></label>
                <button class="btn btn-primary" type="button" data-connected-save>保存并验证</button>`;
            const select = box.querySelector('#aiConnectedModel');
            const effort = box.querySelector('#aiConnectedEffort');
            const current = CodexCenter.profiles.find(profile => profile.name === profileId);
            const contextWindow = box.querySelector('#aiConnectedContextWindow');
            contextWindow.value = current?.context_window || '';
            if (inventory.models.some(model => model.id === current?.model)) select.value = current.model;
            const update = () => {
                const model = inventory.models.find(model => model.id === select.value);
                const variants = model?.variants?.length ? model.variants : ['default'];
                effort.replaceChildren(...variants.map(value => new Option(value === 'default' ? '跟随模型默认' : value, value)));
                if (variants.includes(current?.reasoning_effort)) effort.value = current.reasoning_effort;
                else if (variants.includes('high')) effort.value = 'high';
            };
            select.addEventListener('change', update); update();
            view.status.textContent = '账号已连接，选择模型后完成配置。';
            box.querySelector('[data-connected-save]').onclick = async event => {
                if (!contextWindow.reportValidity()) return;
                event.target.disabled = true;
                try {
                    await API.request(`/api/ai/profiles/opencode/${encodeURIComponent(profileId)}`, {
                        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({name: profileId, auth_type: 'chatgpt', source: 'oauth', model: select.value, reasoning_effort: effort.value, context_window: contextWindow.value ? Number(contextWindow.value) : null})
                    });
                    await this.verify(profileId, box.querySelector('[data-connected-default]').checked);
                } catch (error) { view.status.textContent = error.message; event.target.disabled = false; }
            };
        } catch (error) { if (view.request === this.loginRequest) view.status.textContent = error.message; }
    },

    async verify(profileId, makeDefault = false) {
        const view = this.connectionModal(profileId, makeDefault);
        view.status.textContent = '正在验证连接，将执行一次简短的模型调用…';
        const buttons = view.element.querySelectorAll('[data-connection-login], [data-connection-verify]');
        buttons.forEach(button => { button.disabled = true; });
        try {
            const listing = await API.aiProfiles.list();
            const profile = listing.profiles.find(item => item.name === profileId && item.engine === 'opencode');
            if (!profile) throw new Error('Profile 不存在或已停用');
            const result = await API.post(`/api/engines/profiles/${encodeURIComponent(profileId)}/test`, {
                model: profile.model, reasoning_effort: profile.reasoning_effort, mode: 'tools'
            });
            if (view.request !== this.loginRequest) return;
            if (result.status !== 'verified') throw new Error(result.message || '连接未通过验证，请检查登录状态和模型配置后重试。');
            if (makeDefault) await API.aiProfiles.setDefault(profileId);
            view.status.textContent = makeDefault ? '连接成功，已设为默认 Profile。' : '连接成功，可以在 Profile 卡片或聊天设置中选择使用。';
            await CodexCenter.load();
        } catch (error) { if (view.request === this.loginRequest) view.status.textContent = error.message; }
        finally { if (view.request === this.loginRequest) buttons.forEach(button => { button.disabled = false; }); }
    },

    async retire(profileId) {
        if (!await UI.confirm(`停用 Profile “${profileId}”？已接受的任务会保留原配置；绑定此 Profile 的聊天需要重新选择。`, {
            title: '停用 OpenCode Profile', confirmText: '停用', variant: 'danger'
        })) return;
        try {
            await API.delete(`/api/ai/profiles/opencode/${encodeURIComponent(profileId)}`);
            await CodexCenter.load();
            UI.showSuccess('Profile 已停用');
        } catch (error) { UI.showError(error.message); }
    },

    renderInteraction(item, submit) {
        const esc = value => this.escape(value);
        const form = document.createElement('form');
        form.className = 'border rounded p-3 my-2';
        if (item.kind === 'permission') {
            const { title, tool_kind, locations, options, workflow_script, artifact_path } = item.data;
            form.innerHTML = `<strong>${esc(title || 'Antigravity 请求权限')}</strong>
                <div class="text-body-secondary small">${[tool_kind, ...locations].filter(Boolean).map(esc).join('<br>')}</div>
                ${artifact_path ? `<div class="mt-2">任务正常结束后发送工作区文件</div><div class="small text-break">${esc(artifact_path)}</div>` : ''}
                ${workflow_script ? `<div class="mt-2">核对原生工作流脚本</div><pre class="border rounded p-2 small text-wrap">${esc(workflow_script)}</pre>` : ''}
                <div class="d-flex flex-wrap gap-2 mt-2">${options.map((option, index) =>
                    `<button type="button" class="btn btn-sm ${option.kind === 'allow_once' ? 'btn-outline-primary' : 'btn-outline-secondary'}" data-choice="${index}">${esc(option.name || (option.kind === 'allow_once' ? '允许一次' : '拒绝'))}</button>`).join('')}
                    <button type="button" class="btn btn-sm btn-outline-secondary" data-dismiss-request>取消请求</button></div>`;
            form.querySelectorAll('[data-choice]').forEach(button => {
                button.onclick = () => submit(form, item.id, options[Number(button.dataset.choice)].id);
            });
        } else if (item.kind === 'url') {
            const {host, url, message} = item.data;
            form.innerHTML = `<strong>Antigravity 请求打开外部页面</strong>
                <div class="mt-2 text-break">目标 <strong>${esc(host)}</strong></div>
                <div class="small text-break">${esc(url)}</div>
                ${host.includes('xn--') ? '<div class="small text-warning-emphasis">此域名使用 Punycode，请核对目标。</div>' : ''}
                ${message ? `<p class="mt-2 mb-0 small text-break">${esc(message)}</p>` : ''}
                <div class="d-flex flex-wrap gap-2 mt-2">
                    <button type="button" class="btn btn-sm btn-outline-primary" data-consent-url>同意打开</button>
                    <button type="button" class="btn btn-sm btn-outline-secondary" data-decline-request>拒绝</button>
                    <button type="button" class="btn btn-sm btn-outline-secondary" data-dismiss-request>取消请求</button>
                </div>`;
            form.querySelector('[data-consent-url]').onclick = () => submit(form, item.id, '打开', url);
            form.querySelector('[data-decline-request]').onclick = () => submit(form, item.id, '拒绝');
        } else {
            const schema = item.data.schema;
            const fields = Object.entries(schema.properties);
            form.innerHTML = `<strong class="text-break">${esc(item.data.message || 'Antigravity 等待回答')}</strong>`;
            const controls = fields.map(([name, rules]) => {
                const label = document.createElement('label');
                label.className = 'd-block mt-2';
                label.textContent = rules.title || name;
                const multiple = rules.type === 'array';
                const choiceRules = multiple ? rules.items : rules;
                const choices = choiceRules.enum || (rules.type === 'boolean' ? [true, false] : null);
                const input = document.createElement(choices ? 'select' : 'input');
                input.className = choices ? 'form-select form-select-sm' : 'form-control form-control-sm';
                const required = schema.required.includes(name);
                input.required = required && (!multiple || rules.minItems > 0);
                if (choices) {
                    if (multiple) {
                        label.textContent += '（可多选）';
                        input.multiple = true;
                        input.size = Math.min(choices.length, 5);
                    } else input.add(new Option('请选择', ''));
                    choices.forEach((value, index) => input.add(new Option(choiceRules.enumNames?.[index] || String(value), String(index))));
                } else if (rules.type === 'number' || rules.type === 'integer') {
                    input.type = 'number';
                    input.step = rules.type === 'integer' ? '1' : 'any';
                    if (rules.minimum !== undefined) input.min = rules.minimum;
                    if (rules.maximum !== undefined) input.max = rules.maximum;
                } else {
                    if (rules.maxLength !== undefined) input.maxLength = Math.max(0, Math.min(4096, rules.maxLength));
                    if (rules.minLength !== undefined) input.minLength = Math.max(0, Math.min(4096, rules.minLength));
                }
                label.append(input);
                if (rules.description) {
                    const help = document.createElement('small');
                    help.className = 'text-body-secondary';
                    help.textContent = rules.description;
                    label.append(help);
                }
                form.append(label);
                return { name, input, rules, choices, required };
            });
            form.insertAdjacentHTML('beforeend', '<div class="d-flex flex-wrap gap-2 mt-2"><button type="submit" class="btn btn-sm btn-primary">提交</button><button type="button" class="btn btn-sm btn-outline-secondary" data-decline-request>拒绝</button><button type="button" class="btn btn-sm btn-outline-secondary" data-dismiss-request>取消请求</button></div>');
            form.onsubmit = event => {
                event.preventDefault();
                const values = controls.map(({name, input, rules, choices, required}) => {
                    if (input.multiple) {
                        const selected = Array.from(input.selectedOptions, option => choices[Number(option.value)]);
                        return [name, required || selected.length ? selected : undefined];
                    }
                    if (input.value === '') return [name, undefined];
                    return [name, choices ? choices[Number(input.value)] : rules.type === 'string' ? input.value : input.valueAsNumber];
                });
                const answer = Object.fromEntries(values.filter(([, value]) => value !== undefined));
                submit(form, item.id, answer);
            };
            form.querySelector('[data-decline-request]').onclick = () => submit(form, item.id, '拒绝');
        }
        form.querySelector('[data-dismiss-request]').onclick = () => submit(form, item.id, '取消');
        return form;
    },

    watchInteractions(modal, runId, detail, updateSummary) {
        const root = modal.querySelector('[data-native-interactions]');
        const list = root.querySelector('[data-request-list]');
        const status = root.querySelector('[data-request-status]');
        const externalLinks = root.querySelector('[data-external-links]');
        const externalStatus = root.querySelector('[data-external-status]');
        const teamworkProgress = root.querySelector('[data-teamwork-progress]');
        const phase = root.querySelector('[data-native-phase]');
        const deadline = root.querySelector('[data-native-deadline]');
        const quota = root.querySelector('[data-native-quota]');
        const artifacts = root.querySelector('[data-native-artifacts]');
        const recoverArtifacts = artifacts.querySelector('button');
        const reconcileDelivery = root.querySelector('[data-reconcile-delivery]');
        const contextUsage = root.querySelector('[data-native-context]');
        const commands = root.querySelector('[data-native-commands]');
        const children = root.querySelector('[data-native-children]');
        const cancel = root.querySelector('[data-cancel-run]');
        const supplement = root.querySelector('[data-native-supplement]');
        const supplementStatus = root.querySelector('[data-supplement-status]');
        const reclaim = root.querySelector('[data-reclaim-scope]');
        const sessionChoices = root.querySelector('[data-resolve-session]');
        const resetSession = root.querySelector('[data-reset-native-session]');
        const labels = { active: '执行中', background: '后台执行', waiting_input: '等待回答', quiescing: '等待尾部事件', cancelling: '正在取消',
            closing: '正在关闭', completed: '已完成', cancelled: '已取消', failed: '失败', interrupted_unknown: '结果待核对' };
        const route = `/api/engines/runs/${encodeURIComponent(runId)}`;
        const local = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname);
        let stopped = false;
        let timer;
        let currentDetail = detail;
        let interactionAccess = local;
        let cancellationAccepted = false;
        const urlLinks = new Map();
        const canOpenUrls = () => interactionAccess && !cancellationAccepted
            && currentDetail.status === 'running' && !currentDetail.cancel_requested
            && !['closing', 'cancelling'].includes(currentDetail.native_run?.phase);
        const clearUrlLinks = () => {
            for (const link of urlLinks.values()) link.remove();
            urlLinks.clear();
        };
        let refreshing = false;
        const stop = () => {
            stopped = true;
            clearTimeout(timer);
            document.removeEventListener('visibilitychange', schedule);
            clearUrlLinks();
        };
        function schedule() {
            clearTimeout(timer);
            if (!root.isConnected) return stop();
            if (!stopped && !refreshing && !document.hidden) timer = setTimeout(refresh, 0);
        }
        modal.addEventListener('hide.bs.modal', stop, { once: true });
        const showTeamworkProgress = progress => {
            teamworkProgress.hidden = !progress?.text;
            teamworkProgress.querySelector('p').textContent = progress?.text || '';
        };
        const update = state => {
            currentDetail = state;
            updateSummary(state);
            const native = state.native_run;
            const phaseCode = native?.phase ?? state.status;
            if (state.attempts.some(attempt => attempt.result?.error_code === 'native_prompt_not_sent')) {
                phase.textContent = '原生 prompt 尚未发送';
            } else {
                phase.textContent = native?.awaiting_root_stop ? '等待原生根会话结束证据'
                    : native?.root_reported_background ? '根会话报告仍有后台活动'
                    : labels[phaseCode] || (phaseCode === 'queued' ? '排队中' : native?.phase ?? '等待启动');
            }
            const active = ['queued', 'preparing', 'running'].includes(state.status);
            reconcileDelivery.hidden = !local || state.status !== 'completed' || state.cancel_requested
                || !['uncertain', 'partial', 'sending', 'pending', 'failed'].includes(state.delivery_status);
            if (!canOpenUrls()) clearUrlLinks();
            const urlSteps = local ? native?.url_steps ?? [] : [];
            for (const step of urlSteps) {
                if (step.completed) {
                    urlLinks.get(step.id)?.remove();
                    urlLinks.delete(step.id);
                }
            }
            const completedSteps = urlSteps.filter(step => step.completed).length;
            const pendingSteps = urlSteps.length - completedSteps;
            const stepStatus = [
                completedSteps ? `${completedSteps} 项外部步骤已收到完成确认` : '',
                pendingSteps ? `${pendingSteps} 项外部步骤${canOpenUrls() ? '等待完成确认' : '未收到完成确认'}` : '',
            ].filter(Boolean).join(' · ');
            if (externalStatus.textContent !== stepStatus) externalStatus.textContent = stepStatus;
            deadline.textContent = active && Number.isFinite(state.deadline)
                ? `执行截止 ${new Date(state.deadline * 1000).toLocaleString()}` : '';
            const context = native?.context_usage;
            contextUsage.textContent = Number.isSafeInteger(context?.used) && Number.isSafeInteger(context?.size)
                ? `上下文 ${context.used.toLocaleString()} / ${context.size.toLocaleString()} Token` : '';
            const limited = state.attempts.find(attempt => attempt.result?.error_code === 'rate_limited')?.result;
            const retryAfter = limited?.retry_after_seconds;
            quota.textContent = !limited ? '' : Number.isFinite(retryAfter) && retryAfter > 0
                ? `Antigravity 订阅额度耗尽或服务限流。原生服务建议在收到限流后等待 ${retryAfter} 秒。`
                : 'Antigravity 订阅额度耗尽或服务限流，恢复时间未知。';
            const cooldown = state.native_cooldown;
            if (cooldown) {
                quota.textContent = Number.isFinite(cooldown.retry_at)
                    ? `同账号正在退避。按原生服务的等待提示，约 ${new Date(cooldown.retry_at * 1000).toLocaleString()} 后可继续派发。`
                    : '同账号正在退避，原生服务的恢复时间未知。';
            }
            const errors = state.attempts.map(attempt => attempt.result?.error_code);
            const nativeTerminalMessages = {
                native_policy_stop: 'Antigravity 原生策略终止了本轮任务。',
                native_max_tokens: 'Antigravity 达到本轮输出上限。',
                native_max_turn_requests: 'Antigravity 达到本轮模型请求上限。',
                native_refusal: 'Antigravity 拒绝继续本轮任务。',
            };
            const nativeTerminal = errors.find(error => Object.hasOwn(nativeTerminalMessages, error));
            if (errors.includes('auth_required')) {
                quota.textContent = '请在配置的 WSL 用户下运行 agy acp --login，然后在 AI 中心检查原生登录。';
            } else if (errors.includes('native_login_changed')) {
                quota.textContent = 'Antigravity 原生登录已重新核对，请重新提交这条任务。';
            } else if (errors.includes('native_account_cooldown')) {
                quota.textContent = '同账号进入退避，本次输入尚未发给模型。等待结束后请重新提交。';
            } else if (errors.includes('native_denial_unverified')) {
                quota.textContent = '已确认原生工具被拒绝。请在工作台核对本次会话结果。';
            } else if (nativeTerminal) {
                quota.textContent = nativeTerminalMessages[nativeTerminal];
            } else if (errors.some(error => ['antigravity_installation_blocked', 'worker_protocol', 'protocol_version',
                'protocol_error', 'session_capability', 'hook_protocol', 'hook_missing'].includes(error))) {
                quota.textContent = '此 Antigravity 安装的协议或 Hook 校验失败，已暂停派发。请切换到已验收的安装后重新提交。';
            } else if (errors.includes('antigravity_storage_paused')) {
                quota.textContent = 'Antigravity 存储或成果导出异常，已暂停新任务。请在原任务详情核对原文件并检查存储。';
            }
            const artifactState = state.native_artifacts;
            artifacts.hidden = !artifactState;
            artifacts.querySelector('p').textContent = !artifactState ? '' : artifactState.paused
                ? (artifactState.code === 'antigravity_disk_full' ? '存储写入失败，已暂停新任务。' : '成果导出失败，已暂停新任务。') +
                    (artifactState.pending_files ? `有 ${artifactState.pending_files} 个原文件待核对。` : '')
                : '已核对存储及原文件。此次核对未触发模型调用或微信发送。';
            recoverArtifacts.hidden = !local || !artifactState?.paused || active || (native && !native.writer_released);
            const fileLabels = { missing: '原文件不存在', changed: '原文件已变更', retained: '已保留', recovered: '已恢复副本' };
            artifacts.querySelector('ul').replaceChildren(...(artifactState?.files || []).map(file => {
                const item = document.createElement('li');
                item.textContent = `${file.name} · ${fileLabels[file.state] || file.state}`;
                if (local && file.transfer) {
                    const link = document.createElement('a');
                    link.href = `${route}/native-artifacts/${encodeURIComponent(file.transfer)}`;
                    link.textContent = '下载';
                    link.className = 'ms-2';
                    item.append(link);
                }
                return item;
            }));
            const names = native?.observed_commands ?? [];
            commands.hidden = !names.length;
            commands.querySelector('span').textContent = names.map(name => name === 'swarm' ? '/swarm（预览）' : `/${name}`).join(' · ');
            const observations = native?.observed_children ?? [];
            children.hidden = !observations.length;
            const childLabels = {idle: '报告空闲', busy: '报告非空闲', invoked: '开始执行', error: '报告错误',
                tool: '请求工具', tool_denied: '工具请求被拦截'};
            children.querySelector('ul').replaceChildren(...observations.map(observation => {
                const item = document.createElement('li');
                const model = observation.actual_model ? `最近报告的模型 ${observation.actual_model}` : '';
                item.textContent = [observation.id, childLabels[observation.observation], observation.tool, model].filter(Boolean).join(' · ');
                return item;
            }));
            cancel.hidden = !local || state.cancel_requested || !['queued', 'preparing', 'running'].includes(state.status);
            const recent = native?.latest_supplement;
            supplement.hidden = !local || state.cancel_requested || state.status !== 'running' || native?.awaiting_root_stop
                || !['active', 'background'].includes(native?.phase) || recent?.status === 'steer_submitted';
            supplementStatus.textContent = ({
                steer_submitted: '补充已提交，等待 Antigravity 处理。',
                steer_returned: recent?.reason === 'end_turn' ? 'Antigravity 已处理补充。' : '补充执行已停止。',
                steer_rejected: '当前有待回答事项，Antigravity 未接收补充。',
                steer_unknown: '补充执行情况待核对。'
            })[recent?.status] || '';
            const unknown = local && state.status === 'interrupted_unknown' && native?.phase === 'interrupted_unknown';
            reclaim.hidden = !unknown || native.writer_released;
            sessionChoices.hidden = !unknown || !native.writer_released || !native.session_resolution_pending;
            resetSession.hidden = !local || !native?.reset_from_run_id
                || ['queued', 'preparing', 'running'].includes(state.status);
            return !active;
        };
        let pendingSupplement;
        supplement.onsubmit = async event => {
            event.preventDefault();
            const field = supplement.querySelector('textarea');
            const button = supplement.querySelector('button');
            if (button.disabled || !field.value.trim()) return;
            if (pendingSupplement?.text !== field.value) {
                pendingSupplement = { text: field.value, request_id: crypto.randomUUID() };
            }
            field.disabled = button.disabled = true;
            try {
                await API.post(`${route}/native-supplement`, pendingSupplement);
                field.value = '';
                pendingSupplement = undefined;
                status.textContent = '已提交补充。';
            } catch (error) { status.textContent = error.message; }
            finally { field.disabled = button.disabled = false; }
        };
        const submit = async (form, id, answer, url) => {
            form.querySelectorAll('button').forEach(button => { button.disabled = true; });
            try {
                await API.post(`${route}/interactions/${encodeURIComponent(id)}`, { answer });
                if (stopped || !root.isConnected) return;
                form.remove();
                status.textContent = '已提交回答。';
                if (url && canOpenUrls() && !currentDetail.native_run?.url_steps?.some(step => step.id === id && step.completed)) {
                    const target = new URL(url);
                    if (target.protocol !== 'https:' || target.username || target.password) return;
                    const link = document.createElement('a');
                    link.href = target.href;
                    link.target = '_blank';
                    link.rel = 'noopener noreferrer';
                    link.className = 'd-block';
                    link.textContent = `打开 ${target.host}`;
                    urlLinks.get(id)?.remove();
                    urlLinks.set(id, link);
                    externalLinks.append(link);
                }
            } catch (error) {
                if (error.status === 403) {
                    interactionAccess = false;
                    clearUrlLinks();
                }
                status.textContent = error.message;
                form.querySelectorAll('button').forEach(button => { button.disabled = false; });
            }
        };
        cancel.onclick = async () => {
            cancel.disabled = true;
            try {
                await API.post(`${route}/cancel`, {});
                cancellationAccepted = true;
                clearUrlLinks();
                list.replaceChildren();
                status.textContent = '已请求取消，正在等待退出确认。';
            } catch (error) { status.textContent = error.message; cancel.disabled = false; }
        };
        reclaim.onclick = async () => {
            reclaim.disabled = true;
            try {
                await API.post(`${route}/native-scope/reclaim`, {});
                const state = await API.get(route);
                update(state);
                status.textContent = state.status === 'interrupted_unknown'
                    ? '已确认旧运行资源释放，执行结果仍待核对。' : '已确认旧运行资源释放。';
            } catch (error) { status.textContent = error.message; }
            finally { reclaim.disabled = false; }
        };
        recoverArtifacts.onclick = async () => {
            recoverArtifacts.disabled = true;
            try {
                const nativeArtifacts = await API.post(`${route}/native-artifacts/recover`, {});
                update({ ...currentDetail, native_artifacts: nativeArtifacts });
                status.textContent = '已保存成果核对记录。';
            } catch (error) { status.textContent = error.message; }
            finally { recoverArtifacts.disabled = false; }
        };
        reconcileDelivery.onclick = async () => {
            reconcileDelivery.disabled = true;
            try {
                const result = await API.post(`${route}/native-delivery/reconcile`, {});
                update({ ...currentDetail, delivery_status: result.delivery_status });
                status.textContent = result.delivery_status === 'sent' ? '已确认微信完整送达。'
                    : `已确认 ${result.confirmed_parts} / ${result.expected_parts} 项送达，其余待核对。`;
            } catch (error) { status.textContent = error.message; }
            finally { reconcileDelivery.disabled = false; }
        };
        resetSession.onclick = async () => {
            const lastRun = currentDetail.native_run?.reset_from_run_id;
            if (!lastRun || !await UI.confirm('下次消息将从新的 Antigravity 会话开始。', {
                title: '开启新会话', confirmText: '确认'
            })) return;
            resetSession.disabled = true;
            try {
                const native = await API.post(`${route}/native-session/reset`, { expected_last_run: lastRun });
                update({ ...currentDetail, native_run: native });
                status.textContent = '已保存。下次消息将开启新的原生会话。';
            } catch (error) { status.textContent = error.message; }
            finally { resetSession.disabled = false; }
        };
        sessionChoices.querySelectorAll('button').forEach(button => {
            button.onclick = async () => {
                const buttons = sessionChoices.querySelectorAll('button');
                buttons.forEach(item => { item.disabled = true; });
                try {
                    const native = await API.post(`${route}/native-session/resolve`, { choice: button.dataset.sessionChoice });
                    update({ ...currentDetail, native_run: native });
                    status.textContent = '已保存会话选择，下次发送消息时生效。';
                } catch (error) { status.textContent = error.message; }
                finally { buttons.forEach(item => { item.disabled = false; }); }
            };
        });
        const refresh = async () => {
            if (stopped || document.hidden || refreshing) return;
            if (!root.isConnected) return stop();
            refreshing = true;
            try {
                const state = await API.get(route);
                if (stopped || !root.isConnected) return;
                if (update(state)) {
                    list.replaceChildren();
                    showTeamworkProgress(null);
                    stop();
                    return;
                }
                if (!document.hidden && local && !cancellationAccepted) {
                    const { interactions, teamwork_progress: progress } = await API.get(`${route}/interactions`);
                    if (stopped || !root.isConnected) return;
                    if (!cancellationAccepted) {
                        interactionAccess = true;
                        showTeamworkProgress(progress);
                        for (const form of Array.from(list.children)) {
                            if (!interactions.some(item => item.id === form.dataset.requestId)) form.remove();
                        }
                        for (const item of interactions) {
                            if (Array.from(list.children).some(form => form.dataset.requestId === item.id)) continue;
                            const form = this.renderInteraction(item, submit);
                            form.dataset.requestId = item.id;
                            list.append(form);
                        }
                    }
                }
            } catch (error) {
                if ([403, 409].includes(error.status)) {
                    interactionAccess = false;
                    list.replaceChildren();
                    showTeamworkProgress(null);
                    clearUrlLinks();
                } else status.textContent = error.message;
            } finally {
                refreshing = false;
                if (!stopped && !document.hidden) timer = setTimeout(refresh, 1800);
            }
        };
        if (!update(detail)) {
            document.addEventListener('visibilitychange', schedule);
            schedule();
        }
    },

    async showRunDetails(runId, nativeRequestId = '') {
        try {
            const detail = await API.get(`/api/engines/runs/${encodeURIComponent(runId)}`);
            const esc = value => this.escape(value);
            let modal = document.getElementById('aiRunDetailModal');
            if (!modal) {
                modal = document.createElement('div'); modal.id = 'aiRunDetailModal'; modal.className = 'modal fade'; modal.tabIndex = -1;
                modal.setAttribute('aria-labelledby', 'aiRunDetailTitle');
                modal.innerHTML = `<div class="modal-dialog modal-lg modal-dialog-scrollable"><div class="modal-content"><div class="modal-header"><h5 class="modal-title" id="aiRunDetailTitle">任务过程</h5><button class="btn-close" type="button" data-bs-dismiss="modal" aria-label="关闭"></button></div><div class="modal-body"></div></div></div>`;
                document.body.appendChild(modal);
            }
            const statusLabels = { queued: '排队中', preparing: '准备输入', running: '运行中', completed: '已完成', skipped: '正常跳过', failed: '失败', cancelled: '已取消', interrupted_unknown: '结果待核对' };
            const deliveryLabels = { pending: '待交付', delivered: '已交付', sent: '已发送', partial: '已部分交付', uncertain: '送达待核对', failed: '交付失败', blocked: '已阻止交付', not_required: '无需交付' };
            const body = modal.querySelector('.modal-body');
            body.innerHTML = `<div class="codex-job-input-summary"><span>状态 <strong data-run-status></strong></span><span>交付 <strong data-run-delivery></strong></span><span>ID ${esc(runId.slice(0,12))}</span></div>
                <div class="codex-event-list" data-run-attempts></div>
                <div class="d-flex flex-wrap gap-2 mt-3" data-run-operations>${detail.operations.map(operation => `<button type="button" class="btn btn-sm btn-outline-secondary" data-operation="${esc(operation.operation_id)}">核对 ${esc(operation.kind)} · ${esc(operation.status)}</button>`).join('')}</div><div data-operation-detail class="mt-3 small" role="status"></div>`;
            const updateSummary = state => {
                body.querySelector('[data-run-status]').textContent = statusLabels[state.status] || state.status;
                body.querySelector('[data-run-delivery]').textContent = deliveryLabels[state.delivery_status] || state.delivery_status;
                body.querySelector('[data-run-attempts]').innerHTML = state.attempts.map(attempt => {
                    const candidate = state.route.candidates[attempt.candidate_index] || {};
                    const models = candidate.engine === 'antigravity'
                        ? `目标模型 ${candidate.model} · 实际根模型 ${attempt.result?.actual_model || '未知'}` : candidate.model;
                    return `<div class="codex-event"><div class="codex-event-head"><strong>${esc(({codex:'Codex',opencode:'OpenCode',api:'API',antigravity:'Antigravity'})[candidate.engine] || candidate.engine)} · ${esc(candidate.profile_id || 'API 模型')}</strong><span>${esc(statusLabels[attempt.status] || attempt.status)}</span></div><div class="codex-event-summary">${esc(models)}${attempt.result?.error_code ? ` · ${esc(attempt.result.error_code)}` : ''}</div></div>`;
                }).join('') || '<div class="codex-empty">任务尚未开始执行</div>';
            };
            if (detail.route.candidates[0]?.engine === 'antigravity') {
                modal.querySelector('.modal-body').insertAdjacentHTML('beforeend', '<section class="mt-3" data-native-interactions><div class="d-flex align-items-center gap-2"><strong>Antigravity</strong><span data-native-phase></span><button type="button" hidden class="btn btn-sm btn-outline-danger ms-auto" data-cancel-run>取消任务</button></div><button type="button" hidden class="btn btn-sm btn-outline-primary mt-2" data-reclaim-scope>检查并清理旧运行资源</button><div hidden class="mt-2" data-resolve-session><button type="button" class="btn btn-sm btn-outline-primary" data-session-choice="continue">下次沿用原会话</button> <button type="button" class="btn btn-sm btn-outline-secondary" data-session-choice="new_session">下次开启新会话</button></div><div data-request-list></div><div data-external-links class="small"></div><div data-external-status role="status" class="small"></div><div data-request-status role="status" class="small mt-2"></div></section>');
                modal.querySelector('[data-native-phase]').parentElement.insertAdjacentHTML('afterend', '<div class="small" data-native-deadline></div><div class="small" data-native-context></div><div class="small" data-native-quota role="status"></div>');
                modal.querySelector('[data-native-quota]').insertAdjacentHTML('afterend', '<section data-native-artifacts hidden class="small mt-2"><p class="mb-1"></p><ul class="mb-1"></ul><button type="button" class="btn btn-sm btn-outline-primary">核对并保存原成果</button></section>');
                modal.querySelector('[data-native-artifacts]').insertAdjacentHTML('afterend', '<button type="button" hidden class="btn btn-sm btn-outline-primary mt-2" data-reconcile-delivery>核对微信送达</button>');
                modal.querySelector('[data-request-list]').insertAdjacentHTML('beforebegin', '<form hidden class="mt-2" data-native-supplement><label class="form-label" for="antigravity-supplement">补充当前任务</label><textarea class="form-control" id="antigravity-supplement" rows="2" required maxlength="16384"></textarea><button type="submit" class="btn btn-sm btn-outline-primary mt-2">提交补充</button></form><div class="small mt-2" role="status" data-supplement-status></div>');
                modal.querySelector('[data-request-list]').insertAdjacentHTML('beforebegin', '<details class="small mt-2" hidden data-native-commands><summary>当前安装报告的原生命令</summary><span class="text-break"></span></details>');
                modal.querySelector('[data-request-list]').insertAdjacentHTML('beforebegin', '<details class="small mt-2" hidden data-native-children><summary>最近观察到的原生子任务</summary><ul class="mb-0"></ul></details>');
                modal.querySelector('[data-request-list]').insertAdjacentHTML('beforebegin', '<details class="small mt-2" open hidden data-teamwork-progress><summary>Teamwork 阶段进展</summary><p class="text-break mb-0" style="white-space: pre-wrap"></p></details>');
                modal.querySelector('[data-resolve-session]').insertAdjacentHTML('afterend', '<button type="button" hidden class="btn btn-sm btn-outline-secondary mt-2" data-reset-native-session>下次开始新会话</button>');
                this.watchInteractions(modal, runId, detail, updateSummary);
            } else updateSummary(detail);
            if (nativeRequestId) {
                const button = document.createElement('button'); button.type = 'button'; button.className = 'btn btn-sm btn-outline-primary mt-3';
                button.textContent = '查看 Codex 执行过程';
                button.onclick = async () => {
                    const hidden = new Promise(resolve => modal.addEventListener('hidden.bs.modal', resolve, { once: true }));
                    bootstrap.Modal.getInstance(modal).hide();
                    await hidden;
                    await LLMManager.showCodexJobDetails(nativeRequestId);
                };
                modal.querySelector('.modal-body').appendChild(button);
            }
            modal.querySelectorAll('[data-operation]').forEach(button => button.addEventListener('click', async () => {
                const box = modal.querySelector('[data-operation-detail]');
                try {
                    const operation = await API.get(`/api/engines/operations/${encodeURIComponent(button.dataset.operation)}`);
                    box.textContent = `操作状态：${operation.status}`;
                    if (operation.kind === 'image_job' && operation.status === 'unknown') {
                        for (const outcome of ['completed', 'failed']) {
                            const resolve = document.createElement('button'); resolve.type = 'button'; resolve.className = 'btn btn-sm btn-outline-primary ms-2';
                            resolve.textContent = outcome === 'completed' ? '确认图片已完整登记' : '确认生成失败且无图片';
                            resolve.onclick = async () => {
                                const evidence = window.prompt('填写核对依据（至少 8 个字符）；此操作不会重新生成或发送。');
                                if (!evidence) return;
                                try { await API.post(`/api/engines/operations/${encodeURIComponent(operation.operation_id)}/reconcile`, { outcome, evidence }); await this.showRunDetails(runId, nativeRequestId); }
                                catch (error) { box.textContent = error.message; }
                            };
                            box.appendChild(resolve);
                        }
                    }
                } catch (error) { box.textContent = error.message; }
            }));
            bootstrap.Modal.getOrCreateInstance(modal).show();
        } catch (error) { UI.showError(`读取任务详情失败：${error.message}`); }
    }
};
