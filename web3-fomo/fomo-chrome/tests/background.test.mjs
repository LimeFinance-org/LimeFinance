import {test} from 'node:test';
import assert from 'node:assert/strict';
test('standalone capture, baseline, new swap, stop, no orders',async()=>{
  const local={},session={},listeners={},alarms=new Map(),requests=[],messages=[];
  const storage=obj=>({setAccessLevel:async()=>{},get:async keys=>Object.fromEntries((typeof keys==='string'?[keys]:keys||Object.keys(obj)).map(k=>[k,obj[k]])),set:async v=>Object.assign(obj,structuredClone(v)),remove:async key=>delete obj[key]});
  const event=n=>({addListener:fn=>listeners[n]=fn});
  globalThis.chrome={storage:{local:storage(local),session:storage(session)},sidePanel:{setPanelBehavior:async v=>{assert.equal(v.openPanelOnActionClick,true);}},alarms:{get:async n=>alarms.get(n),create:async(n,v)=>alarms.set(n,v),onAlarm:event('alarm')},webRequest:{onBeforeSendHeaders:event('request')},runtime:{onConnect:event('connect')},tabs:{query:async()=>[],get:async()=>{throw Error('no tab');},reload:async()=>{}},downloads:{download:async()=>{}}};
  let swaps=[{id:'old',createdAt:new Date(Date.now()-10000).toISOString(),outTradeId:'p',outTokenAddress:'token',outNetworkId:56,outHumanAmount:1,humanUsdAmountIn:100}];
  globalThis.fetch=async(url,options)=>{
    requests.push({url,options});assert.ok(url.startsWith('https://prod-api.fomo.family/'));assert.ok(!options.method||options.method==='GET');
    const data=url.includes('/swaps')?{swaps,hasNextPage:false}:url.includes('/balances')?{balances:[{balance:{shiftedBalance:10,tokenAddress:'token'},tokenFilterResult:{priceUSD:'100',token:{networkId:56,symbol:'TEST'}},valuation:{includeInEquity:true}}],nativeEvmBalances:[]}:{id:'user-id',displayName:'User'};
    return {ok:true,status:200,text:async()=>JSON.stringify({success:true,responseObject:data}),headers:new Headers()};
  };
  await import('../background.js?test='+Date.now());
  let receive,disconnect;const port={name:'fomo-panel',postMessage:m=>messages.push(m),onMessage:{addListener:fn=>receive=fn},onDisconnect:{addListener:fn=>disconnect=fn}};
  listeners.connect(port);
  const wait=async pred=>{for(let i=0;i<200;i++){if(pred())return;await new Promise(r=>setTimeout(r,10));}throw Error('timeout');};
  await wait(()=>messages.length>0);assert.equal(alarms.get('fomo-sidebar-refresh').periodInMinutes,3);
  const auth='Bearer x.'+Buffer.from(JSON.stringify({exp:Math.floor(Date.now()/1000)+3600})).toString('base64url')+'.signature';
  listeners.request({tabId:4,initiator:'https://fomo.family',requestHeaders:[{name:'Authorization',value:auth}]});await wait(()=>session.session?.authorization===auth);
  receive({type:'add',value:'https://fomo.family/profile/unipcs'});await wait(()=>local.settings?.profiles.length===1);
  receive({type:'start'});await wait(()=>local.accounts?.unipcs?.lastSync);assert.equal(local.events.length,0);assert.equal(local.accounts.unipcs.total,1000);
  swaps=[{...swaps[0],id:'new',createdAt:new Date().toISOString()},...swaps];
  const originalNow=Date.now;Date.now=()=>originalNow()+4000;
  try{receive({type:'tick'});await wait(()=>local.events?.length===1);}finally{Date.now=originalNow;}
  assert.equal(local.events[0].swapId,'new');assert.equal(local.events[0].ratio,10);assert.equal(local.events[0].telegram,'未启用');
  receive({type:'stop'});await wait(()=>messages.at(-1)?.state?.running===false);const count=requests.length;receive({type:'tick'});await new Promise(r=>setTimeout(r,30));assert.equal(requests.length,count);
  disconnect();await new Promise(r=>setTimeout(r,30));
  assert.ok(!JSON.stringify(local).includes(auth));assert.ok(!JSON.stringify(messages).includes(auth));
});
