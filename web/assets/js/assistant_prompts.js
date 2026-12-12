/* Prompt editing and inspection share one workbench; previews never save drafts. */
const PromptWorkbench = {
    serial: 0,
    escape(value) { return UI.escapeHtml(String(value ?? '')); },
    field(name, label, value, help = '', attrs = '') {
        return `<label class="prompt-field"><span>${label}</span><input class="form-control" name="${name}" value="${this.escape(value)}" ${attrs}>${help ? `<small>${help}</small>` : ''}</label>`;
    },
    render(kind, item = {}, create = false) {
        const decision = kind === 'judge';
        const title = decision ? '判断规则' : '角色设定';
        const fields = decision
            ? this.field('trigger_msg_threshold','至少积累消息数',item.trigger_msg_threshold ?? 5,'0 表示不限制消息数','type="number" min="0" max="1000"') +
              this.field('trigger_interval_minutes','距上次回复至少（分钟）',item.trigger_interval_minutes ?? 1,'没有上次回复时不受此项限制','type="number" min="0" max="1440"') +
              this.field('cooldown_msg_threshold','不接话后至少新增消息数',item.cooldown_msg_threshold ?? 5,'0 表示不限制消息数','type="number" min="0" max="1000"') +
              this.field('cooldown_minutes','不接话后至少等待（分钟）',item.cooldown_minutes ?? 1,'0 表示不限制等待时间','type="number" min="0" max="1440"')
            : `<label class="prompt-toggle"><input type="checkbox" name="output_split_enabled" ${item.output_split_enabled ? 'checked' : ''}>分条发送</label><p class="prompt-note">关闭时发送一条完整消息。</p><div class="prompt-fields" data-split-options>` +
              this.field('output_max_chars','每条建议字数',item.output_max_chars ?? 120,'建议目标，不截断句子','type="number" min="10" max="2000"') +
              this.field('output_max_count','最多发送条数',item.output_max_count ?? 3,'内容简短时仍只发一条','type="number" min="1" max="10"') +
              this.field('output_interval_seconds','条间发送间隔（秒）',item.output_interval_seconds ?? 1,'仅控制发送节奏','type="number" min="0" max="10" step="0.1"') +
              `</div><label class="prompt-toggle"><input type="checkbox" name="output_strip_trailing_period" ${item.output_strip_trailing_period !== false ? 'checked' : ''}>去掉末尾句号</label>`;
        return `<form id="${decision ? 'judgeForm' : 'roleForm'}" class="prompt-workbench" data-kind="${kind}">
            <input type="hidden" name="id" value="${this.escape(item.id || '')}"><input type="hidden" name="revision" value="${this.escape(item.revision || '')}">
            <nav class="prompt-tabs" aria-label="编辑分区" role="tablist">
                ${[['identity',title],['behavior',decision?'触发时机':'回复方式']].map(([key,label],i)=>`<button type="button" role="tab" id="prompt-tab-${key}" aria-controls="prompt-panel-${key}" aria-selected="${i===0}" data-prompt-tab="${key}" class="${i===0?'active':''}">${label}</button>`).join('')}
            </nav>
            <section id="prompt-panel-identity" role="tabpanel" aria-labelledby="prompt-tab-identity" data-prompt-panel="identity">
                ${this.field('display_name','显示名称',item.display_name || '', '', 'required maxlength="160"')}
                ${this.field('description','简要描述',item.description || '')}
                <label class="prompt-field"><span>${title}</span><textarea name="prompt" class="form-control prompt-editor" required maxlength="30000" placeholder="${decision?'哪些情况值得接话？哪些情况保持安静？':'描述身份、说话方式和偏好。'}">${this.escape(item.prompt||'')}</textarea></label>
                <details class="prompt-block"><summary>高级信息<span>内部标识</span></summary><div class="prompt-block-body">${this.field('name','内部 ID',item.name||'',create?'留空自动生成，日常无需填写':'用于稳定绑定，创建后不可修改',create?'':'readonly')}</div></details>
            </section>
            <section id="prompt-panel-behavior" role="tabpanel" aria-labelledby="prompt-tab-behavior" data-prompt-panel="behavior" hidden>
                ${decision?'<p class="prompt-note">收到新消息时，消息数和最短间隔必须同时满足才检查。冷却期同样要求两项同时满足；到点不会自动发言。</p><div class="prompt-fields">':''}${fields}${decision?'</div><p class="prompt-note" data-timing-summary></p><p class="prompt-note">这些条件仅适用于主动接话，不影响引用回复和连续追问。</p>':''}
            </section>
            <details class="prompt-test-link"><summary>${decision?'试用接话判断':'试用回复 · 对比草稿与已保存版本'}</summary><label>背景聊天<select data-check-chat class="form-select form-select-sm"></select></label><div data-form-check></div></details>
        </form>`;
    },
    mount(preferredChatId) {
        const form = document.querySelector('.prompt-workbench');
        if (!form) return;
        const state = {form, generation: ++this.serial, request: 0, dirty: false};
        this.active = state;
        form.addEventListener('submit',event=>event.preventDefault());
        form.querySelectorAll('[data-prompt-tab]').forEach(button=>button.onclick=()=>this.tab(state,button.dataset.promptTab));
        form.querySelector('.prompt-tabs').addEventListener('keydown',event=>{
            if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
            const tabs=[...form.querySelectorAll('[data-prompt-tab]')], index=tabs.indexOf(document.activeElement);
            if(index<0)return;
            event.preventDefault();
            const target=event.key==='Home'?0:event.key==='End'?tabs.length-1:(index+(event.key==='ArrowRight'?1:-1)+tabs.length)%tabs.length;
            tabs[target].focus();tabs[target].click();
        });
        const check=form.querySelector('.prompt-test-link');
        check.addEventListener('toggle',()=>{
            if(!check.open || state.refreshCheck)return;
            const chats=App._assistantOverview?.chats||[], select=check.querySelector('[data-check-chat]');
            const id=Number(form.elements.id.value),kind=form.dataset.kind;
            select.innerHTML=chats.map(c=>`<option value="${Number(c.id)}">${this.escape(c.chat_name)}</option>`).join('') || '<option>无可用聊天</option>';
            const bound=chats.find(c=>Number(c.id)===preferredChatId) || chats.find(c=>c[kind]?.id===id);
            if(bound)select.value=String(bound.id);
            state.refreshCheck=BehaviorCheck.mount(check.querySelector('[data-form-check]'),()=>{
                const chat=chats.find(c=>c.id===Number(select.value));
                const isMismatch=id && chat && chat[kind]?.id!==id;
                const matching=isMismatch?chats.filter(c=>c[kind]?.id===id):[];
                const kindLabel=kind==='role'?'角色':'接话判断';
                return {mode:kind==='role'?'compare':'decision',item:kind+':'+id,
                    label:chat?`参考聊天：${chat.chat_name} · 已保存基准：${chat[kind]?.display_name||'默认配置'}`:'',
                    block:!chat?'请先在「聊天」页面配置聊天':isMismatch?(matching.length?`「${chat.chat_name}」未绑定当前${kindLabel}，可切换到已绑定的聊天测试：`:`暂无聊天绑定此${kindLabel}，请先绑定后再试测。`):'',
                    suggestedChats:matching,
                    onSwitchChat:targetId=>{select.value=String(targetId);state.refreshCheck?.();},
                    revision:form.elements.revision.value,
                    request:{chat_id:chat?.id,role_id:chat?.role?.id,judge_id:chat?.judge?.id,
                        scene:kind==='role'?'reply':'decision',use_chat_history:true,history:'',draft:this.draft(form)}};
            });
            select.onchange=state.refreshCheck;
        });
        form.addEventListener('input',e=>{if(check.contains(e.target))return;state.dirty=true;this.updateBehavior(form);state.refreshCheck?.();});
        this.updateBehavior(form);
        const modal = document.getElementById('configModal');
        modal.addEventListener('hidden.bs.modal',()=>{if(this.active===state)this.active=null;}, {once:true});
    },
    updateBehavior(form) {
        if (form.dataset.kind==='role') {
            const enabled=form.elements.output_split_enabled.checked;
            form.querySelectorAll('[data-split-options] input').forEach(input=>input.disabled=!enabled);
            form.querySelector('[data-split-options]').classList.toggle('prompt-inactive',!enabled);
        } else {
            form.querySelector('[data-timing-summary]').textContent=`收到新消息时，上次回复后至少积累 ${form.elements.trigger_msg_threshold.value||0} 条消息，且已过去 ${form.elements.trigger_interval_minutes.value||0} 分钟，才考虑主动接话。`;
        }
    },
    tab(state,key,load=true) {
        state.form.querySelectorAll('[data-prompt-tab]').forEach(b=>{b.classList.toggle('active',b.dataset.promptTab===key);b.setAttribute('aria-selected',String(b.dataset.promptTab===key));});
        state.form.querySelectorAll('[data-prompt-panel]').forEach(p=>p.hidden=p.dataset.promptPanel!==key);

    },

    draft(form) {
        const f=form.elements;
        const data={display_name:f.display_name.value,description:f.description.value,prompt:f.prompt.value};
        if (f.revision?.value)data.revision=f.revision.value;
        if(form.dataset.kind==='role') Object.assign(data,{output_split_enabled:f.output_split_enabled.checked,output_max_chars:Number(f.output_max_chars.value),output_max_count:Number(f.output_max_count.value),output_strip_trailing_period:f.output_strip_trailing_period.checked,output_interval_seconds:Number(f.output_interval_seconds.value)});
        else ['trigger_msg_threshold','trigger_interval_minutes','cooldown_msg_threshold','cooldown_minutes'].forEach(k=>data[k]=Number(f[k].value));
        return data;
    },
    revealInvalid(form) {
        const field=form.querySelector(':invalid');
        const panel=field?.closest('[data-prompt-panel]');
        if(panel&&this.active?.form===form)this.tab(this.active,panel.dataset.promptPanel,false);
        field?.closest('details')?.setAttribute('open','');
        form.reportValidity();
    },
    renderBlocks(container,blocks,state) {
        container.innerHTML=blocks.map((b,i)=>`<details class="prompt-block"><summary><span>${this.escape(b.title)}</span><span class="prompt-block-meta">${this.escape(b.source||'系统内置')} · ${this.escape(b.scope||'本次请求')} · ${b.content.length.toLocaleString()} 字</span></summary><div class="prompt-block-body"><div class="prompt-toolbar"><span class="prompt-note">${this.escape(({system:'系统指令',developer:'系统指令',user:'输入资料',schema:'固定结构',reference:'运行时参考'})[b.role]||'规则')}</span><button type="button" class="btn btn-sm btn-outline-secondary" data-copy="${i}">复制</button></div><pre class="prompt-scroll" tabindex="0" aria-label="${this.escape(b.title)}完整内容">${this.escape(b.content)}</pre><div data-block-editor></div></div></details>`).join('');
        container.querySelectorAll('[data-copy]').forEach(button=>button.onclick=()=>this.copy(blocks[Number(button.dataset.copy)].content,button));

    },
    async copy(text,button) {
        try {
            try {
                if(!navigator.clipboard?.writeText)throw Error('clipboard unavailable');
                await navigator.clipboard.writeText(text);
            } catch {
                // LAN HTTP pages lack Clipboard API. Keep focus inside the active modal.
                const buffer=document.createElement('textarea');
                buffer.className='prompt-copy-buffer';buffer.value=text;buffer.setAttribute('aria-label','复制内容');
                const focused=document.activeElement;
                (button.closest('.modal')||document.body).append(buffer);
                try {buffer.select();if(!document.execCommand('copy'))throw Error('copy failed');}
                finally {buffer.remove();focused?.focus({preventScroll:true});}
            }
            button.textContent='已复制';
        } catch {button.textContent='复制失败，请选中文本复制';}
        setTimeout(()=>{if(button.isConnected)button.textContent='复制';},2000);
    },
    async lensPanel(target,chats=App._assistantChats||[]) {
        const el=StudioUI.el;
        target.textContent='正在读取图片与视频检索参数…';
        try {
            const data=await API.get('/api/assistant/prompts/lens');
            if(!target.isConnected)return;
            const fields=[
                ['image_timeout_seconds','单张检索超时（秒）',10,180],
                ['max_images','每轮最多检索图片数',1,4],
                ['max_images_per_call','单次调用图片上限',1,2],
                ['max_concurrency','全局并发上限',1,2],
                ['cache_ttl_seconds','结果缓存时长（秒，0 为不缓存）',0,86400]
            ];
            const enabledInput=el('input',{className:'form-check-input',type:'checkbox',role:'switch',id:'lensEnabledSwitch',name:'enabled'});
            const fieldInputs=new Map();
            const fieldsGrid=el('div',{className:'lens-fields-grid'},
                fields.map(([key,label,min,max])=>{
                    const input=el('input',{className:'form-control form-control-sm',type:'number',name:key,min:String(min),max:String(max),step:'1',required:true});
                    fieldInputs.set(key,input);
                    return el('label',{className:'bw-output-field'},label,input);
                })
            );
            const saveBtn=el('button',{className:'btn btn-sm btn-outline-primary',type:'submit',text:'保存检索参数'});
            const defaultBtn=el('button',{className:'btn btn-sm btn-outline-secondary',type:'button',dataset:{lensDefault:''},text:'填入默认值'});
            const previewBtn=el('button',{className:'btn btn-sm btn-outline-secondary',type:'button',dataset:{lensPreview:''},text:'预览参数草稿'});
            const historySelect=el('select',{className:'form-select form-select-sm',dataset:{lensHistory:''}});
            const form=el('form',{dataset:{lensForm:''},className:'d-flex flex-column gap-3'},
                el('div',{className:'form-check form-switch modern-toggle mb-0'},
                    enabledInput,
                    el('label',{className:'form-check-label',for:'lensEnabledSwitch',text:'启用 Lens 图片与视频检索'})
                ),
                fieldsGrid,
                el('div',{className:'lens-actions-bar'},saveBtn,defaultBtn,previewBtn),
                el('label',{className:'bw-output-field'},'恢复历史参数（填入后点击“保存检索参数”生效）',historySelect)
            );
            const message=el('p',{role:'status',className:'lens-status-msg',dataset:{lensMessage:''}});
            const statusPre=el('pre',{className:'prompt-scroll',dataset:{lensStatus:''}});
            const refreshBtn=el('button',{type:'button',className:'btn btn-sm btn-outline-secondary mb-2',dataset:{lensRefresh:''},text:'刷新运行状态'});
            const chatSelect=el('select',{className:'form-select form-select-sm',dataset:{lensChat:''}},
                el('option',{value:'',text:'选择聊天以查看权限与快照…'}),
                ...chats.map(c=>el('option',{value:String(Number(c.id)),text:c.chat_name}))
            );
            const snapshotsBtn=el('button',{type:'button',className:'btn btn-sm btn-outline-secondary',dataset:{lensSnapshots:''},text:'查看真实请求快照'});
            const scopeNote=el('p',{className:'prompt-note mb-0',dataset:{lensScope:''}});
            const output=el('div',{dataset:{lensOutput:''}});

            target.replaceChildren(
                el('p',{className:'prompt-note mb-0',text:'所有模型配置共用此组全局参数，保存后对新请求生效。图片仅限本轮分析；权限隔离与禁止人脸身份识别由系统固定校验。'}),
                form,
                message,
                el('details',{className:'prompt-block'},
                    el('summary',{text:'运行环境状态与最近日志'}),
                    el('div',{className:'prompt-block-body'},refreshBtn,statusPre)
                ),
                el('div',{className:'lens-diagnostic-grid'},
                    el('label',{className:'bw-output-field'},'检查单个聊天的可用性与请求快照',chatSelect),
                    snapshotsBtn
                ),
                scopeNote,
                output
            );

            const fill=values=>{
                enabledInput.checked=!!values.enabled;
                fields.forEach(([key])=>{fieldInputs.get(key).value=String(values[key]);});
            };
            const draft=()=>({
                enabled:enabledInput.checked,
                ...Object.fromEntries(fields.map(([key])=>[key,Number(fieldInputs.get(key).value)]))
            });
            const renderHistory=()=>{
                historySelect.replaceChildren(
                    el('option',{value:'',text:'选择历史版本…'}),
                    ...(data.history||[]).slice().reverse().map((h,i)=>el('option',{value:String(i),text:`v${h.version} · ${h.at}`}))
                );
            };
            const renderStatus=value=>{
                statusPre.textContent=`驱动版本（Patchright）：${value.driver||'未安装'}（要求 ${value.driver_required}）\n浏览器路径：${value.browser_path||'默认驱动浏览器，尚未启动验证'}${value.browser_exists===false?'（路径不存在）':''}\n最近结果：${JSON.stringify(value.last_result)||'暂无'}\n最近错误：${JSON.stringify(value.last_error)||'暂无'}\n${value.notice||''}`;
            };
            fill(data.settings);
            renderHistory();
            renderStatus(data.status);

            defaultBtn.onclick=()=>{
                fill(data.defaults);
                message.textContent='已填入系统默认值，点击「保存检索参数」生效';
            };
            historySelect.onchange=e=>{
                if(e.target.value==='')return;
                fill(data.history.slice().reverse()[Number(e.target.value)].settings);
                message.textContent='已填入所选历史参数，点击「保存检索参数」生效';
            };
            form.onsubmit=async e=>{
                e.preventDefault();
                saveBtn.disabled=true;
                try{
                    const result=await API.put('/api/assistant/prompts/lens',{version:data.version,settings:draft()});
                    Object.assign(data,result);
                    renderHistory();
                    message.textContent=result.message||'已保存检索参数';
                    StudioUI.notifySuccess(message.textContent);
                }catch(err){
                    message.textContent=`保存失败：${err.message}（当前输入已保留）`;
                    StudioUI.notifyError(message.textContent);
                }finally{
                    saveBtn.disabled=false;
                }
            };
            const refresh=async()=>{
                try{
                    const id=chatSelect.value;
                    const result=await API.get('/api/assistant/prompts/lens'+(id?`?chat_id=${id}`:''));
                    if(!target.isConnected||id!==chatSelect.value)return;
                    renderStatus(result.status);
                    const c=result.scope.chat;
                    scopeNote.textContent=result.scope.profiles+(c
                        ? `。${c.name}：联网搜索${c.online_research?'已允许':'未允许'}；文件权限${c.workspace_access==='read_only'?'只读':'可写'}。Lens ${result.settings.enabled&&c.online_research&&c.workspace_access!=='read_only'?'可用':'不可用'}。`
                        : '。选择具体聊天可核对权限与是否可用；未保存参数不影响实际请求。');
                }catch(err){
                    message.textContent=`状态读取失败：${err.message}`;
                }
            };
            refreshBtn.onclick=refresh;
            chatSelect.onchange=()=>{output.replaceChildren();refresh();};
            refresh();

            previewBtn.onclick=async()=>{
                if(!form.reportValidity())return;
                try{
                    const result=await API.post('/api/assistant/prompts/preview',{scene:'reply',lens_draft:draft(),chat_id:Number(chatSelect.value)||null});
                    if(!target.isConnected)return;
                    this.renderBlocks(output,result.blocks.filter(b=>['image_search','video_search','lens_policy','lens_tools','permissions'].includes(b.id)).map(b=>({...b,editable:null})),null);
                    message.textContent='已生成参数草稿预览（本地组装，不调用模型或上传图片）';
                }catch(err){
                    message.textContent=`预览失败：${err.message}`;
                }
            };
            snapshotsBtn.onclick=async()=>{
                const id=Number(chatSelect.value);
                if(!id){message.textContent='请先选择一个聊天';return;}
                try{
                    const result=await API.get(`/api/assistant/prompts/chats/${id}/snapshots`);
                    if(!target.isConnected||id!==Number(chatSelect.value))return;
                    const items=result.items||[];
                    if(!items.length){
                        output.replaceChildren(el('p',{className:'prompt-note',text:'该聊天暂无真实请求快照'}));
                    }else{
                        output.replaceChildren(...items.map((item,i)=>{
                            const bodyDiv=el('div',{className:'prompt-block-body',dataset:{lensSnapshot:String(i)},text:'展开后读取详情…'});
                            const det=el('details',{className:'prompt-block'},
                                el('summary',{text:`${StudioUI.formatDateTime(item.created)} · ${item.scene==='decision'?'接话判断':'主回复'}`}),
                                bodyDiv
                            );
                            det.addEventListener('toggle',async()=>{
                                if(!det.open||bodyDiv.dataset.loaded)return;
                                bodyDiv.dataset.loaded='loading';
                                try{
                                    const payload=await API.get(`/api/assistant/prompts/chats/${id}/snapshots/${items[i].id}`);
                                    if(!bodyDiv.isConnected)return;
                                    this.renderBlocks(bodyDiv,Object.entries(payload).map(([key,value])=>({
                                        id:key,
                                        title:({lens_policy:'本轮检索配置',developer_instructions:'实际系统指令',tools:'实际工具定义',turn_input:'实际输入'})[key]||key,
                                        content:typeof value==='string'?value:JSON.stringify(value,null,2),
                                        source:'真实请求'
                                    })),null);
                                    bodyDiv.dataset.loaded='yes';
                                }catch(err){
                                    delete bodyDiv.dataset.loaded;
                                    bodyDiv.textContent=`读取失败：${err.message}；折叠后重新展开重试`;
                                }
                            });
                            return det;
                        }));
                    }
                    message.textContent='真实请求快照（每个聊天保留最近 20 次，最长 7 天）';
                }catch(err){
                    message.textContent=`读取快照失败：${err.message}`;
                }
            };
        } catch(e) {
            target.textContent=`未能读取检索参数：${e.message}`;
        }
    },
    async systemRules() { return BotWorkbench.open(); },

};
window.PromptWorkbench=PromptWorkbench;
