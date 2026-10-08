import {test} from 'node:test';
import assert from 'node:assert/strict';
import {memeBuy,legacyMemeSignal} from './fixtures/unipcs-swaps.mjs';

const realNow=Date.now;
const balances={balances:[{balance:{shiftedBalance:10,tokenAddress:'held'},tokenFilterResult:{priceUSD:100,token:{networkId:56,symbol:'HELD',info:{imageSmallUrl:'https://images.example/held.png'}}},valuation:{includeInEquity:true}}],nativeEvmBalances:[]};
const closedTrade={id:'closed-id',tokenAddress:'sold',networkId:4663,closedAt:'2026-09-06',humanTokenAmount:0,tokenMetadata:{symbol:'SOLD',networkId:4663,currentPrice:0.000123,imageLargeUrl:'https://images.example/sold.png'}};
const reply=(status,data,headers={})=>({ok:status>=200&&status<300,status,headers:new Headers(headers),text:async()=>typeof data==='string'?data:JSON.stringify(data),json:async()=>data});
const ok=data=>reply(200,{success:true,responseObject:data});
const flush=async()=>{for(let i=0;i<20;i++)await new Promise(resolve=>setImmediate(resolve));};
const wait=async condition=>{for(let i=0;i<300;i++){if(condition())return;await new Promise(resolve=>setTimeout(resolve,5));}throw new Error('test did not settle');};

async function setup(t,route,telegram={enabled:false,token:'',chatId:'-1004446627093',topicId:'1369'},initialEvents=[]){
  let now=realNow();Date.now=()=>now;
  const auth='Bearer x.'+Buffer.from(JSON.stringify({exp:Math.floor(now/1000)+7200})).toString('base64url')+'.test';
  const local={settings:{profiles:['unipcs'],interval:3,telegram},accounts:{unipcs:{userId:'user-id',profileFetchedAt:now,total:1000,equityVersion:2,updatedAt:now,positions:[{address:'held',network:'56',symbol:'HELD',price:100,value:1000,quantity:10,imageUrl:'https://images.example/held.png'}]}}};
  local.events=structuredClone(initialEvents);
  const session={session:{authorization:auth,tabId:4,capturedAt:now}},listeners={},messages=[],requests=[],navigation=[];
  const storage=obj=>({setAccessLevel:async()=>{},get:async keys=>Object.fromEntries((typeof keys==='string'?[keys]:keys||Object.keys(obj)).map(k=>[k,obj[k]])),set:async v=>Object.assign(obj,structuredClone(v)),remove:async k=>delete obj[k]});
  const event=name=>({addListener:f=>listeners[name]=f});
  globalThis.chrome={storage:{local:storage(local),session:storage(session)},sidePanel:{setPanelBehavior:async()=>{}},alarms:{get:async()=>({}),create:async()=>{},onAlarm:event('alarm')},webRequest:{onBeforeSendHeaders:event('request')},runtime:{onConnect:event('connect')},tabs:{query:async()=>[],reload:async()=>{},create:async options=>navigation.push({kind:'tab',...options})},windows:{create:async options=>navigation.push({kind:'window',...options})},downloads:{download:async()=>{}}};
  let swaps=[{id:'old',outTradeId:'held-id',outTokenAddress:'held',outNetworkId:56,outHumanAmount:1,humanUsdAmountIn:100,createdAt:new Date(now-10000).toISOString()}];
  globalThis.fetch=async(url,options)=>{
    const path=new URL(url).pathname+new URL(url).search;requests.push({url,path,options});
    if(new URL(url).host==='prod-api.fomo.family')assert.ok(!options.method||options.method==='GET','FOMO orders must never be sent');
    const custom=await route?.({path,url,options,requests,now});if(custom!==undefined)return custom;
    if(path.startsWith('/v2/users/userHandle/'))return ok({id:'user-id',displayName:'Unipcs',profilePictureLink:'https://images.example/unipcs.png'});
    if(path.includes('/swaps'))return ok({swaps,hasNextPage:false});
    if(path.endsWith('/balances'))return ok(balances);
    if(path.startsWith('/trades?'))return ok({activeTrades:[],closedTrades:[{trade:closedTrade}]});
    if(path==='/trades/'+closedTrade.id)return ok({trade:closedTrade});
    throw new Error('Unexpected test request '+path);
  };
  await import('../background.js?regression='+Math.random());
  let receive,disconnect;
  listeners.connect({name:'fomo-panel',postMessage:m=>messages.push(m),onMessage:{addListener:f=>receive=f},onDisconnect:{addListener:f=>disconnect=f}});
  await wait(()=>messages.some(m=>m.type==='state'));
  const state=()=>messages.filter(m=>m.type==='state').at(-1).state;
  const send=async(type,value,requestId)=>{receive({type,value,requestId});await flush();await wait(()=>!state().busy);await flush();return state();};
  t.after(async()=>{disconnect();await flush();Date.now=realNow;delete globalThis.chrome;delete globalThis.fetch;});
  return {local,session,messages,requests,navigation,listeners,auth,state,send,receive,advance:ms=>now+=ms,setSwaps:value=>swaps=value,newSale:()=>({id:'new-sale',inTradeId:'closed-id',inTokenAddress:'sold',inNetworkId:4663,inHumanAmount:2,humanUsdAmountOut:100,createdAt:new Date(now).toISOString()})};
}

