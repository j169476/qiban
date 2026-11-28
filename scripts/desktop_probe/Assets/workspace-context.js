(() => {
 'use strict';
 const ui=window.QibanWorkspace,{escape:e,option,button,label}=ui;
 const {catalog,replies}=window.QibanPresets;
 const limits=['reply_context_chars','reply_context_tokens','reply_output_reserve'];
 const panels={memory_records:['persona','memory','memory-panel'],catalog:['persona','memory','memory-panel'],
  relations:['persona','relations','relation-claims-panel'],files:['media','library','file-panel'],stickers:['media','stickers','sticker-panel']};
 const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
 const copy=structuredClone;
 const uid=()=>crypto.randomUUID().replaceAll('-','');
 const field=(title,control)=>'<label class="ws-field"><span>'+e(title)+'</span>'+control+'</label>';
 const printable=value=>typeof value==='string'?value:JSON.stringify(value,null,2);

 // Keep the stage selector and its scroll region mounted while the editor below changes.
 function promptPreview(container,signal,fetchPreview){
  container.innerHTML='<div class="ws-preview-head"><h3>组合提示词预览</h3>'+
   '<small data-preview-source></small>'+
   '<details class="ws-voice-tip"><summary aria-label="角色提示词的写法">i</summary><p>用「我」写角色设定和各层提示词，口吻更一致。</p></details>'+
   '<select aria-label="预览阶段" data-preview-stage hidden></select></div>'+
   '<p class="ws-preview-status" role="status"></p>'+
   '<div class="ws-preview-scroll" tabindex="0" role="region" aria-label="阶段完整提示词"></div>';
  const chooser=container.querySelector('select'),scroll=container.querySelector('.ws-preview-scroll');
  const status=container.querySelector('[role=status]'),sourceNote=container.querySelector('[data-preview-source]');
  let stages=[],selected='',generation=0,timer;
  container.querySelector('.ws-voice-tip').addEventListener('keydown',event=>{
   if(event.key==='Escape'){event.currentTarget.open=false;event.currentTarget.querySelector('summary').focus();}
  });
  function show(reset=false){
   const stage=stages.find(item=>item.id===selected);
   if(!stage)return;
   const position=reset?0:scroll.scrollTop,sections=[];
   for(const [caption,value] of [['提示正文',stage.instructions],['请求结构',stage.request_structure??'当前后台未提供请求结构。']]){
    if(value==null||value==='')continue;
    const h=document.createElement('h4'),pre=document.createElement('pre');
    h.textContent=caption;pre.textContent=printable(value);sections.push(h,pre);
   }
   scroll.replaceChildren(...sections);scroll.scrollTop=position;
  }
  chooser.onchange=()=>{selected=chooser.value;show(true);};
  async function refresh(source,current,preferred,resetScroll){
   if(signal.aborted||current!==generation)return;
   try{
    const result=await fetchPreview(source);
    if(signal.aborted||current!==generation)return;
    stages=(result.stages||[]).filter(stage=>stage.enabled);
    const currentStage=stages.find(stage=>stage.id===selected);
    if(!currentStage||preferred.length&&!preferred.includes(selected)){
     selected=(stages.find(stage=>preferred.includes(stage.id)&&stage.id==='decision')||
      stages.find(stage=>preferred.includes(stage.id))||stages.find(stage=>stage.id==='decision')||stages[0])?.id||'';
    }
    chooser.innerHTML=stages.map(stage=>option(stage.id,stage.label,stage.id===selected)).join('');
    chooser.hidden=!stages.length;chooser.disabled=false;
    if(stages.length){status.textContent='';scroll.hidden=false;show(resetScroll);}
    else{scroll.replaceChildren();scroll.hidden=true;status.textContent='当前后台未提供阶段预览。';}
   }catch(error){
    if(!signal.aborted&&current===generation){
     chooser.hidden=true;scroll.replaceChildren();scroll.hidden=true;status.textContent=error.message;
     const retry=document.createElement('button');retry.type='button';retry.className='secondary';
     retry.textContent='重新预览';retry.onclick=()=>schedule(source,0,preferred);status.append(' ',retry);
    }
   }finally{
    if(!signal.aborted&&current===generation)container.setAttribute('aria-busy','false');
   }
  }
  function schedule(source,delay=0,affected=[]){
   if(signal.aborted)return;
   const current=++generation,sourceLabel=source==='active'?'已生效':'编辑中';
   const resetScroll=sourceNote.textContent!==sourceLabel;
   sourceNote.textContent=sourceLabel;
   clearTimeout(timer);chooser.hidden=true;chooser.disabled=true;
   container.setAttribute('aria-busy','true');status.textContent='正在更新预览…';
   // Never leave the previous request visible as the preview for a changed draft.
   scroll.hidden=true;timer=setTimeout(()=>refresh(source,current,affected,resetScroll),delay);
  }
  signal.addEventListener('abort',()=>clearTimeout(timer),{once:true});
  return schedule;
 }
 function budget(value){
  if(!value)return '<p>暂无预算记录。</p>';
  return '<p>字数 '+e(value.before?.chars??'—')+' → '+e(value.after?.chars??'—')+' · 估算 token '+e(value.after?.estimated_tokens??'—')+
   ' / '+e(value.limits?.reply_context_tokens??'—')+' · 输出预留 '+e(value.limits?.reply_output_reserve??'—')+'</p>'+
   Object.entries(value.sections||{}).map(([id,row])=>'<div class="ws-row"><span>'+e(id==='attachment_text'?'附件摘录':label(id))+'</span><span>入选 '+
    e(row.kept??'—')+' / '+e(row.offered??'—')+(row.duplicates?' · 重复 '+e(row.duplicates):'')+(row.skipped?' · 跳过 '+e(row.skipped):'')+
    (row.reason?' · '+e(({disabled:'已停用',budget:'预算不足'})[row.reason]||row.reason):'')+(row.limited?' · 仅部分纳入':'')+'</span></div>').join('');
 }
 // Keep changes to fields the user edited; other fields come from the newly read version.
 function reconcile(base,local,fresh){
  const merged=copy(fresh);
  for(const group of ['guidance','limits','templates']){
   const before=base[group]||{},after=local[group]||{};
   for(const key of new Set([...Object.keys(before),...Object.keys(after)])){
    if(before[key]===after[key])continue;
    merged[group]??={};
    if(key in after)merged[group][key]=after[key];else delete merged[group][key];
   }
  }
  if(!same(base.order,local.order))merged.order=copy(local.order);
  const off=new Set(fresh.disabled||[]);
  for(const id of local.order){
   const on=(local.disabled||[]).includes(id);
   if(on!==(base.disabled||[]).includes(id)){if(on)off.add(id);else off.delete(id);}
  }
  if(off.size)merged.disabled=merged.order.filter(id=>off.has(id));else delete merged.disabled;
  return merged;
 }
 ui.register('context',async({body:root,signal,has,request,drafts})=>{
  const plans=catalog(request),canList=has('context.presets')&&has('context.preset_read'),
   canSave=canList&&has('context.preset_save'),canApply=canList&&has('context.preset_apply');
  const view=await request('context.workspace');
  const modules=new Map((view.catalog||[]).map(item=>[item.id,item]));
  if(!modules.size)throw Error('当前后台未提供提示模块目录，请核对桌面与后台版本。');
  let def,active=view.active;
  if(canList){await plans.list();def=await request('context.preset_read',{id:'default'});plans.put(def);}
  if(signal.aborted)return;
  const preview=document.createElement('section'),body=document.createElement('div');
  preview.className='ws-prompt-preview';root.replaceChildren(preview,body);
  if(active.preset)plans.put(plans.get(active.preset.id)||active.preset);
  let selected=active.preset?.id||def?.id||'',scene=view.scenes[0],edit,config,name,newId,busy='',result='',conflict=null,applyMessage='',editMessage='',previewSource='active';
  const schedulePreview=promptPreview(preview,signal,source=>request('context.preview_config',{
   scene,config:copy(source==='active'?active.config:config),mode:'template'}));
  function updatePreview(source,delay=0,affected=[]){previewSource=source;schedulePreview(source,delay,affected);}
  function load(p,newPlan=false){edit=copy(p);if(newPlan){edit.id=null;edit.name='';edit.revision=null;}
   config=copy(edit.config);name=edit.name;newId=uid();conflict=null;result='';editMessage='';}
  load({id:active.preset?.id||null,name:active.preset?.name||'',revision:active.preset?.revision||null,config:active.config});
  const kept=drafts.get('context');
  if(kept&&canSave){({edit,config,name,newId,conflict}=kept);if(view.scenes.includes(kept.scene))scene=kept.scene;
   if(kept.choice){if(!plans.get(kept.choice.id))plans.put(kept.choice);selected=kept.choice.id;}}
  signal.addEventListener('abort',()=>{
   if(canSave)drafts.set('context',{edit:copy(edit),config:copy(config),name,newId,conflict:copy(conflict),choice:plans.get(selected),scene});
  },{once:true});
  const dirty=()=>!same(edit.config,config)||edit.name!==name;
  const chosen=()=>plans.get(selected);
  const q=sel=>body.querySelector(sel);
  function layerRow(id,index){
   const item=modules.get(id),key='ws-layer-'+id,title=item?.label||label(id);
   if(!item)return '';
   const supported=Object.hasOwn(panels,id)||(['summary','growth'].includes(id)&&has('context.source_list')&&has('context.source_detail'));
   const off=(config.disabled||[]).includes(id),readonly=!canSave||!!busy?' disabled':'';
   const text=config.templates?.[id]??item.default_template;
   return '<li class="ws-module" data-module="'+e(id)+'" data-enabled="'+String(!off)+'"><div class="ws-module-head">'+
    '<label for="'+e(key)+'"><input id="'+e(key)+'" type="checkbox" data-layer="'+e(id)+'" '+
    (item.required||!off?'checked ':'')+(item.required||readonly?'disabled':'')+'>'+e(title)+'</label>'+
    (item.required?'<small class="ws-required">必需</small>':'')+
    '<div class="ws-layer-actions">'+(supported?'<button type="button" class="secondary" data-source="'+e(id)+'" aria-label="修改'+
    e(title)+'资料"'+(busy?' disabled':'')+'>资料</button>':'')+
    button('up-'+index,'上移',!canSave||!!busy||index===0)+button('down-'+index,'下移',!canSave||!!busy||index===config.order.length-1)+'</div></div>'+
    '<textarea data-template="'+e(id)+'" aria-label="'+e(title)+'提示正文" rows="2" maxlength="8000"'+readonly+'>'+e(text)+'</textarea>'+
    (id==='scene'?field(label(scene)+'补充要求','<textarea data-field="guidance" rows="2" maxlength="2000"'+readonly+'>'+e(config.guidance[scene]||'')+'</textarea>'):'')+'</li>';
  }
  function render(){
   if(signal.aborted)return;
   const off=busy?' disabled':'',readonly=canSave?off:' disabled',budgetOpen=q('.ws-budget')?.open;
   body.innerHTML='<section class="ws-plan-card"><div class="ws-plan-heading"><h3>配置方案</h3><span>当前使用 · '+e(active.preset?.name||'默认')+'</span></div><div class="ws-plan-picker">'+
    field('方案选择','<select data-preset-select'+(canList?off:' disabled')+'>'+plans.choices(selected)+'</select>')+
    '<div class="ws-plan-actions"><span class="ws-apply-group">'+button('preset-use',busy==='apply'?'应用中…':'应用方案',!canApply||!!busy||!chosen())+'<span role="status" data-apply-note>'+e(applyMessage)+'</span></span>'+
    button('preset-default','恢复默认',!canApply||!!busy)+button('traces','回复记录',!chosen()||!has('context.preset_replies')||!!busy)+'</div></div></section>'+
    '<section class="ws-plan-editor"><h3>编辑方案</h3><div class="ws-editor-tools"><div class="ws-actions">'+
    button('preset-new','新建',!canSave||!!busy)+button('preset-load',busy==='load'?'加载中…':'加载',!canList||!!busy||!chosen())+
    button('preset-save',busy==='save'?'保存中…':edit.id==='default'&&dirty()?'另存为':'保存',!canSave||!!busy||!!conflict||!!edit.id&&!dirty())+'</div>'+
    field('方案名称','<input data-preset-name maxlength="80"'+readonly+' value="'+e(name)+'">')+'</div>'+
    '<p class="ws-inline-note" data-edit-note role="status">'+e(editMessage)+'</p><div class="ws-conflict">'+(conflict?'<p>这份方案已在别处更新。选择要继续编辑的内容。</p>'+button('reapply','带回我的修改')+button('discard','使用最新方案'):'')+'</div>'+
    '<div class="ws-editor-block"><div class="ws-modules-heading"><h4>提示模块</h4>'+
    field('使用场景','<select data-field="scene"'+off+'>'+view.scenes.map(s=>option(s,label(s),s===scene)).join('')+'</select>')+'</div>'+
    '<ol class="ws-modules">'+config.order.map(layerRow).join('')+'</ol></div>'+
    '<details class="ws-budget"'+(budgetOpen?' open':'')+'><summary>上下文预算</summary><div class="ws-limit-grid">'+
    limits.map(k=>field(label(k),'<input data-limit="'+k+'" type="number" step="1" min="0" placeholder="沿用角色设置"'+readonly+' value="'+e(config.limits[k]??'')+'">')).join('')+'</div>'+
    button('preview',busy==='preview'?'试算中…':'试算预算',!!busy||!has('context.preview_config'))+
    '<div class="ws-result" aria-live="polite">'+result+'</div></details></section>';
  }
  async function run(kind,fn){
   if(busy||signal.aborted)return;
   const trigger=document.activeElement?.dataset.ws;
   busy=kind;render();
   try{await fn();}
   catch(error){if(!signal.aborted){if(kind==='apply'||kind==='default')applyMessage=error.message;else editMessage=error.message;}}
   finally{
    busy='';render();
    if(!signal.aborted&&trigger&&document.activeElement===document.body)q('[data-ws="'+CSS.escape(trigger)+'"]:enabled')?.focus({preventScroll:true});
   }
  }
  function confirmReplace(next){
   if(!dirty()){next();return;}
   const p=window.QibanSources.panel('替换当前编辑？',signal);if(!p)return;p.body.hidden=true;
   void p.ask('替换当前编辑？','替换').then(ok=>{p.close();if(ok&&!signal.aborted)next();});
  }
  async function apply(id){
   await run(id==='default'&&id!==selected?'default':'apply',async()=>{
    applyMessage='';
    try{
     const item=plans.get(id),answer=await request('context.preset_apply',{id,revision:item.revision,base:active.version});
     if(signal.aborted)return;
     active=answer.workspace.active;plans.put(answer.preset);selected=id;applyMessage=id==='default'?'已恢复默认':'已应用';
     updatePreview('active');
     window.dispatchEvent(new CustomEvent('qiban-context-applied',{detail:active.preset}));
    }catch(error){
     if(['edit_conflict','workspace_version','timeout'].includes(error.code)){
      const [v,p]=await Promise.all([request('context.workspace'),request('context.preset_read',{id})]);
      if(signal.aborted)return;
     active=v.active;plans.put(p);applyMessage='已重新读取，请核对后再应用。';updatePreview('active');
     }else throw error;
    }
   });
  }
  function save(){
   if(!name.trim()){q('[data-edit-note]').textContent='请填写方案名称。';q('[data-preset-name]').focus();return;}
   if(!valid())return;
   void run('save',async()=>{
    const existing=edit.id&&edit.id!=='default',id=existing?edit.id:newId;
    try{
     const answer=await request('context.preset_save',{id,revision:existing?edit.revision:null,name:name.trim(),config:copy(config)});
     if(signal.aborted)return;
     if(answer.workspace?.active)active=answer.workspace.active;
     plans.put(answer.preset);selected=answer.preset.id;applyMessage='';load(answer.preset);editMessage='已保存。';updatePreview('draft');
    }catch(error){
     if(['edit_conflict','timeout'].includes(error.code)){
      try{
       const fresh=await request('context.preset_read',{id});
       if(signal.aborted)return;
       if(fresh.name===name.trim()&&same(fresh.config,config)){plans.put(fresh);selected=id;load(fresh);editMessage='已保存。';updatePreview('draft');return;}
       conflict=fresh;plans.put(fresh);editMessage='你的输入已保留。';return;
      }catch{/* A timed-out new save may not exist yet; retain its id for a retry. */}
     }
     throw error;
    }
   });
  }
  function valid(){
   for(const input of body.querySelectorAll('input[type=number]'))if(!input.reportValidity())return false;
   return true;
  }
  function modified(affectsPreview=true,affected=[]){
   result='';editMessage='';q('.ws-result').replaceChildren();q('[data-edit-note]').textContent='';
   const saveButton=q('[data-ws=preset-save]');
   saveButton.disabled=!canSave||!!conflict||!!edit.id&&!dirty();
   saveButton.textContent=edit.id==='default'&&dirty()?'另存为':'保存';
   if(affectsPreview||previewSource!=='draft')updatePreview('draft',140,affected);
  }
  body.oninput=({target:t})=>{
   if(busy||!canSave)return;
   if(t.hasAttribute('data-preset-name')){name=t.value;modified(false);return;}
   else if(t.dataset.template){
    const id=t.dataset.template,defaults=modules.get(id).default_template;
    if(t.value===defaults&&config.templates){
     delete config.templates[id];
     if(!Object.keys(config.templates).length&&!edit.config.templates)delete config.templates;
    }
    else if(t.value!==defaults){config.templates??={};config.templates[id]=t.value;}
   }
   else if(t.dataset.field==='guidance'){if(t.value)config.guidance[scene]=t.value;else delete config.guidance[scene];}
   else if(t.dataset.limit){if(t.value==='')delete config.limits[t.dataset.limit];else config.limits[t.dataset.limit]=Number(t.value);}
   else if(t.dataset.layer){if(modules.get(t.dataset.layer)?.required)return;
    t.closest('[data-module]').dataset.enabled=String(t.checked);
    const off=new Set(config.disabled||[]);if(t.checked)off.delete(t.dataset.layer);else off.add(t.dataset.layer);
    if(off.size)config.disabled=config.order.filter(k=>off.has(k));else delete config.disabled;}
   else return;
   const item=modules.get(t.dataset.template||t.dataset.layer);
   modified(true,t.dataset.layer&&!t.checked?[]:item?.stages||[]);
  };
  body.onchange=({target:t})=>{
   if(busy)return;
   if(t.hasAttribute('data-preset-select')){
    if(t.value==='@more'){void run('list',()=>plans.list(true));return;}
    selected=t.value;applyMessage='';render();q('[data-preset-select]').focus();
   }else if(t.dataset.field==='scene'){scene=t.value;result='';updatePreview(previewSource);render();q('[data-field=scene]').focus();}
  };
  body.onclick=ev=>{
   const b=ev.target.closest('button');if(!b||b.disabled||busy)return;
   const a=b.dataset.ws;
   if(a==='preset-use')void apply(selected);
   else if(a==='preset-default')void apply('default');
   else if(a==='traces')replies({catalog:plans,selected,signal});
   else if(a==='preset-new')confirmReplace(()=>{load(def,true);updatePreview('draft');render();q('[data-preset-name]').focus();});
   else if(a==='preset-load')confirmReplace(()=>{void run('load',async()=>{const v=await request('context.preset_read',{id:selected});plans.put(v);load(v);editMessage='已加载。';updatePreview('draft');});});
   else if(a==='preset-save')save();
   else if(a==='preview'&&valid())void run('preview',async()=>{
    const v=await request('context.preview_config',{scene,config:copy(config),mode:'budget'});
    result='<h4>'+e(v.source==='synthetic'?'合成场景试算':'场景试算')+' · '+e(label(v.scene))+'</h4><div class="ws-columns"><section><h4>当前使用</h4>'+budget(v.reports.active)+
     '</section><section><h4>本次编辑</h4>'+budget(v.reports.draft)+'</section></div>'+(v.excluded||[]).map(x=>'<p>'+e(label(x.layer))+' · '+e(label(x.reason))+'</p>').join('');
    editMessage='试算完成。';
   });
   else if(a==='reapply'||a==='discard'){
    const merged=a==='reapply'?reconcile(edit.config,config,conflict.config):conflict.config;
    const nextName=a==='reapply'&&name!==edit.name?name:conflict.name;load(conflict);config=merged;name=nextName;updatePreview('draft');render();
   }else if(/^(up|down)-\d+$/.test(a)){
    const i=Number(a.split('-')[1]),j=i+(a.startsWith('up')?-1:1);
    [config.order[i],config.order[j]]=[config.order[j],config.order[i]];modified();render();
    const row=q('[data-module="'+CSS.escape(config.order[j])+'"]');
    (row.querySelector('[data-ws="'+(a.startsWith('up')?'up':'down')+'-'+j+'"]:enabled')||row.querySelector('textarea')).focus();
   }else if(b.dataset.source){
    const id=b.dataset.source;
    if(panels[id]){drafts.set('source-return',id);window.QibanSources.openPanel(...panels[id],id);}
    else window.QibanSources.openEditor({layer:id,signal,has,request});
   }
  };
  render();updatePreview('active');
  const back=drafts.get('source-return');
  if(back){drafts.delete('source-return');q('[data-source="'+CSS.escape(back)+'"]')?.focus();}
 });
})();
