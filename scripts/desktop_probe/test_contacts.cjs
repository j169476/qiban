const test=require('node:test'),assert=require('node:assert/strict');
const page=require('./contacts_test_harness.cjs');
const check=(picker,n=0)=>{const box=picker.list.children[n].children[0].children[0];box.checked=true;box.onchange();};
for (const remote of [false,true]) test('WeChat uses the bridge page without native directory discovery, remote='+remote,async()=>{
 const p=page('audience.js');p.window.QibanRemote={active:remote};p.update(true);await p.enter('wechat');
 const picker=p.picker('audience-contact-picker');await picker.sync.onclick();
 await p.leave();p.update(false);p.update(true);await p.enter('wechat');
 assert.equal(p.requests.length,0);assert.equal(picker.list.children.length,0);
});
test('QQ uses the same ten-row picker; entry and manual refresh sync, search never does',async()=>{
 const p=page('qq.js'),state={state:'selected',busy:false,accounts:[],selected:{uin:'10001',label:'测试'},revision:1,targets:{private_targets:['20000'],groups:[],authorized:true},directory:{private_targets:Array.from({length:24},(_,i)=>({id:String(20000+i),label:'备注'+i,nickname:'昵称'+i})),groups:[]}};
 p.update(true);await p.reply(p.requests.at(-1),state);await p.enter('qq');await p.reply(p.requests.at(-1),state);assert.equal(p.requests.at(-1).operation,'qq.directory');await p.reply(p.requests.at(-1),{});await p.reply(p.requests.at(-1),state);
 const picker=p.picker('qq-contact-picker'),count=p.requests.length;assert.equal(picker.list.children.length,10);
 picker.search.value='昵称2';picker.search.oninput();assert.equal(picker.list.children.length,5);check(picker);assert.equal(p.requests.length,count);assert.equal(p.node('qq-private-targets').value,'20000\n20002');
 picker.search.value='';picker.search.oninput();picker.pager.children[3].value='3';picker.pager.children[4].onclick();assert.equal(picker.list.children.length,4);
 await p.enter('qq');assert.equal(p.requests.length,count);await p.leave();await p.enter('qq');await p.reply(p.requests.at(-1),state);assert.equal(p.requests.at(-1).operation,'qq.directory');
 p.update(false);await p.reply(p.requests.at(-1),{});assert.equal(picker.list.children.length,0);
});