for(const status of [401,403])test(`HTML ${status} pauses monitoring before parsing and never logs raw HTML`,async t=>{
  const h=await setup(t,()=>reply(status,'<html>private-credential-body</html>'));
  await h.send('start');assert.equal(h.state().running,false);assert.match(h.state().auth.error,new RegExp(String(status)));
  assert.ok(h.local.logs.some(l=>l.message.includes('非JSON响应')));assert.ok(!JSON.stringify(h.local.logs).includes('private-credential-body'));
  const before=h.requests.length;h.advance(10000);await h.send('tick');assert.equal(h.requests.length,before);
});

test('403 response body read failure still pauses monitoring',async t=>{
  const h=await setup(t,()=>({...reply(403,''),text:async()=>{throw Error('stream closed');}}));
  await h.send('start');assert.equal(h.state().running,false);assert.match(h.state().auth.error,/403/);
  assert.ok(h.local.logs.some(l=>l.message.includes('响应体读取失败')));
});

test('HTML 429 obeys Retry-After and suppresses ALL FOMO calls during cooldown',async t=>{
  let first=true;const h=await setup(t,()=>{if(first){first=false;return reply(429,'<html>limit</html>',{'Retry-After':'90'});}});
  await h.send('start');assert.equal(h.state().running,true);assert.equal(h.state().backoffUntil-Date.now(),90000);
  const count=h.requests.length;h.advance(89999);await h.send('tick');assert.equal(h.requests.length,count);
  h.advance(1);await h.send('tick');assert.ok(h.requests.length>count);assert.equal(h.local.accounts.unipcs.total,1000);
});

test('429 HTTP-date can request a delay longer than five minutes',async t=>{
  const h=await setup(t,({now})=>reply(429,'',{'Retry-After':new Date(now+3600000).toUTCString()}));
  await h.send('start');assert.ok(h.state().backoffUntil-Date.now()>3598000);
});

test('HTML 503 uses increasing backoff and stays recoverable',async t=>{
  const h=await setup(t,()=>reply(503,'<html>unavailable</html>'));
  await h.send('start');assert.equal(h.state().backoffUntil-Date.now(),5000);
  h.advance(4000);await h.send('tick');assert.equal(h.requests.length,1);
  h.advance(1000);await h.send('tick');assert.equal(h.requests.length,2);assert.equal(h.state().backoffUntil-Date.now(),10000);
});

test('200 HTML gateway page is logged and backs off instead of polling tightly',async t=>{
  const h=await setup(t,()=>reply(200,'<html>unexpected-login-page</html>'));
  await h.send('start');assert.equal(h.state().backoffUntil-Date.now(),5000);assert.match(h.local.accounts.unipcs.error,/不是JSON/);
  assert.ok(!JSON.stringify(h.local.logs).includes('unexpected-login-page'));
});

test('network exceptions get backoff and cannot echo credentials into logs',async t=>{
  const h=await setup(t,()=>{throw new Error('Bearer do-not-log-this');});
  await h.send('start');assert.equal(h.state().backoffUntil-Date.now(),5000);assert.ok(!JSON.stringify(h.local.logs).includes('do-not-log-this'));
});

test('batch metadata resolves closed positions, caches results, and does not replay history',async t=>{
  const h=await setup(t);h.setSwaps([{...h.newSale(),id:'old-sale',createdAt:new Date(Date.now()-10000).toISOString()}]);
  await h.send('start');assert.equal(h.local.accounts.unipcs.recent[0].symbol,'SOLD');assert.equal(h.local.accounts.unipcs.recent[0].price,0.000123);
  assert.equal(h.local.events.length,0);assert.equal(h.requests.filter(r=>r.path.startsWith('/trades?')).length,1);
  h.advance(4000);await h.send('tick');assert.equal(h.requests.filter(r=>r.path.startsWith('/trades')).length,1);
  assert.equal(h.local.settings.telegram.chatId,'-1004446627093');assert.equal(h.local.settings.telegram.topicId,'1369');
  assert.ok(!JSON.stringify(h.local).includes(h.auth));assert.ok(!JSON.stringify(h.messages).includes(h.auth));
});

test('a closed position outside the batch list is resolved by verified trade ID',async t=>{
  const h=await setup(t,({path})=>path.startsWith('/trades?')?ok({activeTrades:[],closedTrades:[]}):undefined);
  h.setSwaps([{...h.newSale(),id:'old-sale',createdAt:new Date(Date.now()-10000).toISOString()}]);
  await h.send('start');assert.equal(h.local.accounts.unipcs.recent[0].symbol,'SOLD');
  assert.equal(h.requests.filter(r=>r.path==='/trades/closed-id').length,1);
});

