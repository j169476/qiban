/* Linux exposes explicitly paired private chats through its signed-in desktop. */
(() => {
 'use strict';
 const panel = document.getElementById('linux-bridge-panel');
 const form = panel.querySelector('[data-bridge-pair]');
 const heading = panel.querySelector('[data-bridge-heading]');
 const notice = panel.querySelector('[data-bridge-notice]');
 const list = panel.querySelector('[data-bridge-routes]');
 const model = panel.querySelector('[data-bridge-model]');
 const reload = panel.querySelector('[data-bridge-refresh]');
 const open = panel.querySelector('[data-bridge-open]');
 const dialog = panel.querySelector('#linux-login-view');
 const image = dialog.querySelector('[data-login-qr]');
 const loginStatus = dialog.querySelector('[data-login-status]');
 let session, platform, controller, state, busy = false;
 let login, timer;

 function clearImage() { image.hidden=true; image.removeAttribute('src'); }
 function closeLogin() {
  const previous=login; login=null;
  clearTimeout(timer); clearImage();
  if(dialog.open) dialog.close();
  if(!previous)return;
  previous.controller.abort();
  if(!previous.finished)void window.QibanWorkspace.call('bridge.login_close',{platform:previous.platform},new AbortController().signal).catch(()=>{});
 }
 function finishLogin(item, message) {
  clearImage(); loginStatus.textContent=message;
  if(login!==item || item.finished)return;
  item.finished=true;
  void window.QibanWorkspace.call('bridge.login_close',{platform:item.platform},item.controller.signal).catch(()=>{});
 }
 async function pollLogin(item) {
  if(login!==item || item.controller.signal.aborted || item.finished || document.hidden)return;
  if(Date.now()>=item.expires){finishLogin(item,'本次登录展示已结束。请关闭后重新打开。');return;}
  try {
   const value=await window.QibanWorkspace.call('bridge.login_view',{platform:item.platform},item.controller.signal);
   if(login!==item || item.controller.signal.aborted || document.hidden)return;
   if(value.state==='scan'){
    if(typeof value.image!=='string'||value.image.length>512*1024||
       !/^data:image\/png;base64,iVBORw0KGgo[A-Za-z0-9+/]*={0,2}$/.test(value.image)){
     finishLogin(item,'服务器返回的登录二维码不可用。');return;
    }
    image.src=value.image;image.hidden=false;
    loginStatus.textContent='请用手机官方客户端扫描二维码并确认登录。';
   } else if(value.state==='waiting'){
    clearImage();loginStatus.textContent='正在等待官方客户端提供登录二维码……';
   } else if(value.state==='complete'){
    closeLogin();
    notice.textContent='服务器客户端已登录。';
    return;
   } else {
    finishLogin(item,value.message||'本次登录需要在 Linux 客户端继续。');return;
   }
   timer=setTimeout(()=>pollLogin(item),2000);
  } catch(error) {
   if(login===item&&!item.controller.signal.aborted)finishLogin(item,error.message||'登录展示已中断。');
  }
 }
 async function openLogin() {
  if(!controller || !state || busy || login || document.hidden)return;
  const item={platform,controller:new AbortController(),expires:Date.now()+120000,finished:false};
  login=item;clearImage();
  dialog.querySelector('#linux-login-title').textContent=(platform==='qq'?'QQ':'微信')+' · 服务器登录';
  loginStatus.textContent='正在打开服务器客户端……';dialog.showModal();
  try {
   await window.QibanWorkspace.call(item.platform+'.client_login',{},item.controller.signal);
   if(login===item&&!item.controller.signal.aborted)await pollLogin(item);
  } catch(error) {
   if(login===item&&!item.controller.signal.aborted)finishLogin(item,error.message||'服务器客户端未能打开。');
  }
 }
 dialog.querySelector('[data-login-close]').onclick=closeLogin;
 dialog.addEventListener('cancel',event=>{event.preventDefault();closeLogin();});
 document.addEventListener('visibilitychange',()=>{if(document.hidden)closeLogin();});

 function update() {
  const ready = !!state && !busy;
  open.disabled = !ready;
  reload.disabled = busy;
  form.querySelector('button').disabled = !ready || state.running;
  form.elements.account.readOnly = !!state?.account;
  form.elements.incoming_prefix.required = platform === 'wechat' && !form.elements.self_chat.checked;
  panel.querySelector('[data-bridge-prefix]').hidden = !form.elements.incoming_prefix.required;
  for (const button of list.querySelectorAll('button')) button.disabled = !ready;
 }

 function show(value) {
  state = value;
  if (value.account) form.elements.account.value = value.account;
  model.textContent = value.model_ready ? '平台来信使用服务器配置的 API 项目。' :
    '可配对私聊。要让角色自动回应平台来信，请在服务器配置单独计费的 API 项目。';
  list.replaceChildren();
  if (!value.routes.length) list.textContent = '尚未配对私聊。';
  for (const item of value.routes) {
   const row = document.createElement('p');
   row.append(document.createTextNode(item.title + ' · ' + item.target + (item.enabled ? ' · 已启用 ' : ' · 已停用 ')));
   if (item.enabled) {
    const revoke = document.createElement('button');
    revoke.type = 'button'; revoke.className = 'secondary'; revoke.textContent = '停用';
    revoke.onclick = () => run('bridge.revoke', {platform, account:value.account, target:item.target, expected:item.version});
    row.append(revoke);
   }
   list.append(row);
  }
 }

 async function run(op, args) {
  if (!controller || busy) return;
  const signal = controller.signal, current = platform;
  busy = true; update(); notice.textContent = '正在处理…';
  try {
   const result = await window.QibanWorkspace.call(op, args, signal);
   if (signal.aborted) return;
   if (op === 'bridge.status') show(result);
   else {
    const latest = await window.QibanWorkspace.call('bridge.status', {platform:current}, signal);
    if (signal.aborted) return;
    show(latest);
   }
   if (op === 'bridge.pair') form.elements.witness.value = '';
   notice.textContent = op === 'bridge.pair' ? '配对已保存。' : op === 'bridge.revoke' ? '此会话已停用。' : '';
  } catch (e) {
   if (!signal.aborted) notice.textContent = e.message;
  } finally {
   if (!signal.aborted) { busy = false; update(); }
  }
 }

 function select() {
  const remote = !!window.QibanRemote?.active;
  document.body.toggleAttribute('data-linux-bridge', remote);
  const tab = document.body.dataset.tabPlatforms;
  const next = remote && session && document.body.dataset.navPage === 'platforms' &&
    ['qq','wechat'].includes(tab) ? tab : null;
  if (platform === next) return;
  closeLogin();
  controller?.abort(); controller = null; platform = next;
  state = null; busy = false; form.reset(); list.replaceChildren(); notice.textContent = ''; model.textContent = '';
  panel.hidden = !next;
  if (!next) return;
  controller = new AbortController();
  heading.textContent = (next === 'qq' ? 'QQ' : '微信') + ' · Linux 会话配对';
  void run('bridge.status', {platform:next});
 }
 form.onsubmit = e => {
  e.preventDefault();
  const values = Object.fromEntries(new FormData(form));
  values.self_chat = form.elements.self_chat.checked;
  if (!form.elements.incoming_prefix.required) values.incoming_prefix = '';
  values.expected = state?.routes.find(r => r.target === values.target)?.version ?? null;
  void run('bridge.pair', {platform, ...values});
 };
 form.elements.self_chat.onchange = update;
 reload.onclick = () => run('bridge.status', {platform});
 open.onclick = openLogin;
 window.addEventListener('qiban-management-state', ({detail}) => {
  const next = detail.ready && !detail.locked ? detail.roomSession : null;
  if (next !== session) { controller?.abort(); platform = undefined; session = next; }
  select();
 });
 window.addEventListener('qiban-nav-change', select);
 window.addEventListener('qiban-tab-change', select);
 window.chrome?.webview?.addEventListener('message', ({data}) => {
  if (data.type === 'service') {if(!data.ready)closeLogin(); select();}
 });
})();
