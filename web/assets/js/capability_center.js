const CapabilityCenter = (() => {
    const endpoint = '/api/assistant-capabilities';
    const esc = value => UI.escapeHtml(String(value ?? ''));
    const fmt = n => Number(n).toLocaleString('zh-CN');
    const pretty = value => value?.replace(/^gemini-/, 'Gemini ').replaceAll('-', ' ').replace(/\b[a-z]/g, s => s.toUpperCase());
    const models = {auto: 'Omni 1.2 Flash 优先', 'omni-flash-1.2': 'Omni 1.2 Flash', 'veo-lite': 'Veo 3.1 Lite'};
    const states = {
        sent: '已发送', not_required: '无需发送', pending: '待处理', blocked: '已拦截', failed: '失败',
        paused: '暂停', unknown: '待确认', skipped: '已跳过', cancelled: '已取消', running: '执行中',
        queued: '排队中', completed: '已完成', complete: '已完成', unavailable: '不可用',
        needs_evidence: '待补充资料', invalid_input: '参数无效', partial: '部分完成', no_match: '未命中', ambiguous_sender: '署名有歧义',
        query_too_broad: '范围过大', budget_exhausted: '已达读取上限', submitted: '已提交'
    };
    const state = v => states[v] || v;
    const requests = new Map();
    let chatId;
    const selector = (d, all) => `<select aria-label="选择聊天" class="form-select form-select-sm">
        ${all ? '<option value="">全部聊天</option>' : ''}
        ${d.chats.map(c => `<option value="${c.id}">${esc(c.name)}${c.active ? '' : ' · 未启用'}</option>`).join('')}</select>`;
    const link = (url, label) => `<a data-route href="${url}">${label} <i class="bi bi-chevron-right"></i></a>`;
    function overview(root, d) {
        const p = d.policy, f = d.creation;
        if (!d.chats.length) {
            root.innerHTML = link('/chats', '添加聊天');
            return;
        }
        root.innerHTML = `<div class="cap-head"><strong>聊天配置</strong>${selector(d, false)}
            <span></span>${link('/ai/traces', '查看执行记录')}</div><div class="cap-catalog"></div>`;
        const select = root.querySelector('select');
        select.value = d.chats.find(c => c.id === chatId)?.id || d.chats.find(c => c.active)?.id || d.chats[0].id;
        select.onchange = () => {
            const c = d.chats.find(x => x.id === Number(select.value));
            chatId = c.id;
            const planning = !p.plan || !c.allowed ? '关闭' :
                !d.keys ? '缺少密钥，已跳过' : pretty(p.plan_model) + ' · 按需调用';
            const rows = [
                ['chat-left-text', '对话与表达', c.final, '角色 · 接话判断 · 最终回复', '/ai-center/gemini', '最终回复设置', '把这个解释给第一次听说的人。'],
                ['clock-history', '档案与人物调研', '当前聊天 · 跨期取样', 'history.people · research · read · files', null, '查看成员与别名', '他以前也是这么说的吗？找几次不同场合的原话。'],
                ['globe2', '联网与查证', !c.online ? '联网已关闭' : c.online_ready == null ? '已开启 · 等待运行时验证' : c.online_ready ? '允许联网研究' : '已开启 · 运行时不可用', '公开检索 · 网页浏览 · 图片溯源', '/chats#permissions', '权限设置', '这条消息有官方出处吗？'],
                ['journal-text', '方案策划', planning, 'advisor.plan · 复杂问答、报告与创作', '/ai/advice', '模型与授权', '梳理他这几年的观点变化，找出关键转折。'],
                ['file-earmark-bar-graph', '分析与文件', c.workspace === 'read_write' ? '工作区可读写' : '工作区只读', '档案统计 · 本地计算 · 文件导出', '/chats#permissions', '权限设置', '按月份整理成表，附上统计口径。'],
                ['images', '图像与参考素材', c.images, 'images.avatars · recent · export', '/ai/images', '图片设置', '沿用上一版的配色，头像里的字母只做成袖标。'],
                ['film', '音乐与视频', c.creation ? `${f.mandarin} · ${d.video ? models[f.video_model] : '本地剪辑'}` : '未开放创作',
                    'music · video · media', '/ai/creation', '创作设置', '用刚才第二版原曲做 MV，保留歌词。', c.creation ?
                        `普通话 ${f.mandarin}，粤语 ${f.cantonese}，其他语言 ${f.other}，纯音乐 ${f.instrumental}。单片最长 ${f.max_video_minutes} 分钟，点数上限 ${d.percent}%。` : ''],
                ['arrow-repeat', '续作与交付', '作品复用 · 任务进度 · 补发', 'work · schedules · media.projects', '/scheduled-tasks', '计划任务', '上次做好的那一版再发一下，不用重新生成。']
            ];
            root.querySelector('.cap-head span').textContent = c.active ? (c.group ? '群聊' : '私聊') : '当前助手未启用或未监听';
            root.querySelector('.cap-catalog').innerHTML = rows.map(([icon, title, info, tools, href, action, example, extra]) =>
                `<details><summary><i class="bi bi-${icon}"></i><span><b>${title}</b><small>${esc(info)}</small></span>
                <i class="bi bi-chevron-down"></i></summary><div class="cap-more"><p>“${example}”</p>
                ${extra ? `<p>${esc(extra)}</p>` : ''}<small>${tools}</small>${href ? link(href, action) :
                    '<button class="btn btn-sm btn-surface" data-members>查看成员与别名</button>'}</div></details>`).join('');
            root.querySelector('[data-members]').onclick = () => App.openChatArchive(c.id, 'members');
        };
        select.onchange();
    }

    function preferences(root, d) {
        root.innerHTML = `<form>
            <div class="cap-head"><strong>Gemini 策划</strong><span>${d.keys ? d.keys + ' 个 API Key' : '未配置密钥，自动跳过'}</span>${link('/ai-center/gemini', '管理 Gemini')}</div>
            <div class="flow-layout"><section>
            <div class="cap-stage"><label class="flow-switch form-switch">
                <input class="form-check-input" type="checkbox" name="plan" ${d.policy.plan ? 'checked' : ''}>启用策划</label>
                <select aria-label="策划模型" name="plan_model" class="form-select form-select-sm">
                ${d.models.map(m => `<option value="${esc(m)}" ${d.policy.plan_model === m ? 'selected' : ''}>${esc(pretty(m))}</option>`).join('')}</select>
            </div>
            <small>执行模型负责调研和落实，Gemini 主导方案设计。</small>
            <details class="cap-help"><summary>哪些任务会用到策划？</summary>
            <p>复杂问答、报告和创作可按需调用。GPT 先收集带出处的资料，Gemini 决定论点与结构，或创作的主题、片名、风格、篇幅和分镜。最终回复沿用聊天设置。</p>
            <p>普通接话、简单查证、补发文件通常跳过。仅用于当前对话请求，不会改写既有回复，也不用于定时任务。</p>
            <p>调用时系统转交本轮请求原文、用户补充、必要的证据摘要和制作上限。请勿在请求中包含敏感信息。按调用计费。无密钥或未取得方案时，原模型继续执行。</p>
            ${link('/ai/traces', '查看实际调用记录')}</details></section>
            <section><div class="flow-row"><b>授权聊天</b><small></small></div>
            <div class="flow-list">${d.chats.map(c => `<label class="flow-chat"><input type="checkbox" name="chat" class="form-check-input" value="${c.id}" ${c.allowed ? 'checked' : ''}>
                <span class="text-break">${esc(c.name)}</span><small>${c.active ? c.group ? '群聊' : '私聊' : '未启用'}</small></label>`).join('')}</div></section></div>
            <div hidden class="flow-save flow-actions"><button type="reset" class="btn btn-surface">还原</button>
            <button type="submit" class="btn btn-primary">保存设置</button></div></form>`;
        const form = root.querySelector('form');
        const fields = form.elements;
        const values = () => ({
            revision: d.revision, chats: [...form.querySelectorAll('[name=chat]:checked')].map(i => +i.value),
            policy: {plan: fields.plan.checked, plan_model: fields.plan_model.value}
        });
        const original = JSON.stringify(values());
        const sync = () => {
            const payload = values();
            const dirty = JSON.stringify(payload) !== original;
            form.toggleAttribute('data-dirty', dirty);
            ConsoleNav.draft('media', dirty, 'llm-advice');
            form.querySelector('.flow-save').hidden = !dirty;
            fields.plan_model.disabled = !fields.plan.checked;
            form.querySelector('.flow-row small').textContent = `已选 ${payload.chats.length} / ${d.chats.length}`;
        };
        form.oninput = sync;
        form.onreset = () => requestAnimationFrame(sync);
        sync();
        form.onsubmit = async event => {
            event.preventDefault();
            if (root.inert || !form.hasAttribute('data-dirty')) return;
            root.inert = true;
            try {
                await API.put(endpoint, values());
                form.removeAttribute('data-dirty');
                ConsoleNav.draft('media', false, 'llm-advice');
                UI.showSuccess('已保存，下轮对话生效');
                await load('llm-advice');
            } catch (e) { UI.showError(e.message); }
            finally { root.inert = false; }
        };
    }

    function metrics(s) {
        const fields = [['evidence_count','条策划资料'],['matches','条命中'],['active_days','个活跃日'],['excerpts','条新摘录'],['archive_count','条档案'],
            ['files','个文件'],['credits','点报价'],['seconds','秒'],['duration','秒时长'],['subtitle_lines','行字幕']];
        return [s.model, state(s.status), s.first_match && s.first_match.slice(0,10) + ' 至 ' + s.last_match?.slice(0,10),
            ...fields.map(([k,v]) => s[k] != null && fmt(s[k]) + ' ' + v),
            s.truncated && '有截断', s.reused && '复用结果'].filter(Boolean).join(' · ');
    }
    function runItem(r, chats) {
        const date = n => new Date(n * 1000).toLocaleString('zh-CN', {month:'2-digit', day:'2-digit',hour:'2-digit',minute:'2-digit'});
        const cost = {}, groups = new Map();
        let tokens = 0, unknown = 0;
        for (const u of r.usage) {
            tokens += u.tokens || 0;
            if (u.currency && u.amount != null && u.pricing !== 'unknown') cost[u.currency] = (cost[u.currency] || 0) + u.amount;
            else if (u.pricing !== 'free') unknown++;
            const stage = {'assistant.chat':'执行', 'assistant.advisor_plan':'方案策划', 'assistant.gemini_final_reply':'最终回复',
                'assistant.gemini_video_gif':'视频转 GIF', 'assistant.image_generation':'生图 / 改图', 'assistant.advisor_review':'方案审核'}[u.task];
            const key = [stage || u.task, u.model, !u.ok && '失败'].filter(Boolean).join(' · ');
            const g = groups.get(key) || {calls:0, tokens:0};
            g.calls++;
            g.tokens += u.tokens || 0;
            groups.set(key,g);
        }
        const amounts = Object.entries(cost).map(([currency, amount]) => `${currency} ${amount.toFixed(4)}`);
        const credits = r.steps.filter(s => s.tool.endsWith('.receipt')).reduce((sum,s) => sum + (s.credits || 0),0);
        const summary = [tokens && fmt(tokens) + ' tokens', ...amounts, credits && 'Flow 报价 ' + credits + ' 点'].filter(Boolean).join(' · ');
        const errors = r.steps.filter(s => !s.ok).length;
        const models = [...new Set(r.attempts.map(a => a.model).filter(Boolean))].join(' / ');
        const lastPlan = r.steps.filter(s => s.tool === 'advisor.plan').pop();
        const received = lastPlan?.ok && lastPlan.status === 'complete' ? lastPlan : null;
        const planSummary = received ? ('已取得方案' + (received.model ? ' · ' + pretty(received.model) : '')) :
            lastPlan?.status === 'needs_evidence' ? '策划待补充资料' : lastPlan ? '未取得方案' : '';
        const title = [state(r.status), state(r.delivery)].filter(Boolean).join(' · ');
        const details = r.steps.map(s => `<li><b class="${s.ok ? '' : 'text-danger'}">${esc(s.tool)}${s.ok ? '' : ' · 未完成'}</b>
            <span>${esc(metrics(s))}</span><small>${s.ms == null ? '' : (s.ms / 1000).toFixed(1) + ' 秒'}</small></li>`).join('');
        const files = r.attempts.reduce((sum,a) => sum + (a.files || 0),0);
        const notes = [files && '产出 ' + files + ' 个附件', !r.usage.length ? '暂无计费记录' : unknown ? '含未定价调用' : amounts.length ? '按已知费率估算' : '免费调用',
            r.steps.some(s => s.legacy) && '旧记录未采集覆盖范围和点数', r.runs > 1 && r.runs + ' 段执行'].filter(Boolean);
        return `<details class="cap-run"><summary>
            <span><b>${esc(chats.get(r.chat))}</b><small>${date(r.created)}</small></span>
            <span>${esc(models || '执行模型待确认')}${planSummary ? `<small class="${received ? '' : 'text-danger'}">${esc(planSummary)}</small>` : ''}<small>${esc(summary || '暂无用量')}</small></span>
            <span>${r.steps.length ? r.steps.length + ' 步' : '无工具记录'}${errors ? `<small class="text-danger">${errors} 步异常</small>` : ''}</span>
            <span>${esc(title)}<small>${fmt(Math.round(r.updated - r.created))} 秒</small></span><i class="bi bi-chevron-down"></i></summary>
            <div class="cap-body"><small>${notes.join(' · ')}</small>
            ${r.attempts.filter(a => a.error).map(a => `<p class="text-danger">${esc(a.engine)} · ${esc(a.error)}</p>`).join('')}
            <ul>${[...groups].map(([key,g]) => `<li><span>${esc(key)} × ${g.calls}</span><small>${g.tokens ? fmt(g.tokens) + ' tokens' : ''}</small></li>`).join('')}</ul>
            ${details ? `<ol>${details}</ol>` : ''}</div></details>`;
    }

    function traces(root, d) {
        root.innerHTML = `<div class="cap-head"><strong>最近任务</strong>${selector(d,true)}<span></span>
            <button type="button" class="btn btn-surface btn-sm"><i class="bi bi-arrow-clockwise"></i> 刷新</button></div><div class="cap-items"></div>`;
        const select = root.querySelector('select'), items = root.querySelector('.cap-items');
        const chats = new Map(d.chats.map(c => [c.id,c.name]));
        if (chats.has(chatId)) select.value = chatId;
        let revision = 0;
        const refresh = async () => {
            const current = ++revision;
            items.textContent = '正在读取…';
            try {
                const data = await API.get(endpoint + '/runs' + (select.value ? '?chat=' + select.value : ''));
                if (current !== revision) return;
                items.innerHTML = data.items.map(r => runItem(r,chats)).join('') || '暂无执行记录';
            } catch (e) { if (current === revision) items.textContent = e.message; }
        };
        select.onchange = () => { chatId = Number(select.value); refresh(); };
        root.querySelector('button').onclick = refresh;
        return refresh();
    }
    async function load(id) {
        const root = document.querySelector('#' + id + ' .cap-center');
        if (root.querySelector('[data-dirty]')) return;
        const request = Symbol();
        requests.set(id, request);
        try {
            const d = await API.get(endpoint);
            if (request !== requests.get(id) || root.querySelector('[data-dirty]')) return;
            return ({'llm-capabilities':overview,'llm-advice':preferences,'llm-traces':traces})[id](root, d);
        } catch (e) { if (request === requests.get(id)) root.textContent = e.message; }
    }
    return {load, metrics};
})();