test('wrong token metadata is not used and missing values do not destroy account equity',async t=>{
  const wrong={...closedTrade,tokenAddress:'other-token'};
  const h=await setup(t,({path})=>path.startsWith('/trades?')?ok({activeTrades:[],closedTrades:[{trade:wrong}]}):path==='/trades/closed-id'?ok({trade:wrong}):undefined);
  h.setSwaps([{...h.newSale(),id:'old-sale',createdAt:new Date(Date.now()-10000).toISOString()}]);
  await h.send('start');assert.equal(h.local.accounts.unipcs.recent[0].symbol,'未知代币');assert.equal(h.local.accounts.unipcs.recent[0].price,null);assert.equal(h.local.accounts.unipcs.total,1000);
  const before=h.requests.filter(r=>r.path.startsWith('/trades')).length;h.advance(4000);await h.send('tick');assert.equal(h.requests.filter(r=>r.path.startsWith('/trades')).length,before);
});

test('new sale is enriched before Telegram formatting, with tiny price and no duplicate push',async t=>{
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const sent=[];const h=await setup(t,({url,options})=>{if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}},telegram);
  await h.send('start');assert.equal(sent.length,0);
  h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');
  assert.equal(sent.length,1);assert.match(sent[0].text,/卖出 SOLD/);assert.match(sent[0].text,/\$0\.000123/);assert.match(sent[0].text,/10\.00%/);assert.match(sent[0].text,/行情时间/);
  assert.equal(sent[0].message_thread_id,1369);assert.equal(sent[0].chat_id,'-1004446627093');
  h.advance(4000);await h.send('tick');assert.equal(sent.length,1);assert.equal(h.local.events.length,1);
  assert.ok(!JSON.stringify(h.local.logs).includes(telegram.token));
});

test('Telegram chain filters skip only the push and keep the signal visible',async t=>{
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369',chains:['56']};
  const sent=[];const h=await setup(t,({url,options})=>{if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}},telegram);
  await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');
  assert.equal(sent.length,0);assert.equal(h.local.events.length,1);assert.equal(h.local.events[0].telegram,'已忽略（链未勾选）');
  assert.ok(h.local.logs.some(l=>l.operation==='Telegram'&&l.message.includes('未勾选')));
});

test('Telegram chain filter saves an empty selection instead of reverting to all',async t=>{
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369',chains:['56']};
  const h=await setup(t,undefined,telegram);await h.send('settings',{interval:3,telegram:{...telegram,chains:[]}},31);
  assert.deepEqual(h.local.settings.telegram.chains,[]);assert.deepEqual(h.state().settings.telegram.chains,[]);
});

test('clearing signals persists an empty list while retaining settings, positions, history and deduplication',async t=>{
  const h=await setup(t);await h.send('start');
  const first=h.newSale();h.setSwaps([first]);h.advance(4000);await h.send('tick');assert.equal(h.local.events.length,1);
  const settings=structuredClone(h.local.settings),account=structuredClone(h.local.accounts.unipcs),requestCount=h.requests.length;
  await h.send('clear-events');
  assert.deepEqual(h.local.events,[]);assert.deepEqual(h.state().events,[]);assert.equal(h.state().running,true);
  assert.deepEqual(h.local.settings,settings);assert.deepEqual(h.local.accounts.unipcs,account);assert.equal(h.requests.length,requestCount);
  assert.ok(h.local.logs.some(l=>l.operation==='信号'&&l.message.includes('清空1条')));
  h.advance(4000);await h.send('tick');assert.equal(h.local.events.length,0);
  const second={...h.newSale(),id:'after-clear'};h.setSwaps([second,first]);h.advance(4000);await h.send('tick');
  assert.deepEqual(h.local.events.map(e=>e.swapId),['after-clear']);
});

test('clear signals works while stopped and is safe on an already empty list',async t=>{
  const h=await setup(t);await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');await h.send('stop');
  assert.equal(h.local.events.length,1);await h.send('clear-events');await h.send('clear-events');
  assert.equal(h.state().running,false);assert.deepEqual(h.local.events,[]);assert.equal(h.local.accounts.unipcs.recent.length,1);
});

test('a pending Telegram response cannot resurrect cleared signals or resend them',async t=>{
  let release;const sent=[];const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const h=await setup(t,({url,options})=>{
    if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return new Promise(resolve=>release=()=>resolve(reply(200,{ok:true})));}
  },telegram);
  t.after(()=>release?.());
  await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);h.receive({type:'tick'});await wait(()=>!!release);
  assert.equal(h.local.events.length,1);h.receive({type:'clear-events'});await wait(()=>h.local.events.length===0);
  release();await flush();await wait(()=>!h.state().busy);assert.deepEqual(h.state().events,[]);assert.equal(h.state().running,true);
  h.advance(4000);await h.send('tick');assert.equal(sent.length,1);assert.deepEqual(h.local.events,[]);
});

