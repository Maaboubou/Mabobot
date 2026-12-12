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
            <label class="list-group-item d-flex align-items-center gap-2">
                <input type="checkbox" class="form-check-input mt-0" name="chat" value="${chat.id}" ${chat.allowed ? 'checked' : ''}>
                <span class="text-break">${UI.escapeHtml(chat.name)}</span>
                <small class="text-muted ms-auto text-nowrap">${chat.group ? '群聊' : '私聊'}${chat.active ? '' : ' · 助手未监听'}</small>
            </label>`).join('');
        root.innerHTML = `
          <div class="workspace-toolbar">
            <h5><i class="bi bi-music-note-beamed me-2"></i>Google Flow 与 Flow Music</h5>
            <span class="badge ${data.connected ? 'text-bg-success' : 'text-bg-secondary'}">
              ${data.connected ? (data.video_connected ? '音乐和视频已绑定' : '已绑定音乐') : '未绑定'}</span>
          </div>
          <div class="card card-body mb-3">
            <p class="mb-2">在运行 Mabobot 的电脑上，用项目调试 Chrome 分别登录 Flow Music 和 Google Flow。完成首次使用引导后，在这里绑定账号。通过 Tailscale 操作时，登录页会在主机上打开。</p>
            <div class="d-flex flex-wrap gap-2">
              <button type="button" class="btn btn-outline-primary btn-sm" data-action="open">打开主机登录页</button>
              <button type="button" class="btn btn-primary btn-sm" data-action="connect">${data.connected ? '重新核对并绑定' : '绑定当前账号'}</button>
              <button type="button" class="btn btn-outline-primary btn-sm" data-action="check">检查登录与点数</button>
              ${data.connected ? '<button type="button" class="btn btn-outline-danger btn-sm" data-action="disconnect">解除绑定</button>' : ''}
            </div>
            <div class="small mt-2" id="creationNotice" role="status" aria-live="polite"></div>
          </div>
          <form>
            <fieldset ${data.connected ? '' : 'disabled'}>
              <div class="row g-3">
                <div class="col-lg-6">
                  <div class="card card-body">
                    <label class="form-check form-switch mb-3">
                      <input type="checkbox" name="enabled" class="form-check-input" ${data.enabled ? 'checked' : ''}>启用创作工具
                    </label>
                    <label class="form-label" for="flowPercent">积分使用上限</label>
                    <div class="input-group">
                      <input class="form-control" id="flowPercent" type="number" required min="1" max="100" value="${data.percent}">
                      <span class="input-group-text">%</span>
                    </div>
                    <p class="form-text" id="flowReserve"></p>
                    <label class="form-check form-switch mb-2">
                      <input type="checkbox" name="visuals" class="form-check-input" ${data.visuals ? 'checked' : ''} ${data.video_connected ? '' : 'disabled'}>允许 Google Flow 生成动态镜头
                    </label>
                    <p class="form-text mb-0">两个站点分别计点，所有授权聊天共享额度。普通话和粤语默认用 Lyria 3 Pro，其他语言和纯音乐默认用 Lyria 3.5。每首预计 5 点。有演唱的歌曲默认发送静态封面配滚动歌词的 MP4，本地合成不消耗视频点数。纯音乐或点名要音频时发送 MP3。视频优先用 Omni 1.2 Flash，简单镜头可选 Veo Lite。单镜头按网页报价计点，受总额度限制。关闭动态镜头时仍可制作歌词视频。MV 只发送合成的 MP4。</p>
                  </div>
                </div>
                <div class="col-lg-6">
                  <div class="card card-body">
                    <h6>允许使用的聊天</h6>
                    <p class="form-text mt-0">仅在勾选的聊天中开放。Google 会收到创作描述和歌词。制作带参考图的动态镜头时，所选图片也会上传到 Google Flow。群成员共享本群的作品记录。</p>
                    <input type="search" class="form-control mb-2" placeholder="搜索聊天" aria-label="搜索聊天">
                    <div class="list-group overflow-auto" style="max-height:280px">${rows || '暂无可选聊天'}</div>
                  </div>
                </div>
              </div>
              <div class="d-flex gap-2 mt-3">
                <button class="btn btn-primary" type="submit" disabled>已保存</button>
                <button class="btn btn-surface" type="reset" hidden>还原</button>
              </div>
            </fieldset>
          </form>`;
        const form = root.querySelector('form');
        const notice = root.querySelector('#creationNotice');
        const percent = form.querySelector('#flowPercent');
        const describe = () => {
            form.querySelector('#flowReserve').textContent = percent.validity.valid ?
                '保留 ' + (100 - percent.valueAsNumber) + '%。按绑定以来各自的最高已知余额计算，无每日次数限制。预计扣点会动用保留额度或余额未知时暂停。' : '请输入 1 到 100 之间的整数。';
        };
        const submit = form.querySelector('[type=submit]');
        const reset = form.querySelector('[type=reset]');
        const sync = () => {
            const dirty = [...form.querySelectorAll('[name], #flowPercent')].some(el =>
                el.type === 'checkbox' ? el.checked !== el.defaultChecked : el.value !== el.defaultValue);
            form.toggleAttribute('data-dirty', dirty);
            ConsoleNav.draft('media', dirty, 'llm-creation');
            submit.disabled = !dirty;
            submit.textContent = dirty ? '保存设置' : '已保存';
            reset.hidden = !dirty;
            describe();
        };
        form.oninput = sync;
        form.onreset = () => requestAnimationFrame(sync);
        describe();
        form.querySelector('input[type=search]').oninput = event => {
            const query = event.target.value.trim().toLowerCase();
            form.querySelectorAll('.list-group-item').forEach(row => {
                row.classList.toggle('d-none', !row.textContent.toLowerCase().includes(query));
                row.classList.toggle('d-flex', !row.classList.contains('d-none'));
            });
        };
        form.onsubmit = async event => {
            event.preventDefault();
            if (form.inert || submit.disabled) return;
            form.inert = true;
            submit.disabled = true;
            submit.textContent = '正在保存…';
            try {
                const values = new FormData(form);
                await API.put('/api/creation', {
                    revision: data.revision, enabled: values.has('enabled'), chats: values.getAll('chat').map(Number),
                    percent: percent.valueAsNumber, visuals: values.has('visuals')
                });
                form.removeAttribute('data-dirty');
                ConsoleNav.draft('media', false, 'llm-creation');
                if (await this.load()) root.querySelector('#creationNotice').textContent = '已保存，下次对话生效。';
            } catch (error) {
                notice.textContent = error.message;
                UI.showError('保存失败：' + error.message);
            } finally {
                form.inert = false;
                if (form.isConnected) sync();
            }
        };
        root.querySelectorAll('[data-action]').forEach(button => {
            button.onclick = async () => {
                const action = button.dataset.action;
                if (['connect', 'disconnect'].includes(action) && (this.dirty() || form.inert)) {
                    UI.showInfo('请先保存或还原创作设置，再更改绑定。');
                    return;
                }
                if (action === 'disconnect' && !await UI.confirm('解除绑定后将停用创作，原任务不能继续。浏览器会保持登录。', {
                    title: '解除创作账号绑定', confirmText: '解除绑定', variant: 'danger'
                })) return;
                if (action === 'connect' && data.connected && !await UI.confirm('将核对当前登录账号。若账号变更，原任务不能继续，需重新启用创作。', {
                    title: '重新绑定创作账号', confirmText: '核对并绑定', variant: 'warning'
                })) return;
                button.disabled = true;
                notice.textContent = '正在连接主机上的 Chrome…';
                try {
                    const result = await API.post('/api/creation/' + action, {revision: data.revision});
                    if (action === 'open') {
                        notice.textContent = '请在主机 Chrome 上完成两个站点的登录，再绑定账号。';
                    } else if (action === 'check') {
                        const detail = x => x ? '（可用 ' + x.usable + '，保留 ' + x.reserve + '）' : '';
                        notice.textContent = 'Flow Music · ' + (result.music ? (result.plan || '已登录') + ' · ' + (result.credits ?? '未知') + ' 点' : (result.music_error || '未确认登录')) +
                            detail(result.budgets.music) + '　Google Flow · ' + (result.video ? (result.video_credits ?? '未知') + ' 点' : '未确认登录') +
                            detail(result.budgets.video) + (result.changed ? '。当前登录与绑定不一致，请核对。' : '');
                    } else {
                        if (!await this.load()) return;
                        root.querySelector('#creationNotice').textContent = action === 'connect'
                            ? '已绑定。请核对下方的创作开关、聊天和积分使用上限，保存后生效。' : '已解除绑定。';
                    }
                } catch (error) { notice.textContent = error.message; }
                finally { button.disabled = false; }
            };
        });
    }
};
