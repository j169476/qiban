const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');

function page(viewResult) {
 const elements=new Map(),events=new Map(),calls=[],timers=new Map();
 let nextTimer=0,service;
 const node=key=>{
  if(!elements.has(key))elements.set(key,{hidden:false,open:false,querySelector:node,querySelectorAll:()=>[],
   replaceChildren(){},reset(){},toggleAttribute(){},showModal(){this.open=true;},close(){this.open=false;},
   removeAttribute(key){delete this[key];},addEventListener(key,fn){events.set(key,fn);}});
  return elements.get(key);
 };
 const form=node('[data-bridge-pair]');
 form.elements={account:{},self_chat:{},incoming_prefix:{}};
 const body=node('body');body.dataset={navPage:'platforms',tabPlatforms:'qq'};
 const document={hidden:false,body,getElementById:node,addEventListener:(k,f)=>events.set(k,f)};
 const window={QibanRemote:{active:true},addEventListener:(k,f)=>events.set(k,f),
  chrome:{webview:{addEventListener:(_,fn)=>service=fn}},
  QibanWorkspace:{async call(op,args,signal){calls.push({op,args,signal});
   if(op==='bridge.status')return {routes:[],running:false};
   if(op==='bridge.login_view')return viewResult();return {};
  }}};
 vm.runInNewContext(fs.readFileSync(path.join(__dirname,'Assets/linux-bridges.js'),'utf8'),
  {document,window,AbortController,setTimeout(f){timers.set(++nextTimer,f);return nextTimer;},clearTimeout:id=>timers.delete(id)});
 return {node,events,calls,timers,document,async enter(){events.get('qiban-management-state')({detail:{ready:true,locked:false,roomSession:'s1'}});await new Promise(setImmediate);},
  async open(){await node('[data-bridge-open]').onclick();},disconnect(){service({data:{type:'service',ready:false}});}};
}

test('the platform page requests a QR only after a click, and closing discards it',async()=>{
 const uri='data:image/png;base64,iVBORw0KGgo=';
 const p=page(()=>({state:'scan',image:uri}));await p.enter();
 assert.deepEqual(p.calls.map(c=>c.op),['bridge.status']);await p.open();
 assert.equal(p.node('[data-login-qr]').src,uri);assert.equal(p.timers.size,1);
 p.node('[data-login-close]').onclick();
 assert.equal(p.node('#linux-login-view').open,false);
 assert.equal(p.node('[data-login-qr]').src,undefined);
 assert.equal(p.timers.size,0);assert.equal(p.calls.at(-1).op,'bridge.login_close');
});
test('a completed login stops polling without displaying a supplied image',async()=>{
 const p=page(()=>({state:'complete',image:'data:image/png;base64,ignored'}));await p.enter();await p.open();
 assert.equal(p.timers.size,0);assert.equal(p.node('[data-login-qr]').src,undefined);
 assert.equal(p.node('#linux-login-view').open,false);
 assert.equal(p.node('[data-bridge-notice]').textContent,'服务器客户端已登录。');
 p.node('[data-login-close]').onclick();assert.equal(p.calls.filter(c=>c.op==='bridge.login_close').length,1);
});
test('login guidance stays visible, and a late success cannot mark another platform signed in',async()=>{
 const result=page(()=>({state:'unavailable',message:'请在 Linux 客户端完成。'}));
 await result.enter();await result.open();
 assert.equal(result.node('#linux-login-view').open,true);
 assert.equal(result.node('[data-login-status]').textContent,'请在 Linux 客户端完成。');
 let respond;const p=page(()=>new Promise(resolve=>respond=resolve));await p.enter();const started=p.open();await new Promise(setImmediate);
 p.document.body.dataset.tabPlatforms='wechat';p.events.get('qiban-tab-change')();
 respond({state:'complete'});await started;await new Promise(setImmediate);
 assert.equal(p.node('#linux-login-view').open,false);
 assert.equal(p.node('[data-bridge-notice]').textContent,'');
 assert.equal(p.calls.filter(c=>c.op==='bridge.login_close').length,1);
});
test('late responses after hiding the window or disconnecting cannot restore the QR',async()=>{
 for(const event of ['hide','disconnect']){
  let respond;const p=page(()=>new Promise(resolve=>respond=resolve));await p.enter();
  const started=p.open();await new Promise(setImmediate);
  if(event==='hide'){p.document.hidden=true;p.events.get('visibilitychange')();}else p.disconnect();
  respond({state:'scan',image:'data:image/png;base64,iVBORw0KGgo='});await started;
  assert.equal(p.node('[data-login-qr]').src,undefined);assert.equal(p.timers.size,0);
  assert.equal(p.node('#linux-login-view').open,false);
 }
});