test('stop during metadata lookup cannot publish or restore stale account updates',async t=>{
  let release;const h=await setup(t,({path})=>path.startsWith('/trades?')?new Promise(resolve=>release=()=>resolve(ok({activeTrades:[],closedTrades:[{trade:closedTrade}]}))):undefined);
  h.setSwaps([{...h.newSale(),id:'old-sale',createdAt:new Date(Date.now()-10000).toISOString()}]);
  h.receive({type:'start'});await wait(()=>!!release);h.receive({type:'stop'});await flush();release();await flush();await wait(()=>!h.state().busy);
  assert.equal(h.state().running,false);assert.equal(h.local.events.length,0);assert.equal(h.local.accounts.unipcs.recent,undefined);
});

test('later metadata repair preserves an existing event ratio and never resends it',async t=>{
  let available=false;const sent=[];
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const h=await setup(t,({url,path,options})=>{
    if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}
    if(!available&&path.startsWith('/trades?'))return ok({activeTrades:[],closedTrades:[]});
    if(!available&&path==='/trades/closed-id')return reply(404,{success:false,message:'temporarily unavailable'});
  },telegram);
  await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');
  assert.equal(h.local.events[0].symbol,'未知代币');assert.equal(h.local.events[0].price,null);assert.equal(sent.length,1);
  const originalRatio=h.local.events[0].ratio,detectedAt=h.local.events[0].detectedAt;
  available=true;h.advance(61000);await h.send('tick');
  assert.equal(h.local.events[0].symbol,'SOLD');assert.equal(h.local.events[0].price,0.000123);
  assert.equal(h.local.events[0].ratio,originalRatio);assert.equal(h.local.events[0].detectedAt,detectedAt);assert.equal(sent.length,1);
});

test('tiny amount and ratio threshold labels are safely escaped for Telegram HTML',async t=>{
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const sent=[];const h=await setup(t,({url,options})=>{if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}},telegram);
  await h.send('start');h.setSwaps([{...h.newSale(),humanUsdAmountOut:0.0000123}]);h.advance(4000);await h.send('tick');
  assert.equal(sent.length,1);assert.ok(sent[0].text.includes('金额：&lt;$0.01'));assert.ok(sent[0].text.includes('账户占比：&lt;0.01%'));
});

test('Fomo, Binance, GMGN and Debot all open NEW TABS without creating windows or placing orders',async t=>{
  const h=await setup(t),address='0xf49725118cb0707b8706ffffe895f3ab16da7777';
  for(const site of ['binance','gmgn','fomo','debot'])await h.send('open-token',{site,network:56,address});
  assert.deepEqual(h.navigation,[
    {kind:'tab',url:'https://web3.binance.com/zh-CN/token/bsc/'+address},
    {kind:'tab',url:'https://gmgn.ai/bsc/token/'+address},
    {kind:'tab',url:'https://fomo.family/tokens/bnb/'+address},
    {kind:'tab',url:'https://debot.ai/token/bsc/'+address}
  ]);
  assert.equal(h.requests.length,0);assert.equal(h.state().running,false);
});

test('unsupported chains and malicious viewer destinations do not open anything',async t=>{
  const h=await setup(t);
  for(const value of [{site:'gmgn',network:999999,address:'asset'},{site:'binance',network:'__proto__',address:'asset'},{site:'evil',network:56,address:'asset'},{site:'fomo',network:56,address:'https://evil.example'}])await h.send('open-token',value);
  assert.equal(h.navigation.length,0);assert.equal(h.requests.length,0);assert.equal(h.messages.filter(m=>m.type==='error').length,4);
});

test('quick filter persists separately without overwriting Telegram or polling settings',async t=>{
  const telegram={enabled:false,token:'saved-local-test-token',chatId:'-1004446627093',topicId:'1369'};
  const h=await setup(t,undefined,telegram);
  await h.send('filter',{lowValue:true,minimum:'2500'},21);
  assert.equal(h.local.settings.minimum,2500);assert.equal(h.local.settings.interval,3);assert.deepEqual(h.local.settings.telegram,telegram);
  assert.deepEqual(h.messages.find(m=>m.type==='saved'),{type:'saved',operation:'filter',requestId:21});
  await h.send('settings',{interval:5,telegram:{...telegram,topicId:'1370'}},22);
  assert.equal(h.local.settings.minimum,2500);assert.equal(h.local.settings.lowValue,true);assert.equal(h.local.settings.interval,5);assert.equal(h.local.settings.telegram.topicId,'1370');
  assert.deepEqual(h.messages.filter(m=>m.type==='saved').at(-1),{type:'saved',operation:'settings',requestId:22});
  await h.send('filter',{lowValue:false,minimum:'0'});
  assert.equal(h.local.settings.minimum,0);assert.equal(h.local.settings.lowValue,false);assert.equal(h.local.settings.telegram.token,telegram.token);
});

test('invalid filter values cannot silently reset the saved threshold',async t=>{
  const h=await setup(t);await h.send('filter',{lowValue:true,minimum:2345});
  for(const minimum of ['',-1,'NaN','Infinity'])await h.send('filter',{lowValue:false,minimum});
  assert.equal(h.local.settings.minimum,2345);assert.equal(h.local.settings.lowValue,true);assert.equal(h.messages.filter(m=>m.type==='error').length,4);
});

