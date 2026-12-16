const CreationSettings = {
    dirty() {
        return Boolean(document.querySelector('#creationRoot form[data-dirty]'));
    },

    async load() {
        if (this.dirty()) return;
        const request = this.request = (this.request || 0) + 1;
        const root = document.getElementById('creationRoot');
        try {
            const data = await API.get('/api/creation');
            if (request !== this.request || this.dirty()) return;
            this.render(root, data);
            return true;
        } catch (error) {
            if (request !== this.request || this.dirty()) return;
            root.textContent = '读取创作服务失败，' + error.message;
            const retry = document.createElement('button');
            retry.className = 'btn btn-sm btn-surface ms-2';
            retry.textContent = '重试';
            retry.onclick = () => this.load();
            root.append(retry);
        }
    },

    render(root, data) {
        const rows = data.chats.map(chat => `
            <label class="flow-chat">
                <input type="checkbox" class="form-check-input" name="chat" value="${chat.id}" ${chat.allowed ? 'checked' : ''}>
                <span class="text-break">${UI.escapeHtml(chat.name)}</span>
                <small>${chat.group ? '群聊' : '私聊'}${chat.active ? '' : ' · 未监听'}</small>
            </label>`).join('');
        const music = {mandarin: '普通话', cantonese: '粤语', other: '其他语言', instrumental: '纯音乐'};
        const models = {auto: '自动搭配 · Omni 1.2 Flash 优先', 'omni-flash-1.2': 'Omni 1.2 Flash', 'veo-lite': 'Veo 3.1 Lite'};
        const select = (name, label, options) => `
            <label class="flow-field">${label}
                <select name="${name}" class="form-select form-select-sm">
                    ${Object.entries(options).map(([id, text]) =>
                        `<option value="${id}" ${data.policy[name] === id ? 'selected' : ''}>${text}</option>`).join('')}
                </select>
            </label>`;
        const balance = (key, icon, title, bound) => `
            <div class="flow-balance">
                <i class="bi bi-${icon}" aria-hidden="true"></i>
                <div><strong>${title}</strong><small class="flow-state ${bound ? 'bound' : ''}">${bound ? '已绑定' : '未绑定'}</small>
                    <div class="flow-credits" data-balance="${key}"></div>
                </div>
            </div>`;
        root.innerHTML = `
          <div class="flow-header">
            <label class="flow-switch form-switch"><input type="checkbox" form="flowForm" name="enabled" class="form-check-input"
              ${data.enabled ? 'checked' : ''} ${data.connected ? '' : 'disabled'}>启用创作</label>
            <div class="flow-actions">
              <button type="button" class="btn btn-sm btn-surface" data-action="check"><i class="bi bi-arrow-repeat"></i> 刷新点数</button>
              <button type="button" class="btn btn-sm btn-surface" aria-controls="flowAccount" aria-expanded="${!data.connected}"><i class="bi bi-person-gear"></i> 账号管理</button>
              <button type="button" class="btn btn-sm btn-surface" aria-label="使用说明" title="使用说明" aria-controls="flowHelp" aria-expanded="false"><i class="bi bi-question-circle"></i></button>
            </div>
          </div>
          <div id="flowAccount" class="flow-panel" ${data.connected ? 'hidden' : ''}>
            <p>在主机的项目 Chrome 登录 Flow Music 和 Google Flow，完成首次设置后绑定。远程操作也会在主机打开登录页。</p>
            <div class="flow-actions">
              <button type="button" class="btn btn-surface btn-sm" data-action="open">打开主机登录页</button>
              <button type="button" class="btn btn-sm ${data.connected ? 'btn-surface' : 'btn-primary'}" data-action="connect">${data.connected ? '重新核对并绑定' : '绑定当前账号'}</button>
              ${data.connected ? '<button type="button" class="btn btn-sm btn-outline-danger" data-action="disconnect">解除绑定</button>' : ''}
            </div>
          </div>
          <div id="flowHelp" class="flow-panel" hidden>
            <p><b>额度</b>　余额取自最近核对，可用点数已扣除待确认的消费。两个站点独立计点，所有授权聊天共享。可用点数按各自历史最高余额保留相应比例，余额或报价未知时暂停。</p>
            <p><b>视频</b>　单支上限可设 1 到 15 分钟，按成片计算，超长会先提示。自动搭配优先使用 Omni 1.2 Flash，简单镜头可用 Veo 3.1 Lite。选定具体模型后所有镜头都用该模型。每次按网页报价扣点。</p>
            <p><b>歌曲</b>　默认使用 Lyria 4，可分语言改选 Lyria 3.5。点名模型时优先按要求制作。每首预计 5 点。人声歌曲默认发滚动歌词视频，本地合成不消耗视频点数。纯音乐或点名音频时发 MP3。</p>
            <p><b>聊天</b>　群成员共享本群作品。创作描述和歌词会提交给 Google，制作带参考图的镜头时还会上传所选图片。</p>
          </div>
          <div id="creationNotice" role="status" aria-live="polite"></div>
          <div class="flow-balances">
            ${balance('music', 'music-note-beamed', 'Flow Music', data.connected)}
            ${balance('video', 'camera-reels', 'Google Flow', data.video_connected)}
          </div>
          <form id="flowForm">
            <fieldset ${data.connected ? '' : 'disabled'}>
              <div class="flow-layout">
                <section>
                  <h6>用量限制</h6>
                  <div class="flow-pair">
                    <label class="flow-field">单支视频上限
                      <span class="flow-number"><input class="form-control form-control-sm" type="number" required min="1" max="15" name="max_video_minutes" value="${data.policy.max_video_minutes}"><span>分钟</span></span>
                    </label>
                    <label class="flow-field">积分使用上限
                      <span class="flow-number"><input class="form-control form-control-sm" id="flowPercent" name="percent" type="number" required min="1" max="100" value="${data.percent}"><span>%</span></span>
                    </label>
                  </div>
                  <div class="flow-section">
                    <div class="flow-row"><h6>视频模型</h6>
                      <label class="flow-switch form-switch"><input type="checkbox" name="visuals" class="form-check-input" ${data.visuals ? 'checked' : ''} ${data.video_connected ? '' : 'disabled'}>动态镜头</label>
                    </div>
                    ${select('video_model', '镜头生成', models)}
                  </div>
                  <div class="flow-section">
                    <h6>音乐模型</h6>
                    <div class="flow-pair">${Object.entries(music).map(([name, label]) =>
                        select(name, label, {'Lyria 4': 'Lyria 4', 'Lyria 3.5': 'Lyria 3.5'})).join('')}</div>
                  </div>
                </section>
                <section>
                  <div class="flow-row"><h6>授权聊天</h6><small id="flowCount"></small></div>
                  <div class="flow-search"><i class="bi bi-search"></i><input type="search" class="form-control form-control-sm" placeholder="搜索聊天" aria-label="搜索聊天"></div>
                  <div class="flow-list">${rows}<div id="flowEmpty" hidden>没有匹配的聊天</div></div>
                </section>
              </div>
              <div class="flow-actions flow-save" hidden>
                <button class="btn btn-surface btn-sm" type="reset">还原</button>
                <button class="btn btn-primary btn-sm" type="submit" disabled>保存设置</button>
              </div>
            </fieldset>
          </form>`;
        const form = root.querySelector('form');
        const notice = root.querySelector('#creationNotice');
        const percent = form.elements.percent;
        const submit = form.querySelector('[type=submit]');
        const search = form.querySelector('input[type=search]');
        const filter = () => {
            const query = search.value.trim().toLowerCase();
            const chats = [...form.querySelectorAll('.flow-chat')];
            chats.forEach(row => { row.hidden = !row.textContent.toLowerCase().includes(query); });
            form.querySelector('#flowEmpty').hidden = chats.some(row => !row.hidden);
        };
        const balances = () => {
            root.querySelectorAll('[data-balance]').forEach(row => {
                const item = data.balances[row.dataset.balance];
                if (!item || !percent.validity.valid) {
                    row.textContent = item ? '请输入 1 到 100 的整数' : '暂无点数记录';
                    return;
                }
                const reserve = Math.ceil(item.baseline * (100 - percent.valueAsNumber) / 100);
                const usable = Math.max(0, item.available - reserve);
                const fmt = n => n.toLocaleString('zh-CN');
                row.innerHTML = `<b>${fmt(usable)}</b> 可用 <span>余额 ${fmt(item.balance)} · 保留 ${fmt(reserve)}</span>`;
            });
        };
        const sync = () => {
            const dirty = [...form.elements].some(el => el.name && (el.type === 'checkbox' ?
                el.checked !== el.defaultChecked : el.value !== (el.tagName === 'SELECT' ? data.policy[el.name] : el.defaultValue)));
            form.toggleAttribute('data-dirty', dirty);
            ConsoleNav.draft('media', dirty, 'llm-creation');
            submit.disabled = !dirty;
            submit.textContent = '保存设置';
            form.querySelector('.flow-save').hidden = !dirty;
            form.querySelector('#flowCount').textContent = `已选 ${form.querySelectorAll('[name=chat]:checked').length} / ${data.chats.length}`;
            balances();
        };
        form.oninput = sync;
        form.elements.enabled.oninput = sync;
        form.onreset = () => requestAnimationFrame(() => { sync(); filter(); });
        search.oninput = filter;
        sync();
        filter();
        root.querySelectorAll('button[aria-controls]').forEach(toggle => {
            toggle.onclick = () => {
                const panel = root.querySelector('#' + toggle.getAttribute('aria-controls'));
                panel.hidden = !panel.hidden;
                toggle.setAttribute('aria-expanded', String(!panel.hidden));
            };
        });
        form.onsubmit = async event => {
            event.preventDefault();
            if (root.inert || submit.disabled) return;
            root.inert = true;
            submit.disabled = true;
            submit.textContent = '正在保存…';
            try {
                const values = new FormData(form);
                await API.put('/api/creation', {
                    revision: data.revision, enabled: values.has('enabled'), chats: values.getAll('chat').map(Number),
                    percent: percent.valueAsNumber, visuals: values.has('visuals'),
                    policy: {
                        max_video_minutes: Number(values.get('max_video_minutes')),
                        video_model: values.get('video_model'),
                        ...Object.fromEntries(Object.keys(music).map(name => [name, values.get(name)]))
                    }
                });
                form.removeAttribute('data-dirty');
                ConsoleNav.draft('media', false, 'llm-creation');
                if (await this.load()) UI.showSuccess('创作设置已保存，下次对话生效。');
            } catch (error) {
                notice.textContent = error.message;
                UI.showError('保存失败：' + error.message);
            } finally {
                root.inert = false;
                if (form.isConnected) sync();
            }
        };
        root.querySelectorAll('[data-action]').forEach(button => {
            button.onclick = async () => {
                const action = button.dataset.action;
                if (['connect', 'disconnect'].includes(action) && (this.dirty() || root.inert)) {
                    UI.showInfo('请先保存或还原创作设置，再更改绑定。');
                    return;
                }
                if (action === 'disconnect' && !await UI.confirm('解除绑定后将停用创作，原任务不能继续。浏览器会保持登录。', {
                    title: '解除创作账号绑定', confirmText: '解除绑定', variant: 'danger'
                })) return;
                if (action === 'connect' && data.connected && !await UI.confirm('将核对当前登录账号。若账号变更，原任务不能继续，需重新启用创作。', {
                    title: '重新绑定创作账号', confirmText: '核对并绑定', variant: 'warning'
                })) return;
                if (root.inert || (['connect', 'disconnect'].includes(action) && this.dirty())) return;
                root.inert = true;
                notice.textContent = '正在连接主机上的 Chrome…';
                try {
                    const result = await API.post('/api/creation/' + action, {revision: data.revision});
                    if (action === 'open') {
                        notice.textContent = '请在主机 Chrome 上完成两个站点的登录，再绑定账号。';
                    } else if (action === 'check') {
                        data.balances = result.balances;
                        balances();
                        notice.textContent = result.changed ? '当前登录与绑定不一致，请核对账号。' :
                            !result.music ? (result.music_error || '未确认音乐账号登录。') :
                            !result.video ? '已核对音乐点数，视频账号未确认登录。' : '已刷新点数。';
                    } else {
                        if (!await this.load()) return;
                        root.querySelector('#creationNotice').textContent = action === 'connect'
                            ? '已绑定。请核对下方的创作开关、聊天和积分使用上限，保存后生效。' : '已解除绑定。';
                    }
                } catch (error) { notice.textContent = error.message; }
                finally { root.inert = false; }
            };
        });
    }
};
