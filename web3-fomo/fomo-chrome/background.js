import {API,defaults,handleOf,tokenExpiry,parseBalances,swapSignal,swapSides,assetMetadata,signalNeedsMetadata,rawSwapFromSignal,reconcileSignal,signalDisposition,isTradeSignal,sameAsset,newSwaps,beijing,safePreview,redact,retryAfterMs,metadataFromTrade,formatPrice,formatQuantity,formatMoney,formatPercent,safeImageUrl,tokenLinks,normalizeTelegramChains,telegramChainOf} from './core.js';
import {CopyEngine} from './gmgn-engine.js';
let settings=structuredClone(defaults), accounts={}, events=[], logs=[], running=false, busy=false, generation=0, due=0, startAt=0, backoffUntil=0;
const ports=new Set(), seen=new Map(), pendingSignals=new Map(), REFRESH='fomo-sidebar-refresh';
const imageWarnings=new Map();
let backoffReason='', transientFailures=0, lastAuthBroadcastAt=0;
let saveQueue=Promise.resolve();
let gmgnSaveQueue=Promise.resolve();
const copyEngine=new CopyEngine({
  session:chrome.storage.session,log,canTrade:()=>running&&ports.size>0,
  persist:value=>{const snapshot=structuredClone(value);gmgnSaveQueue=gmgnSaveQueue.catch(()=>{}).then(()=>chrome.storage.local.set({gmgn:snapshot}));return gmgnSaveQueue;},
  changed:()=>{void save().then(broadcast).catch(()=>{});},
  sound:id=>{for(const port of ports){try{port.postMessage({type:'gmgn-sound',id});break;}catch{}}}
});
const ready=(async()=>{
  await chrome.storage.local.setAccessLevel({accessLevel:'TRUSTED_CONTEXTS'});
  const saved=await chrome.storage.local.get(['settings','accounts','events','logs','gmgn']);
  settings={...defaults,...saved.settings,telegram:{...defaults.telegram,...saved.settings?.telegram}};
  accounts=saved.accounts||{};events=(saved.events||[]).slice(0,500);logs=(saved.logs||[]).slice(0,5000);
  await copyEngine.load(saved.gmgn);
  await chrome.sidePanel.setPanelBehavior({openPanelOnActionClick:true});
  if(!await chrome.alarms.get(REFRESH))await chrome.alarms.create(REFRESH,{periodInMinutes:3});
})();
function log(level,operation,message){logs.unshift({time:Date.now(),level,operation,message:redact(message)});logs.length=Math.min(logs.length,5000);}
function save(){saveQueue=saveQueue.catch(()=>{}).then(()=>chrome.storage.local.set({settings,accounts,events:events.slice(0,500),logs:logs.slice(0,5000)}));return saveQueue;}
async function snapshot(){const {session,authError}=await chrome.storage.session.get(['session','authError']);return {gmgn:copyEngine.snapshot(),settings,accounts:Object.fromEntries(Object.entries(accounts).map(([handle,account])=>[handle,{...account,recent:account.recent?.filter(isTradeSignal)}])),events:events.filter(isTradeSignal),logs:logs.slice(0,100),logCount:logs.length,running,busy,backoffUntil,backoffReason,auth:{capturedAt:session?.capturedAt,expiresAt:session?tokenExpiry(session.authorization):0,tabId:session?.tabId,error:authError||'',available:!!session&&tokenExpiry(session.authorization)>Date.now()}};}
async function broadcast(){const s=await snapshot();for(const p of ports){try{p.postMessage({type:'state',state:s});}catch{ports.delete(p);}}}
function clearPendingSignals(){for(const pending of pendingSignals.values())pending.clear();pendingSignals.clear();}
function stop(reason){running=false;generation++;seen.clear();clearPendingSignals();copyEngine.stop(reason);if(reason)log('INFO','监控',reason);}
function markError(error,operation){log('ERROR',operation,error.message);}
function mayRequest(run){return running&&run===generation&&Date.now()>=backoffUntil;}
function deferRetry(run,reason,delay){
  if(run!==generation)return;
  backoffUntil=Math.max(backoffUntil,Date.now()+delay);backoffReason=reason;
  log('WARN','退避',`${reason}；${Math.ceil((backoffUntil-Date.now())/1000)}秒后重试`);
}
function transientRetry(run,reason){deferRetry(run,reason,Math.min(60000,5000*2**Math.min(transientFailures++,4)));}
async function api(path,run){
  if(!mayRequest(run))throw new Error('监控已暂停或处于退避等待，跳过请求');
  const {session}=await chrome.storage.session.get('session');
  if(!session||tokenExpiry(session.authorization)<=Date.now()){
    const message='尚未取得有效FOMO凭证，监控已暂停；请在登录后的FOMO页面刷新一次';
    if(run===generation){stop(message);await chrome.storage.session.set({authError:message});}
    throw new Error(message);
  }
  if(!mayRequest(run))throw new Error('监控已暂停或处于退避等待，跳过请求');
  const begun=Date.now();log('INFO','请求',`GET ${path}；Authorization=<已隐藏>；无请求体`);
  let response;
  try {
    response=await fetch(API+path,{headers:{Authorization:session.authorization,'X-Supported-Chains':'1,56,143,4663,8453,1399811149'},credentials:'include',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(15000)});
  }catch{
    const message='网络连接失败或请求超时';log('ERROR','网络',`GET ${path}；${Date.now()-begun}ms；${message}`);
    transientRetry(run,message);throw new Error(message);
  }
  // HTTP control must run before body parsing: gateways often return HTML, not JSON.
  let failure='';
  if(response.status===401||response.status===403){
    failure=`FOMO拒绝请求 HTTP ${response.status}；监控已暂停，请检查登录状态或网页访问限制`;
    if(run===generation){stop(failure);await chrome.storage.session.set({authError:failure});await broadcast();}
  }else if(response.status===429){
    failure='触发限流 HTTP 429';deferRetry(run,failure,retryAfterMs(response.headers.get('Retry-After')));
  }else if(response.status>=500){
    failure=`FOMO服务异常 HTTP ${response.status}`;transientRetry(run,failure);
  }
  let text='',data,parsed=false,bodyError=false;
  try{text=await response.text();try{data=JSON.parse(text);parsed=true;}catch{}}catch{bodyError=true;}
  const preview=bodyError?'响应体读取失败':parsed?safePreview(data):`非JSON响应（${text.length}字符，原文不记录）`;
  log(response.ok&&parsed&&!bodyError?'INFO':'ERROR','响应',`GET ${path}；HTTP ${response.status}；${Date.now()-begun}ms；${preview}`);
  if(failure)throw new Error(failure);
  if(!parsed||bodyError){const message=`HTTP ${response.status}，${bodyError?'响应体读取失败':'不是JSON响应'}`;transientRetry(run,message);throw new Error(message);}
  if(!response.ok||data?.success!==true||data?.responseObject==null)throw new Error(`HTTP ${response.status}：${redact(data?.message||'业务响应异常').slice(0,160)}`);
  if(run===generation){transientFailures=0;await chrome.storage.session.set({authError:''});}
  return data.responseObject;
}
const escape=s=>String(s??'--').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
async function telegram(event){
  if(!isTradeSignal(event)){event.telegram='已忽略（不是FOMO买卖信号）';return;}
  const cfg=settings.telegram;if(!cfg.enabled||!cfg.token){event.telegram='未启用';return;}
  const eventChain=telegramChainOf(event.network),selectedChains=normalizeTelegramChains(cfg.chains);
  if(!eventChain||!selectedChains.includes(eventChain)){
    event.telegram='已忽略（链未勾选）';
    log('INFO','Telegram',`${event.profile} ${event.swapId}：${event.chain||'未知链'}未勾选，不推送`);
    return;
  }
  const action=event.action==='BUY'?'买入':'卖出';
  let text=`<b>${escape(event.profile)}</b>\n${action} ${escape(event.symbol)}\n当前价格（行情快照）：${formatPrice(event.price)}`;
  if(event.rawSymbol&&event.rawSymbol!==event.symbol)text+=`\n链上名称：${escape(event.rawSymbol)}`;
  if(event.priceAt)text+=`\n行情时间：${escape(beijing(event.priceAt))}`;
  if(event.price==null&&event.executionPrice!=null)text+=`\n成交均价（按金额估算，非当前价）：${formatPrice(event.executionPrice)}`;
  text+=`\n数量：${formatQuantity(event.quantity)}\n金额：${escape(formatMoney(event.value))}\n账户占比：${escape(formatPercent(event.ratio))}\n北京时间：${escape(beijing(event.createdAt))}\n链：${escape(event.chain)}`;
  if(event.address)text+=`\n<code>${escape(event.address)}</code>`;else text+=`\n付出：<code>${escape(event.inAddress)}</code>\n收到：<code>${escape(event.outAddress)}</code>`;
  event.telegram='发送中';await save();
  try{
    const payload={chat_id:cfg.chatId,text,parse_mode:'HTML',...(cfg.topicId?{message_thread_id:Number(cfg.topicId)}:{})};
    const r=await fetch(`https://api.telegram.org/bot${cfg.token}/sendMessage`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload),signal:AbortSignal.timeout(10000)});
    const b=await r.json();if(!r.ok||!b.ok)throw new Error('Telegram拒绝发送');event.telegram='已发送';log('INFO','Telegram',`${event.profile} 交易 ${event.swapId} 已发送`);
  }catch{event.telegram='发送失败或结果未知（不自动重发）';log('ERROR','Telegram','发送失败或超时；未记录Bot密钥；为避免重复未自动重发');}
}
function cacheTrades(account,trades){
  const cache=new Map(Object.entries(account.tradeMetadata||{}));
  for(const trade of trades){const metadata=metadataFromTrade(trade);if(metadata)cache.set(metadata.tradeId,metadata);}
  account.tradeMetadata=Object.fromEntries([...cache].sort((a,b)=>b[1].updatedAt-a[1].updatedAt).slice(0,1000));
}
function cachePositions(account,positions,updatedAt){
  const canonical=p=>p.network+':'+(/^0x[0-9a-f]{40}$/i.test(p.address)?p.address.toLowerCase():p.address);
  const cache=new Map((account.positionMetadata||[]).map(p=>[canonical(p),p]));
  for(const p of positions||[]){if(p.address)cache.set(canonical(p),{address:p.address,network:p.network,symbol:p.symbol,price:p.price,imageUrl:p.imageUrl,imageUrls:p.imageUrls,updatedAt});}
  account.positionMetadata=[...cache.values()].sort((a,b)=>b.updatedAt-a.updatedAt).slice(0,1000);
}
async function enrichAccount(account,swaps,fresh,handle,run){
  const freshIds=new Set(fresh.map(s=>s.id));
  const retained=events.filter(e=>e.profile===handle&&signalNeedsMetadata(e)).map(rawSwapFromSignal);
  const candidates=[...new Map([...retained,...swaps.slice(0,30),...fresh].map(s=>[s.id,s])).values()];
  const missing=()=>candidates.flatMap(s=>swapSides(s).map(side=>({...side,...assetMetadata(account,side.network,side.address,side.tradeId),swapId:s.id})))
    .filter(s=>s.address&&(s.symbol==='未知代币'||!s.imageUrl||s.price==null||(freshIds.has(s.swapId)&&Date.now()-(s.priceAt||0)>60000)))
    .sort((a,b)=>Number(freshIds.has(b.swapId))-Number(freshIds.has(a.swapId))||Number(b.symbol==='未知代币')-Number(a.symbol==='未知代币'));
  if(!missing().length||!mayRequest(run))return;
  // One batched head-position lookup at most once/minute; small per-trade fallback.
  if(!account.metadataListAttemptAt||Date.now()-account.metadataListAttemptAt>=60000){
    account.metadataListAttemptAt=Date.now();
    try{
      const result=await api(`/trades?userId=${encodeURIComponent(account.userId)}&orderBy=closedAt&tradeType=both&limit=25`,run);
      if(!Array.isArray(result.activeTrades)||!Array.isArray(result.closedTrades))throw new Error('头寸响应缺少activeTrades/closedTrades数组');
      if(run!==generation)return;
      cacheTrades(account,[...result.activeTrades,...result.closedTrades].map(row=>row.trade));
      log('INFO','币种补全',`${handle} 更新${result.activeTrades.length}个持仓头寸、${result.closedTrades.length}个已平仓头寸的币种信息`);
    }catch(e){log('WARN','币种补全',`${handle}：${e.message}；保留已有行情，不用成交价冒充现价`);}
  }
  account.metadataRetries=account.metadataRetries||{};
  const byTrade=new Map();for(const s of missing())if(s.tradeId&&!byTrade.has(s.tradeId))byTrade.set(s.tradeId,s);
  const pending=[...byTrade.values()]
    .filter(s=>Date.now()>=(account.metadataRetries[s.tradeId]||0))
    .sort((a,b)=>Number(freshIds.has(b.swapId))-Number(freshIds.has(a.swapId))||Number(b.symbol==='未知代币')-Number(a.symbol==='未知代币')||(account.metadataRetries[a.tradeId]||0)-(account.metadataRetries[b.tradeId]||0)).slice(0,2);
  for(const s of pending){
    if(!mayRequest(run))break;
    account.metadataRetries[s.tradeId]=Date.now()+60000;
    try{
      const result=await api('/trades/'+encodeURIComponent(s.tradeId),run);
      if(result.trade?.id!==s.tradeId)throw new Error('头寸ID不匹配，忽略该响应');
      if(!sameAsset({address:result.trade.tokenAddress,network:result.trade.networkId},s.network,s.address))throw new Error('头寸的链或代币地址不匹配，忽略该响应');
      if(run!==generation)return;
      cacheTrades(account,[result.trade]);
      const resolved=assetMetadata(account,s.network,s.address,s.tradeId);
      log(resolved.symbol==='未知代币'?'WARN':'INFO','币种补全',`${handle} 头寸 ${s.tradeId}：${resolved.symbol==='未知代币'?'接口未提供名称，保留地址并稍后补查':resolved.symbol+'；链和地址校验通过'}`);
    }catch(e){log('WARN','币种补全',`${handle} 头寸 ${s.tradeId}：${e.message}；60秒后再尝试`);}
  }
  account.metadataRetries=Object.fromEntries(Object.entries(account.metadataRetries).sort((a,b)=>b[1]-a[1]).slice(0,300));
  const unresolved=missing().filter(s=>s.symbol==='未知代币');
  if(unresolved.length&&(!account.metadataWarningAt||Date.now()-account.metadataWarningAt>=60000)){
    account.metadataWarningAt=Date.now();
    log('WARN','币种补全',`${handle} 尚有${unresolved.length}侧交易缺少名称；${unresolved.slice(0,3).map(s=>`链${s.network}:${s.address}，${s.tradeId?'头寸'+s.tradeId:'接口未提供头寸ID'}`).join('；')}；按限频队列继续补查，不按同名币猜测`);
  }
}
async function poll(){
  if(!running||busy||Date.now()<due||Date.now()<backoffUntil||ports.size===0)return;
  busy=true;const run=generation;due=Date.now()+settings.interval*1000;await broadcast();
  try{
    // Bounded concurrency: two profiles at a time; swaps remain the high-frequency source.
    const queue=[...settings.profiles];
    async function worker(){while(queue.length&&running&&run===generation&&Date.now()>=backoffUntil){
      const handle=queue.shift();try{
        let account=accounts[handle]||{};
        if(!account.userId||Date.now()-(account.profileFetchedAt||0)>3600000||(!account.imageUrl&&Date.now()-(account.profileFetchedAt||0)>=60000)){const user=await api('/v2/users/userHandle/'+encodeURIComponent(handle),run);if(!user.id)throw new Error('用户接口缺少id');account={...account,userId:user.id,displayName:user.displayName||handle,imageUrl:safeImageUrl(user.profilePictureLink),profileFetchedAt:Date.now()};}
        if(run!==generation||!running)return;
        const result=await api(`/v2/users/${encodeURIComponent(account.userId)}/swaps?limit=100`,run);
        if(!Array.isArray(result.swaps))throw new Error('交易响应缺少swaps数组');
        const swaps=result.swaps, previous=seen.get(handle);account.error='';
        if(previous&&swaps.length===100&&!swaps.some(s=>previous.has(s.id)))log('WARN','交易覆盖',`${handle} 最新100条交易与上轮没有重合，可能漏单；不猜测分页参数`);
        const fresh=previous?newSwaps(swaps,previous,startAt):[];
        if(account.equityVersion!==2||(account.total==null&&account.complete!==false)||!account.updatedAt||Date.now()-account.updatedAt>30000||fresh.length){
          try{
            const balances=parseBalances(await api(`/v2/users/${encodeURIComponent(account.userId)}/balances`,run));
            cachePositions(account,account.positions,account.updatedAt||Date.now());
            cachePositions(account,balances.positions,balances.updatedAt);
            account={...account,...balances,totalError:balances.valuationIssues.join('；')};
            const b=balances.equityBreakdown;
            log(balances.complete?'INFO':'WARN','资产汇总',`${handle}：网页计价持仓${formatMoney(b.holdings)}；otherEquity ${formatMoney(b.other)}；总资产${formatMoney(balances.total)}；可用现金${formatMoney(balances.cashUsd)}（复用balances）${balances.cashError?'；'+balances.cashError:''}；${balances.nativeBalanceCount}项原生余额明细不另加${account.totalError?'；原因：'+account.totalError:''}`);
          }catch(e){account.total=null;account.totalError=e.message;account.error=e.message;account.cashUsd=null;account.cashStatus='error';account.cashError='持仓请求失败，无法确认可用现金：'+e.message;log('WARN','持仓',`${handle}：${e.message}；账户占比暂记未知`);}
        }
        if(run!==generation||!running)return;
        let pending=pendingSignals.get(handle);if(!pending){pending=new Map();pendingSignals.set(handle,pending);}
        for(const s of fresh){
          if(pending.has(s.id)||events.some(e=>e.id===handle+':'+s.id))continue;
          const signal=swapSignal(s,handle,account),disposition=signalDisposition(signal);
          if(disposition.kind==='ignored'){log('INFO','信号过滤',`${handle} ${s.id}：${disposition.reason}；不展示、不推送`);continue;}
          if(disposition.kind==='pending'){signal.awaitingDirection=true;log('INFO','信号待确认',`${handle} ${s.id}：${disposition.reason}；暂不推送，后续轮询继续核对`);}
          pending.set(s.id,signal);
        }
        if(pending.size>500){const count=pending.size-500;for(let i=0;i<count;i++)pending.delete(pending.keys().next().value);log('WARN','信号待确认',`${handle} 待确认记录超过500条，放弃最旧${count}条，不猜测买卖方向`);}
        if(!previous){seen.set(handle,new Set(swaps.map(s=>s.id).filter(Boolean)));log('INFO','基线',`${handle} 记录${swaps.length}条已有交易，不推送历史`);}
        else{for(const s of swaps)if(s.id)previous.add(s.id);if(previous.size>5000)seen.set(handle,new Set([...previous].slice(-4000)));}
        await enrichAccount(account,swaps,fresh,handle,run);
        if(run!==generation||!running)return;
        account.lastSync=Date.now();account.recent=swaps.slice(0,30).map(s=>swapSignal(s,handle,account));accounts[handle]=account;
        // Reconcile by swap ID, independently of notification deduplication/baselines.
        const rawById=new Map(swaps.map(s=>[s.id,s]));
        for(const event of events.filter(e=>e.profile===handle)){
          const raw=rawById.get(event.swapId)||((signalNeedsMetadata(event)||event.signalVersion!==2)?rawSwapFromSignal(event):null);
          if(!raw)continue;
          const before=`${event.action} ${event.symbol} ${formatMoney(event.value)}`,result=reconcileSignal(event,raw,account);
          if(result.rejected){
            if(event.repairError!==result.rejected){event.repairError=result.rejected;log('WARN','信号核对',`${handle} ${event.swapId}：${result.rejected}；保留原记录`);}
            continue;
          }
          delete event.repairError;
          if(result.changes.length)log('INFO','信号修复',`${handle} ${event.swapId}：${before} → ${event.action} ${event.symbol} ${formatMoney(event.value)}；${event.correctionSummary}${event.ratioNote?'；'+event.ratioNote:''}`);
        }
        for(const [id,signal] of pending){
          if(run!==generation||!running)break;
          const result=reconcileSignal(signal,rawById.get(id)||rawSwapFromSignal(signal),account);
          if(result.rejected){if(signal.repairError!==result.rejected){signal.repairError=result.rejected;log('WARN','信号核对',`${handle} ${id}：${result.rejected}；暂不推送`);}continue;}
          const disposition=signalDisposition(signal);
          if(disposition.kind==='pending')continue;
          pending.delete(id);
          if(disposition.kind==='ignored'){log('INFO','信号过滤',`${handle} ${id}：${disposition.reason}；不展示、不推送`);continue;}
          if(events.some(e=>e.id===signal.id))continue;
          if(signal.awaitingDirection){signal.confirmedAt=Date.now();log('INFO','信号确认',`${handle} ${id} 已补全为${signal.action}；使用首次检测时的资产快照，只推送一次`);}
          const quote=assetMetadata(account,signal.network,signal.address,signal.tradeId);
          if(quote.price!=null){signal.price=quote.price;signal.priceAt=quote.priceAt;signal.priceSource=quote.priceSource;}
          delete signal.awaitingDirection;delete signal.correctedAt;delete signal.correctionSummary;delete signal.repairError;
          events.unshift(signal);events.sort((a,b)=>(Date.parse(b.createdAt)||b.detectedAt)-(Date.parse(a.createdAt)||a.detectedAt));events=events.slice(0,500);log('INFO','新交易',`${handle} ${signal.action} ${signal.symbol}；id=${signal.swapId}`);
          await save();if(run===generation&&running&&events.includes(signal)){copyEngine.enqueue(signal);await telegram(signal);}
        }
      }catch(e){markError(e,handle);if(run===generation&&settings.profiles.includes(handle))accounts[handle]={...accounts[handle],error:e.message};}
    }}
    await Promise.all([worker(),worker()]);
  }finally{busy=false;await save();await broadcast();}
}
async function refreshFomo(manual=false){
  await ready;const {session,selectedTabId}=await chrome.storage.session.get(['session','selectedTabId']);let id=selectedTabId??session?.tabId;
  if(!manual&&!session){log('INFO','刷新','等待首次登录凭证；暂不打断登录流程');await save();return;}
  let tab;try{tab=await chrome.tabs.get(id);}catch{const tabs=await chrome.tabs.query({url:'https://fomo.family/*'});if(tabs.length===1){tab=tabs[0];await chrome.storage.session.set({selectedTabId:tab.id});}}
  if(!tab||new URL(tab.url||'about:blank').origin!=='https://fomo.family'){log('WARN','刷新','没有选定的FOMO页面；Google登录页不会刷新');await save();return;}
  if(tab.status==='loading'){log('INFO','刷新','FOMO仍在加载，本次跳过重复刷新');return;}
  await chrome.tabs.reload(tab.id);log('INFO','刷新','已刷新FOMO标签页（周期3分钟）');await save();await broadcast();
}
chrome.webRequest.onBeforeSendHeaders.addListener(details=>{
  const auth=details.requestHeaders?.find(h=>h.name.toLowerCase()==='authorization')?.value;
  if(details.tabId<0||details.initiator!=='https://fomo.family'||!auth?.startsWith('Bearer '))return;
  void (async()=>{await ready;const {selectedTabId,session}=await chrome.storage.session.get(['selectedTabId','session']);if(selectedTabId!=null&&selectedTabId!==details.tabId)return;
    if(tokenExpiry(auth)<=Date.now())return;
    const changed=session?.authorization!==auth;
    await chrome.storage.session.set({selectedTabId:details.tabId,session:{authorization:auth,tabId:details.tabId,capturedAt:Date.now()},...(changed?{authError:''}:{})});
    if(changed){log('INFO','认证','已获取新的FOMO凭证，仅保存在浏览器会话内存；未记录凭证值');await save();}
    // Re-reading the same token updates the capture time, not its signed expiry.
    // Notify a paused panel too, without re-rendering for every single webpage request.
    if(changed||Date.now()-lastAuthBroadcastAt>=15000){lastAuthBroadcastAt=Date.now();await broadcast();}
  })().catch(()=>{});
},{urls:['https://prod-api.fomo.family/*']},['requestHeaders','extraHeaders']);
chrome.alarms.onAlarm.addListener(a=>{if(a.name===REFRESH)void refreshFomo().catch(()=>{});});
chrome.runtime.onConnect.addListener(port=>{
  if(port.name!=='fomo-panel')return;ports.add(port);void ready.then(broadcast);
  port.onDisconnect.addListener(()=>{ports.delete(port);if(!ports.size){stop('侧边栏已关闭，秒级监控暂停；重新打开后请点击开始');void save();}});
  port.onMessage.addListener(message=>{void (async()=>{
    await ready;if(message.type==='tick'){copyEngine.tick();await poll();return;}
    if(message.type==='gmgn-auth')await copyEngine.configure(message.value);
    else if(message.type==='gmgn-rules')await copyEngine.setRules(message.value);
    else if(message.type==='gmgn-refresh')await copyEngine.refresh();
    else if(message.type==='gmgn-arm')await copyEngine.arm();
    else if(message.type==='gmgn-stop')copyEngine.stop('用户停止跟单');
    if(message.type==='image-error'){
      const v=message.value||{},host=String(v.host||'').slice(0,253),label=String(v.label||'头像').slice(0,128),key=host+':'+label;
      if(!/^[a-z0-9.-]+$/i.test(host)||Date.now()-(imageWarnings.get(key)||0)<60000)return;
      imageWarnings.set(key,Date.now());if(imageWarnings.size>500)imageWarnings.delete(imageWarnings.keys().next().value);
      log('WARN','头像',`${label}：图片加载失败（${host}）；已尝试备用图片，60秒后可重试`);await save();return;
    }
    if(message.type==='start'){if(!settings.profiles.length)throw new Error('请先添加监控主页');const s=await snapshot();if(!s.auth.available)throw new Error('请先在FOMO登录并刷新页面');if(!running){generation++;startAt=Date.now();seen.clear();due=0;running=true;log('INFO','监控','开始监控；首轮建立基线，不推送已有交易');}await poll();}
    else if(message.type==='stop')stop('用户停止监控');
    else if(message.type==='add'){const handle=handleOf(message.value);if(!settings.profiles.some(h=>h.toLowerCase()===handle.toLowerCase()))settings.profiles.push(handle);log('INFO','主页','添加 '+handle);}
    else if(message.type==='remove'){settings.profiles=settings.profiles.filter(h=>h!==message.value);delete accounts[message.value];seen.delete(message.value);stop('主页列表已修改，请重新开始监控');}
    else if(message.type==='settings'){
      const v=message.value,interval=Number(v.interval);if(!Number.isFinite(interval)||interval<1||interval>60)throw new Error('请求间隔需为1–60秒');
      const tg=v.telegram||{};if(tg.enabled&&(!/^\d+:[A-Za-z0-9_-]+$/.test(tg.token)||!/^-[0-9]+$/.test(tg.chatId)||!/^\d*$/.test(tg.topicId)))throw new Error('请检查Telegram Bot Token、群组ID和话题ID');
      const chains=Array.isArray(tg.chains)?normalizeTelegramChains(tg.chains):normalizeTelegramChains(settings.telegram?.chains);
      settings={...settings,interval,telegram:{enabled:!!tg.enabled,token:String(tg.token??'').trim(),chatId:String(tg.chatId??'').trim(),topicId:String(tg.topicId??'').trim(),chains}};log('INFO','设置','设置已保存；密钥未写入日志');
    }else if(message.type==='filter'){
      const v=message.value,minimum=Number(v.minimum);
      if(String(v.minimum).trim()===''||!Number.isFinite(minimum)||minimum<0)throw new Error('最低持仓价值必须为不小于0的数字');
      settings={...settings,minimum,lowValue:!!v.lowValue};log('INFO','筛选',`低价值过滤${settings.lowValue?'已开启':'已关闭'}；阈值${minimum}美元`);
    }else if(message.type==='open-token'){
      const v=message.value||{};
      if(!['fomo','binance','gmgn','debot'].includes(v.site))throw new Error('不支持的查看入口');
      const url=tokenLinks(v.network,v.address)[v.site];if(!url)throw new Error('该链或地址暂未配置此查看入口');
      await chrome.tabs.create({url});
      log('INFO','打开页面',`${v.site}：新标签页 ${url}`);
    }else if(message.type==='open-fomo'){await chrome.tabs.create({url:'https://fomo.family/profile/unipcs'});}
    else if(message.type==='select-fomo'){const [tab]=await chrome.tabs.query({active:true,lastFocusedWindow:true});if(!tab||new URL(tab.url||'about:blank').origin!=='https://fomo.family')throw new Error('请切换到已登录的FOMO标签页');stop('切换登录页面，请重新开始监控');await chrome.storage.session.remove('session');await chrome.storage.session.set({selectedTabId:tab.id});await refreshFomo(true);}
    else if(message.type==='refresh')await refreshFomo(true);
    else if(message.type==='export'){const date=new Date().toLocaleDateString('en-CA',{timeZone:'Asia/Shanghai'});const content=logs.map(l=>`[${beijing(l.time)}] [${l.level}] [${l.operation}] ${l.message}`).join('\n');await chrome.downloads.download({url:'data:text/plain;charset=utf-8,'+encodeURIComponent(content),filename:`fomo-log/${date}.log`,saveAs:true});log('INFO','日志','导出本地日志');}
    else if(message.type==='clear-logs'){logs=[];log('INFO','日志','用户清空日志');}
    else if(message.type==='clear-events'){
      const count=events.filter(isTradeSignal).length;events=[];clearPendingSignals();
      log('INFO','信号','用户清空'+count+'条本地新交易信号；保留监控状态、交易基线和最近历史交易');
    }
    await save();
    if(['settings','filter','gmgn-auth','gmgn-rules'].includes(message.type))port.postMessage({type:'saved',operation:message.type,requestId:message.requestId});
    await broadcast();
  })().catch(async e=>{markError(e,'操作');try{port.postMessage({type:'error',message:e.message});await save();await broadcast();}catch{}});});
});