test('hourly profile refresh captures avatars without repeated lookup on each poll',async t=>{
  const h=await setup(t);h.advance(3600001);await h.send('start');
  assert.equal(h.local.accounts.unipcs.imageUrl,'https://images.example/unipcs.png');
  assert.equal(h.requests.filter(r=>r.path.startsWith('/v2/users/userHandle/')).length,1);
  h.advance(4000);await h.send('tick');
  assert.equal(h.requests.filter(r=>r.path.startsWith('/v2/users/userHandle/')).length,1);
});

test('capturing the same token updates last-read time in a paused panel without inventing a new expiry',async t=>{
  const h=await setup(t),originalExpiry=h.state().auth.expiresAt,originalCaptured=h.state().auth.capturedAt;
  h.advance(180000);
  h.listeners.request({tabId:4,initiator:'https://fomo.family',requestHeaders:[{name:'Authorization',value:h.auth}]});
  await flush();
  assert.equal(h.state().running,false);assert.equal(h.state().auth.capturedAt,originalCaptured+180000);
  assert.equal(h.state().auth.expiresAt,originalExpiry);assert.equal(h.requests.length,0);
});

test('new webpage token updates expiry without leaking credentials into panel or persistent storage',async t=>{
  const h=await setup(t),originalExpiry=h.state().auth.expiresAt;h.advance(180000);
  const newer='Bearer x.'+Buffer.from(JSON.stringify({exp:Math.floor(Date.now()/1000)+7200})).toString('base64url')+'.next';
  h.listeners.request({tabId:4,initiator:'https://fomo.family',requestHeaders:[{name:'Authorization',value:newer}]});await flush();
  assert.equal(h.session.session.authorization,newer);assert.ok(h.state().auth.expiresAt>originalExpiry);
  assert.ok(!JSON.stringify(h.messages).includes(newer));assert.ok(!JSON.stringify(h.local).includes(newer));
});

test('Robinhood opens the verified Binance and GMGN routes in separate tabs',async t=>{
  const h=await setup(t),address='0x39dbed3a2bd333467115de45665cc57f813c4571';
  for(const site of ['binance','gmgn'])await h.send('open-token',{site,network:4663,address});
  assert.deepEqual(h.navigation,[{kind:'tab',url:'https://web3.binance.com/zh-CN/token/robinhood/'+address},{kind:'tab',url:'https://gmgn.ai/robinhood/token/'+address}]);
  assert.equal(h.requests.length,0);
});

test('old signal outside recent 100 swaps is repaired without changing ratio/time or re-sending',async t=>{
  let available=false;
  const h=await setup(t,({path})=>{
    if(!available&&path.startsWith('/trades?'))return ok({activeTrades:[],closedTrades:[]});
    if(!available&&path==='/trades/closed-id')return reply(404,{success:false,message:'pending metadata'});
  });
  await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');
  const original=structuredClone(h.local.events[0]);assert.equal(original.symbol,'未知代币');
  h.setSwaps([]);available=true;h.advance(61000);await h.send('tick');
  assert.equal(h.local.events[0].symbol,'SOLD');assert.equal(h.local.events[0].ratio,original.ratio);
  assert.equal(h.local.events[0].detectedAt,original.detectedAt);assert.equal(h.local.events[0].telegram,original.telegram);
  assert.ok(h.local.logs.some(l=>l.operation==='信号修复'));assert.equal(h.local.events.length,1);
});

test('two-sided trades fetch both missing names and do not become a guessed buy or sell',async t=>{
  const buyTrade={...closedTrade,id:'other-id',tokenAddress:'bought',tokenMetadata:{...closedTrade.tokenMetadata,symbol:'BOUGHT'}};
  const h=await setup(t,({path})=>path.startsWith('/trades?')?ok({activeTrades:[{trade:buyTrade}],closedTrades:[{trade:closedTrade}]}):undefined);
  h.setSwaps([{...h.newSale(),outTradeId:buyTrade.id,outTokenAddress:buyTrade.tokenAddress,outNetworkId:4663,outHumanAmount:1}]);
  await h.send('start');const recent=h.local.accounts.unipcs.recent[0];
  assert.equal(recent.action,'SWAP');assert.equal(recent.symbol,'SOLD → BOUGHT');assert.equal(recent.metadataPending,false);
  assert.equal(h.local.events.length,0);
});

test('unknown-name queue has priority over missing avatars and is bounded to two detail calls',async t=>{
  const h=await setup(t,({path})=>{
    if(path.startsWith('/trades?'))return ok({activeTrades:[],closedTrades:[]});
    if(path.startsWith('/trades/'))return reply(404,{success:false,message:'not found'});
  });
  h.setSwaps(Array.from({length:5},(_,i)=>({...h.newSale(),id:'sale'+i,inTradeId:'id'+i,inTokenAddress:'sold'+i})));
  await h.send('start');assert.equal(h.requests.filter(r=>r.path.startsWith('/trades/')).length,2);
  h.advance(4000);await h.send('tick');assert.equal(h.requests.filter(r=>r.path.startsWith('/trades/')).length,4);
  assert.equal(h.requests.filter(r=>r.path==='/trades/id0').length,1);
});

