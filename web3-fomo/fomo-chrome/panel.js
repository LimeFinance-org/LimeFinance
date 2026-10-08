import {filterPositions,ratio,beijing,formatPrice,formatQuantity,formatMoney,formatPercent,chain,tokenLinks,sessionStatus,isTradeSignal,TELEGRAM_CHAINS,normalizeTelegramChains} from './core.js';
import {createHeadline} from './headlines.js';
import {createProfileRow} from './profiles.js';
import {setupCopyPanel} from './gmgn-panel.js';
const $=id=>document.getElementById(id);let port,state,dirty=false,first=true,noticeTimer,filterDirty=false,connected=false;
let requestSequence=0,settingsRevision=0,filterRevision=0;
const pendingSaves=new Map();
const money=v=>v==null?'--':formatMoney(v);
const amount=formatQuantity;
const percent=v=>v==null?'--':formatPercent(v);
function node(tag,text,className){const n=document.createElement(tag);if(text!=null)n.textContent=text;if(className)n.className=className;return n;}
function notify(message){$('notice').textContent=message;$('notice').hidden=false;clearTimeout(noticeTimer);noticeTimer=setTimeout(()=>$('notice').hidden=true,8000);}
function send(type,value){try{const requestId=++requestSequence;if(type==='settings'||type==='filter')pendingSaves.set(type,{requestId,revision:type==='settings'?settingsRevision:filterRevision});port.postMessage({type,value,requestId});return requestId;}catch{notify('连接已断开，请重新打开侧边栏。');}}
const copyPanel=setupCopyPanel(send,notify);
function connect(){
  port=chrome.runtime.connect({name:'fomo-panel'});connected=true;
  port.onMessage.addListener(m=>{
    copyPanel.message(m);
    if(m.type==='error')notify(m.message);
    else if(m.type==='saved'){
      const pending=pendingSaves.get(m.operation);
      if(pending?.requestId===m.requestId){
        if(m.operation==='settings'&&pending.revision===settingsRevision)dirty=false;
        if(m.operation==='filter'&&pending.revision===filterRevision)filterDirty=false;
        pendingSaves.delete(m.operation);notify(m.operation==='filter'?'过滤条件已保存':'设置已保存');
      }
    }else if(m.type==='state'){state=m.state;render();}
  });
  port.onDisconnect.addListener(()=>{connected=false;renderRunState();setTimeout(connect,1500);});
}
connect();setInterval(()=>{send('tick');renderRunState();},1000);
function address(text,network){
  const row=node('div',null,'address-line'),copy=node('button',null,'address');
  copy.append(node('span',chain(network)+':','chain-prefix'),node('span',text||'无地址','address-text'));
  copy.type='button';copy.title=text?'点击复制：'+text:'';copy.disabled=!text;
  copy.onclick=async()=>{try{await navigator.clipboard.writeText(text);}catch{notify('复制失败，请检查剪贴板权限');}};
  row.append(copy);const links=tokenLinks(network,text);
  for(const [site,label] of [['fomo','Fomo'],['binance','币安'],['gmgn','Gmgn'],['debot','debot']]){
    const b=node('button',label,'token-view');b.type='button';b.disabled=!links[site];
    b.title=links[site]?`新标签页查看：${links[site]}`:'该链或地址暂未配置此查看入口';
    b.onclick=()=>send('open-token',{site,network,address:text});row.append(b);
  }
  return row;
}
function headline(options){
  return createHeadline({...options,profileImage:state.accounts[options.profile]?.imageUrl},value=>send('image-error',value));
}
function metric(label,text,title){const d=node('div'),value=node('span',text);if(title)value.title=title;d.append(node('small',label),value);return d;}
function quoteMetric(event){
  if(event.price!=null)return metric('现价·快照',formatPrice(event.price),`${event.priceSource||'行情'}${event.priceAt?' · 北京时间 '+beijing(event.priceAt):''}`);
  if(event.executionPrice!=null)return metric('成交均价·估算',formatPrice(event.executionPrice),'按本次交易金额÷数量估算，不是当前行情价格');
  return metric('现价','未知');
}
function renderRunState(){
  if(!state)return;
  renderSession();
  const waiting=state.running&&Date.now()<state.backoffUntil;
  $('run-state').textContent=!connected?'已断开':waiting?`等待 ${Math.ceil((state.backoffUntil-Date.now())/1000)}秒`:state.running?(state.busy?'同步中':'运行中'):'未运行';
  $('run-toggle').textContent=state.running?'停止':'开始';$('run-toggle').disabled=!connected;
  $('clear-events').disabled=!connected||!state.events.some(isTradeSignal);
  $('run-toggle').classList.toggle('stop',state.running);$('run-toggle').setAttribute('aria-pressed',String(state.running));
  $('retry-state').hidden=!waiting;
  $('retry-state').textContent=waiting?`${state.backoffReason||'请求暂缓'}；等待期间不会继续请求FOMO接口。`:'';
}
function renderSession(){
  const auth=state.auth,status=sessionStatus(auth,connected),light=$('session-light');
  light.className='session-light '+status.kind;light.title=status.label;light.setAttribute('aria-label',status.label);
  $('session-captured').textContent='最近读取：'+(auth.capturedAt?beijing(auth.capturedAt):'--');
  $('session-expires').textContent='到期：'+(auth.expiresAt?beijing(auth.expiresAt):'--');
  const warning=$('session-warning');warning.hidden=status.kind==='ready';warning.textContent=status.label;warning.className='session-warning '+status.kind;
}
function empty(container,text){container.append(node('div',text,'empty'));}
function renderTelegramChainFilter(selected){
  const box=$('telegram-chain-filter');if(!box)return;
  box.replaceChildren();const chosen=new Set(normalizeTelegramChains(selected));
  for(const item of TELEGRAM_CHAINS){
    const label=document.createElement('label');label.className='telegram-chain-option';label.title=item.name+'链：'+(chosen.has(item.network)?'已选择':'未选择');
    const input=document.createElement('input');input.type='checkbox';input.name='tgChain';input.value=item.network;input.checked=chosen.has(item.network);input.setAttribute('aria-label',item.name+'链');
    const image=document.createElement('img');image.src=item.icon;image.alt='';image.width=22;image.height=22;
    label.append(input,image);box.append(label);
  }
}
function formFill(s){const f=$('settings-form').elements;f.interval.value=s.interval;f.tgEnabled.checked=s.telegram.enabled;f.tgToken.value=s.telegram.token;f.tgChat.value=s.telegram.chatId;f.tgTopic.value=s.telegram.topicId;renderTelegramChainFilter(s.telegram.chains);}
function render(){
  if(!state)return;const s=state.settings;
  const scrolls=new Map([...document.querySelectorAll('[data-scroll-key]')].map(n=>[n.dataset.scrollKey,n.scrollLeft]));
  renderRunState();
  copyPanel.render(state);
  if(first||!dirty){formFill(s);first=false;}
  if(!filterDirty){$('quick-filter').checked=s.lowValue;$('quick-minimum').value=s.minimum;}
  $('profile-count').textContent=s.profiles.length;
  const profiles=$('profiles');profiles.replaceChildren();
  for(const h of s.profiles){
    const n=state.events.filter(e=>e.profile===h&&isTradeSignal(e)).length;
    profiles.append(createProfileRow({handle:h,account:state.accounts[h],signalCount:n,onRemove:value=>send('remove',value),onImageFailure:value=>send('image-error',value)}));
  }
  if(!s.profiles.length)empty(profiles,'手动添加需要监控的主页');
  const rows=s.profiles.flatMap(h=>(state.accounts[h]?.positions||[]).map(p=>({...p,owner:h,total:state.accounts[h].total,priceAt:state.accounts[h].updatedAt})));
  $('filter-summary').textContent=(s.lowValue?`最低 ${s.minimum} 美元`:'显示全部')+' · 占比按所属用户总资产计算';
  const positions=$('positions');positions.replaceChildren();const visible=filterPositions(rows,s.lowValue,s.minimum).sort((a,b)=>(b.value||0)-(a.value||0));
  for(const p of visible){
    const card=node('div',null,'position'),top=headline({symbol:p.symbol,profile:p.owner,tokenImages:p.imageUrls?.length?p.imageUrls:p.imageUrl,value:p.value,key:`position:${p.owner}:${p.network}:${p.address}`});
    const detail=node('div',null,'grid');detail.append(metric('数量',amount(p.quantity)),metric('现价',formatPrice(p.price),p.priceAt?'行情快照 · 北京时间 '+beijing(p.priceAt):''),metric('持仓占比',percent(ratio(p.value,p.total))));card.append(top,detail,address(p.address,p.network));positions.append(card);
  }
  if(!visible.length)empty(positions,rows.length?'没有达到过滤阈值的仓位':'暂无持仓数据');
  renderSignals($('events'),state.events,true);
  renderSignals($('recent'),s.profiles.flatMap(h=>state.accounts[h]?.recent||[]),false);
  renderLogs();
  for(const n of document.querySelectorAll('[data-scroll-key]'))n.scrollLeft=scrolls.get(n.dataset.scrollKey)||0;
}
function renderSignals(container,rows,isNew){
  rows=rows.filter(isTradeSignal);
  container.replaceChildren();
  for(const [index,e] of rows.entries()){
    const card=node('div',null,'signal');
    const top=headline({symbol:e.symbol,rawSymbol:e.rawSymbol,profile:e.profile,tokenImages:e.imageUrls?.length?e.imageUrls:e.imageUrl,value:e.value,key:`${container.id}:${e.id||index}`,action:e.action,createdAt:e.createdAt});
    top.querySelector('.headline-value').title=e.valueSource?`订单金额取 ${e.valueSource}，不是现价×数量`:'';
    card.append(top);
    const metrics=node('div',null,'grid');
    metrics.append(metric('数量',amount(e.quantity)),quoteMetric(e),metric('账户占比',percent(e.ratio),e.ratioNote||(e.accountTotalAtDetection!=null?'按首次检测时的账户总资产 '+money(e.accountTotalAtDetection)+' 计算':'')));
    card.append(metrics);
    if(e.address)card.append(address(e.address,e.network));else card.append(address(e.inAddress,e.inNetwork),address(e.outAddress,e.outNetwork));
    if(isNew){
      card.append(node('small','Telegram：'+e.telegram));
      if(e.correctedAt){const note=node('small',' · 记录已校正（仅本地）','muted');note.title=e.correctionSummary;card.append(note);}
    }
    container.append(card);
  }
  if(!rows.length)empty(container,isNew?'开始后发现的新交易将显示在这里':'开始监控后显示最近历史交易');
}
function renderLogs(){if(!state)return;const box=$('logs');box.replaceChildren();const level=$('log-level').value;for(const l of state.logs.filter(l=>!level||l.level===level)){box.append(node('div',`[${beijing(l.time)}] ${l.level} ${l.operation}\n${l.message}`,'log '+l.level));}$('log-summary').textContent=`本地 ${state.logCount}/5000 条；界面最新100条；北京时间` ;}
document.querySelectorAll('[data-command]').forEach(b=>b.onclick=()=>{if(b.dataset.command==='clear-logs'&&!confirm('清空插件本地日志？'))return;send(b.dataset.command);});
document.querySelectorAll('[data-view]').forEach(b=>b.onclick=()=>{document.querySelectorAll('[data-view]').forEach(x=>x.classList.toggle('active',x===b));for(const v of ['monitor','signals','orders'])$(v+'-view').hidden=v!==b.dataset.view;});
$('run-toggle').onclick=()=>{if(state)send(state.running?'stop':'start');};
$('toggle-positions').onclick=()=>{
  const content=$('positions-content');content.hidden=!content.hidden;
  $('toggle-positions').setAttribute('aria-expanded',String(!content.hidden));
};
$('settings-toggle').onclick=()=>{$('settings').hidden=!$('settings').hidden;$('settings-toggle').setAttribute('aria-expanded',String(!$('settings').hidden));};
$('add-form').onsubmit=e=>{e.preventDefault();send('add',$('profile-input').value);$('profile-input').value='';};
$('settings-form').oninput=()=>{dirty=true;settingsRevision++;};
$('settings-form').onsubmit=e=>{e.preventDefault();const f=e.target.elements,chains=[...document.querySelectorAll('#telegram-chain-filter input[name="tgChain"]:checked')].map(input=>input.value);send('settings',{interval:f.interval.value,telegram:{enabled:f.tgEnabled.checked,token:f.tgToken.value,chatId:f.tgChat.value,topicId:f.tgTopic.value,chains}});};
function saveFilter(){
  if(!state)return;const input=$('quick-minimum');
  if(input.value.trim()===''||!input.checkValidity()){input.reportValidity();notify('请填写不小于0的过滤金额');return;}
  send('filter',{minimum:input.value,lowValue:$('quick-filter').checked});
}
$('quick-minimum').oninput=()=>{filterDirty=true;filterRevision++;};
$('quick-minimum').onchange=saveFilter;
$('quick-minimum').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();saveFilter();}};
$('quick-filter').onchange=()=>{filterDirty=true;filterRevision++;saveFilter();};
$('show-token').onclick=()=>{const field=$('settings-form').elements.tgToken;field.type=field.type==='password'?'text':'password';};
$('log-level').onchange=renderLogs;