test('total includes otherEquity in the actual monitor and signal denominator, with breakdown logs',async t=>{
  const h=await setup(t,({path})=>path.endsWith('/balances')?ok({...balances,otherEquity:250}):undefined);
  await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');
  assert.equal(h.local.accounts.unipcs.total,1250);assert.equal(h.local.events[0].ratio,8);
  assert.ok(h.local.logs.some(l=>l.operation==='资产汇总'&&l.message.includes('otherEquity $250')&&l.message.includes('总资产$1,250')));
});

test('missing user-avatar field is retried after a minute, not on every three-second poll',async t=>{
  const h=await setup(t);await h.send('start');h.advance(4000);await h.send('tick');
  assert.equal(h.requests.filter(r=>r.path.startsWith('/v2/users/userHandle/')).length,0);
  h.advance(60000);await h.send('tick');assert.equal(h.local.accounts.unipcs.imageUrl,'https://images.example/unipcs.png');
  assert.equal(h.requests.filter(r=>r.path.startsWith('/v2/users/userHandle/')).length,1);
});

test('selling out retains previous holding metadata instead of reverting to an unknown coin',async t=>{
  const h=await setup(t,({path})=>path.endsWith('/balances')?ok({balances:[],nativeEvmBalances:[]}):undefined);
  await h.send('start');h.setSwaps([{...h.newSale(),inTradeId:'held-id',inTokenAddress:'held',inNetworkId:56}]);h.advance(4000);await h.send('tick');
  assert.equal(h.local.accounts.unipcs.positions.length,0);assert.equal(h.local.events[0].symbol,'HELD');
  assert.equal(h.local.accounts.unipcs.positionMetadata[0].symbol,'HELD');
});

test('invalid valuation is explained, not retried tightly or displayed as zero',async t=>{
  const h=await setup(t,({path})=>path.endsWith('/balances')?ok({...balances,otherEquity:'invalid'}):undefined);
  h.advance(31000);await h.send('start');
  assert.equal(h.local.accounts.unipcs.total,null);assert.match(h.local.accounts.unipcs.totalError,/otherEquity/);
  assert.ok(h.local.logs.some(l=>l.operation==='资产汇总'&&l.level==='WARN'&&l.message.includes('原因')));
  h.advance(4000);await h.send('tick');assert.equal(h.requests.filter(r=>r.path.endsWith('/balances')).length,1);
});

test('image failure logs are rate-limited and contain no signed image URL query',async t=>{
  const h=await setup(t);await h.send('image-error',{label:'Avatar',host:'images.example',url:'https://images.example/a?signature=secret-query'});
  await h.send('image-error',{label:'Avatar',host:'images.example'});
  const entries=h.local.logs.filter(l=>l.operation==='头像');assert.equal(entries.length,1);
  assert.match(entries[0].message,/images.example/);assert.ok(!JSON.stringify(h.local.logs).includes('secret-query'));
});

test('upgrade recomputes cached failed equity immediately and restores signal ratios',async t=>{
  const h=await setup(t,({path})=>path.endsWith('/balances')?ok({...balances,nativeEvmBalances:[{networkId:4663,balance:'4459540000000000000'}],otherEquity:250}):undefined);
  Object.assign(h.local.accounts.unipcs,{equityVersion:1,total:null,complete:false,totalError:'原生币余额缺少美元估值'});
  await h.send('start');assert.equal(h.local.accounts.unipcs.total,1250);assert.equal(h.local.accounts.unipcs.totalError,'');
  assert.equal(h.local.accounts.unipcs.equityVersion,2);assert.equal(h.requests.filter(r=>r.path.endsWith('/balances')).length,1);
  h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');assert.equal(h.local.events[0].ratio,8);
});

test('saved screenshot mismatch is repaired on baseline without replaying Telegram or old trades',async t=>{
  const seed=legacyMemeSignal(),sent=[];
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const trade={id:memeBuy.outTradeId,tokenAddress:memeBuy.outTokenAddress,networkId:4663,tokenMetadata:{symbol:'MEME',networkId:4663,currentPrice:0.05,imageSmallUrl:'https://images.example/meme.png'}};
  const h=await setup(t,({url,path,options})=>{
    if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}
    if(path.startsWith('/trades?'))return ok({activeTrades:[{trade}],closedTrades:[]});
  },telegram,[seed]);
  assert.equal(h.state().events.length,0,'legacy ambiguous signals are not displayed');
  h.setSwaps([memeBuy]);await h.send('start');
  const repaired=h.state().events[0];assert.equal(repaired.action,'BUY');assert.equal(repaired.symbol,'MEME');assert.equal(repaired.value,31857.22);
  assert.equal(repaired.quantity,745098.65);assert.equal(repaired.ratio,null);assert.equal(repaired.telegram,seed.telegram);
  assert.equal(repaired.createdAt,seed.createdAt);assert.equal(repaired.detectedAt,seed.detectedAt);assert.equal(sent.length,0);
  assert.equal(h.state().accounts.unipcs.recent[0].value,31857.22);
  const repairCount=h.local.logs.filter(l=>l.operation==='信号修复').length;
  h.advance(4000);await h.send('tick');assert.equal(sent.length,0);assert.equal(h.state().events.length,1);
  assert.equal(h.local.logs.filter(l=>l.operation==='信号修复').length,repairCount);
});

test('post-start ambiguous trade waits for confirmation, keeps first equity and sends exactly once; baseline never sends',async t=>{
  let otherEquity=0;const sent=[];
  const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const h=await setup(t,({url,path,options})=>{
    if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}
    if(path.endsWith('/balances'))return ok({...balances,otherEquity});
  },telegram);
  const baseline={...h.newSale(),id:'old-unknown',createdAt:new Date(Date.now()-10000).toISOString(),inTradeId:null,outTokenAddress:'other',outNetworkId:4663};
  h.setSwaps([baseline]);await h.send('start');
  const unresolved={...h.newSale(),id:'late-new',inTradeId:null,outTokenAddress:'other',outNetworkId:4663};
  h.setSwaps([unresolved,baseline]);h.advance(4000);await h.send('tick');const firstAt=Date.now();
  assert.equal(h.local.events.length,0);assert.equal(h.state().accounts.unipcs.recent.length,0);assert.equal(sent.length,0);
  h.advance(4000);await h.send('tick');assert.equal(sent.length,0);
  assert.equal(h.local.logs.filter(l=>l.operation==='信号待确认').length,1,'pending logs do not repeat every poll');
  otherEquity=1000;h.advance(31000);h.setSwaps([{...unresolved,inTradeId:'closed-id'},{...baseline,inTradeId:'closed-id'}]);await h.send('tick');
  assert.equal(h.local.accounts.unipcs.total,2000);assert.equal(h.state().events.length,1);assert.equal(sent.length,1);
  const event=h.state().events[0];assert.equal(event.swapId,'late-new');assert.equal(event.action,'SELL');assert.equal(event.symbol,'SOLD');
  assert.equal(event.detectedAt,firstAt);assert.equal(event.accountTotalAtDetection,1000);assert.equal(event.ratio,10);assert.match(sent[0].text,/10\.00%/);
  assert.ok(event.confirmedAt>event.detectedAt);assert.equal(event.correctedAt,undefined);
  h.advance(4000);await h.send('tick');assert.equal(sent.length,1);assert.equal(h.local.events.length,1);
});

test('incoming/outgoing balance changes and transfer arrays never produce new trade signals',async t=>{
  let quantity=10;
  const fakeTransfers=[{id:'transfer-in',outTradeId:'fake',outTokenAddress:'held',outNetworkId:56,createdAt:new Date().toISOString()},{id:'transfer-out',inTradeId:'fake',inTokenAddress:'held',inNetworkId:56,createdAt:new Date().toISOString()}];
  const h=await setup(t,({path})=>{
    if(path.includes('/swaps'))return ok({swaps:[],transfers:fakeTransfers});
    if(path.endsWith('/balances'))return ok({balances:[{...balances.balances[0],balance:{shiftedBalance:quantity,tokenAddress:'held'}}]});
  });
  await h.send('start');quantity=100;h.advance(31000);await h.send('tick');assert.equal(h.local.accounts.unipcs.total,10000);
  quantity=0;h.advance(31000);await h.send('tick');assert.equal(h.local.accounts.unipcs.total,0);
  assert.equal(h.local.events.length,0);assert.equal(h.state().accounts.unipcs.recent.length,0);
  assert.ok(!h.requests.some(r=>r.url.startsWith('https://api.telegram.org/')));
});

test('off-platform and same-asset rows are skipped; legitimate cross-chain cash-to-token buy remains eligible',async t=>{
  const sent=[];const telegram={enabled:true,token:'123456:abcdefghijklmnopqrstuvwxyz1234567890',chatId:'-1004446627093',topicId:'1369'};
  const h=await setup(t,({url,options})=>{if(url.startsWith('https://api.telegram.org/')){sent.push(JSON.parse(options.body));return reply(200,{ok:true});}},telegram);
  await h.send('start');
  const buy={id:'cash-buy',createdAt:new Date(Date.now()).toISOString(),inTokenAddress:memeBuy.inTokenAddress,inNetworkId:1399811149,outTokenAddress:'held',outNetworkId:56,outHumanAmount:5,humanUsdAmountIn:500,isOffPlatform:false,isCrossmint:true,provider:'RELAY'};
  const moved={...h.newSale(),id:'move',outTokenAddress:'sold',outNetworkId:4663};
  h.setSwaps([{...h.newSale(),id:'off-platform',isOffPlatform:true},moved,buy]);h.advance(4000);await h.send('tick');
  assert.deepEqual(h.state().events.map(e=>e.swapId),['cash-buy']);assert.deepEqual(h.state().accounts.unipcs.recent.map(e=>e.swapId),['cash-buy']);
  assert.equal(sent.length,1);assert.match(sent[0].text,/买入 HELD/);assert.equal(h.local.events[0].directionSource,'cash-in');
  const filtered=h.local.logs.filter(l=>l.operation==='信号过滤');assert.equal(filtered.length,2);
  h.advance(4000);await h.send('tick');assert.equal(sent.length,1);assert.equal(h.local.logs.filter(l=>l.operation==='信号过滤').length,2);
});

test('trade-detail transfer lists only enrich metadata and cannot become extra signals',async t=>{
  const transfer={id:'never-a-signal',createdAt:new Date().toISOString(),outTradeId:'closed-id',outTokenAddress:'sold',outNetworkId:4663};
  const h=await setup(t,({path})=>path.startsWith('/trades?')?ok({activeTrades:[],closedTrades:[{trade:closedTrade,transfers:[transfer],swaps:[transfer]}]}):undefined);
  await h.send('start');h.setSwaps([h.newSale()]);h.advance(4000);await h.send('tick');
  assert.equal(h.local.events.length,1);assert.equal(h.local.events[0].swapId,'new-sale');assert.equal(h.local.events[0].symbol,'SOLD');
});

for(const action of ['clear-events','stop'])test(`${action} discards unconfirmed candidates without replay on later confirmation`,async t=>{
  const h=await setup(t);await h.send('start');
  const raw={...h.newSale(),inTradeId:null};h.setSwaps([raw]);h.advance(4000);await h.send('tick');assert.equal(h.local.events.length,0);
  await h.send(action);h.setSwaps([{...raw,inTradeId:'closed-id'}]);h.advance(4000);await h.send(action==='stop'?'start':'tick');
  assert.equal(h.local.events.length,0);
});

test('several new swaps in one response retain newest-first signal order',async t=>{
  const h=await setup(t);await h.send('start');h.advance(3000);
  h.setSwaps([{...h.newSale(),id:'newer'},{...h.newSale(),id:'older',createdAt:new Date(Date.now()-2000).toISOString()}]);
  await h.send('tick');assert.deepEqual(h.state().events.map(e=>e.swapId),['newer','older']);
});

test('clear during in-flight enrichment also cancels unpublished candidates and does not send them later',async t=>{
  let blocking=false,release;
  const h=await setup(t,({path})=>blocking&&path.startsWith('/trades?')?new Promise(resolve=>release=()=>resolve(ok({activeTrades:[],closedTrades:[{trade:closedTrade}]}))):undefined);
  t.after(()=>release?.());await h.send('start');blocking=true;
  h.setSwaps([h.newSale()]);h.advance(4000);h.receive({type:'tick'});await wait(()=>!!release);
  h.receive({type:'clear-events'});await flush();release();await flush();await wait(()=>!h.state().busy);
  assert.equal(h.local.events.length,0);assert.equal(h.state().running,true);
  h.advance(4000);await h.send('tick');assert.equal(h.local.events.length,0);
});

test('cash reuses the scheduled balances response, never requests another endpoint or retries missing cash tightly',async t=>{
  let includeCash=true;
  const cashRow={balance:{tokenAddress:'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',shiftedBalance:100},tokenFilterResult:{token:{symbol:'USDC',networkId:1399811149}},valuation:{includeInEquity:true}};
  const h=await setup(t,({path})=>path.endsWith('/balances')?ok({...balances,balances:[...balances.balances,...(includeCash?[cashRow]:[])]}):undefined);
  h.advance(31000);await h.send('start');assert.equal(h.local.accounts.unipcs.cashUsd,100);assert.equal(h.local.accounts.unipcs.total,1100);
  const requestCount=h.requests.filter(r=>r.path.endsWith('/balances')).length;assert.equal(requestCount,1);
  h.advance(4000);await h.send('tick');assert.equal(h.requests.filter(r=>r.path.endsWith('/balances')).length,requestCount);
  includeCash=false;h.advance(31000);await h.send('tick');assert.equal(h.local.accounts.unipcs.cashUsd,null);assert.equal(h.local.accounts.unipcs.cashStatus,'missing');
  const afterMissing=h.requests.filter(r=>r.path.endsWith('/balances')).length;
  h.advance(4000);await h.send('tick');assert.equal(h.requests.filter(r=>r.path.endsWith('/balances')).length,afterMissing);
  assert.ok(!h.requests.some(r=>/cash|usdc|available/i.test(r.path)));assert.equal(h.local.events.length,0);
});

test('a failed balances request clears stale cash and never leaves a spendable-looking previous value',async t=>{
  let fail=false;
  const h=await setup(t,({path})=>{
    if(!path.endsWith('/balances'))return;
    if(fail)return reply(503,{success:false,message:'unavailable'});
    return ok({balances:[{balance:{tokenAddress:'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',shiftedBalance:100},tokenFilterResult:{token:{networkId:1399811149}}}]});
  });
  h.advance(31000);await h.send('start');assert.equal(h.local.accounts.unipcs.cashUsd,100);
  fail=true;h.advance(31000);await h.send('tick');assert.equal(h.local.accounts.unipcs.cashUsd,null);assert.equal(h.local.accounts.unipcs.cashStatus,'error');
  assert.equal(h.local.accounts.unipcs.total,null);assert.match(h.local.accounts.unipcs.cashError,/请求失败/);
});
