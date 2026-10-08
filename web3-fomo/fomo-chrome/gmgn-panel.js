import {GMGN_CHAINS,gmgnDefaults,cashSummary,decimal,walletValue} from './gmgn-core.js';
import {beijing} from './core.js';
const $=id=>document.getElementById(id);
const el=(tag,text,cls)=>{const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n;};
const money=v=>v==null?'--':Number(v).toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2});
const status={skipped:'已跳过',funding_required:'待调资（未下单）',submitting:'提交中',pending:'待确认',unknown:'结果未知',confirmed:'已成交',failed:'失败'};
export function setupCopyPanel(send,notify){
  let state,dirty=false,lastRule='',revision=0;const sounds=new Set(),saves=new Map();
  const audio=new Audio('assets/trade-success.mp3');audio.preload='none';
  const form=$('gmgn-rules-form'),f=form.elements;
  const updateMode=()=>{$('gmgn-fixed-field').hidden=f.mode.value!=='fixed';};
  document.querySelectorAll('[data-copy-view]').forEach(b=>b.onclick=()=>{document.querySelectorAll('[data-copy-view]').forEach(n=>n.classList.toggle('active',n===b));$('copy-gmgn').hidden=b.dataset.copyView!=='gmgn';$('copy-fomo').hidden=b.dataset.copyView!=='fomo';});
  $('gmgn-settings-toggle').onclick=()=>{$('gmgn-settings').hidden=!$('gmgn-settings').hidden;$('gmgn-settings-toggle').setAttribute('aria-expanded',String(!$('gmgn-settings').hidden));};
  $('gmgn-refresh').onclick=()=>send('gmgn-refresh');
  function updateRefreshCountdown(){
    const g=state?.gmgn;if(!g)return;
    const due=Math.max((g.lastRefresh||0)+60000,(g.lastAttempt||0)+60000,g.cooldownUntil||0);
    const seconds=Math.max(0,Math.ceil((due-Date.now())/1000));
    $('gmgn-refresh').textContent=g.refreshing?'读取中…':g.hasApiKey?`刷新余额${seconds}s`:'刷新余额';
  }
  const countdownTimer=setInterval(updateRefreshCountdown,1000);
  window.addEventListener('pagehide',()=>clearInterval(countdownTimer),{once:true});
  $('gmgn-pem-file').onchange=async e=>{const file=e.target.files[0];if(!file)return;if(file.size>20000){notify('签名文件过大，请选择 PEM 文件');return;}$('gmgn-auth-form').elements.pem.value=await file.text();};
  $('gmgn-auth-form').onsubmit=e=>{e.preventDefault();const fields=e.target.elements;send('gmgn-auth',{apiKey:fields.apiKey.value,pem:fields.pem.value});};
  $('gmgn-clear-key').onclick=()=>{if(confirm('清除本扩展保存的 GMGN 认证并停止跟单？不影响 FOMO / Telegram 设置。'))send('gmgn-auth',{clearKey:true});};
  form.oninput=()=>{dirty=true;revision++;updateMode();};
  form.onchange=()=>{dirty=true;revision++;updateMode();};
  form.onsubmit=e=>{
    e.preventDefault();const value={...gmgnDefaults};
    for(const k of ['mode','fixedUsd','maxOrderUsd','dailyBudgetUsd','gasReserveUsd','slippage'])value[k]=f[k].value;
    // Wallets and payment assets are selected automatically from the latest
    // GMGN balance response; clear legacy manual selections on save.
    value.autoConvert=true;value.wallets={};value.currencies={};
    saves.set(send('gmgn-rules',value),revision);
  };
  $('gmgn-arm').onclick=()=>{
    if(state?.gmgn?.armed){send('gmgn-stop');return;}
    if(dirty){notify('请先保存跟单规则');return;}
    if(confirm('启用后将真实花费 GMGN 钱包资金，只买入新信号。\n系统会自动选择目标链上有足够余额的钱包和支付资产。\n请核对金额上限、每日预算和滑点；目标链不足时暂不跨链。'))send('gmgn-arm');
  };
  const play=async()=>{try{audio.currentTime=0;await audio.play();}catch{notify('提示音未能播放，请点击“试听成交提示”检查声音权限');}};
  $('gmgn-sound-test').onclick=play;
  function render(next){
    state=next;const g=next.gmgn;if(!g)return;
    const rules=g.rules||gmgnDefaults;
    if(!dirty&&lastRule!==JSON.stringify(rules)){
      for(const k of ['mode','fixedUsd','maxOrderUsd','dailyBudgetUsd','gasReserveUsd','slippage'])f[k].value=rules[k];
      lastRule=JSON.stringify(rules);updateMode();
    }
    $('gmgn-key-state').textContent=`API Key：${g.hasApiKey?'已保存':'未设置'} · API 签名：${g.keyReady?'本次会话可用':'未导入'}`;
    $('gmgn-auth-form').elements.apiKey.placeholder=g.hasApiKey?'已保存（留空保留原值）':'粘贴 GMGN Agent API Key';
    $('gmgn-refresh').disabled=!g.hasApiKey||g.refreshing||g.busy;
    updateRefreshCountdown();
    $('gmgn-run-state').textContent=g.armed?'跟单已启用':'未启用';
    $('gmgn-arm').textContent=g.armed?'停止跟单':'启用真实跟单';$('gmgn-arm').classList.toggle('stop',g.armed);
    $('gmgn-arm').disabled=!g.armed&&(!g.hasApiKey||!g.keyReady||!next.running||g.busy||g.refreshing||!g.wallets.length||!!g.error||dirty);
    $('gmgn-error').hidden=!g.error;$('gmgn-error').textContent=g.error||'';
    const summary=cashSummary(g.wallets,rules);
    const balances=$('gmgn-balances');balances.replaceChildren();
    for(const c of GMGN_CHAINS){
      const wallets=g.wallets.filter(w=>w.chain===c.key);if(c.key==='eth'&&!wallets.length)continue;
      let value=0n,ok=wallets.length>0;
      for(const w of wallets){try{value+=walletValue(w);}catch{ok=false;}}
      const card=el('div',null,'chain-balance'),img=el('img');img.className='chain-icon';img.src=`assets/chains/${c.key}.svg`;img.alt=c.name;
      card.title=`${c.name} · ${wallets.length}个钱包 · 钱包资产余额，未扣Gas预留`;
      card.setAttribute('aria-label',card.title);card.append(img,el('strong',ok?money(decimal(value,8)):wallets.length?'异常':'--'));balances.append(card);
    }
    for(const name of summary.unsupportedChains){
      const card=el('div',null,'chain-balance');
      card.append(el('span',String(name).slice(0,1).toUpperCase(),'chain-icon-fallback'));
      card.append(el('strong','未接入'));card.title='未查询此链余额，不按0统计，不可用于跟单';card.setAttribute('aria-label',`${name}：${card.title}`);balances.append(card);
    }
    const total=summary.complete?g.wallets.reduce((sum,w)=>sum+walletValue(w),0n):null;
    $('gmgn-total').textContent=(total===null?'--':money(decimal(total,8)))+' USDT';
    $('gmgn-total').title='钱包资产余额合计，未扣 Gas 预留';
    $('gmgn-balance-note').hidden=summary.complete||!g.wallets.length;
    $('gmgn-balance-note').textContent=`仅 ${summary.readyWallets}/${summary.totalWallets} 个钱包读取完整；小计不能作为全链比例跟单的计算基数。`;
    const detail=$('gmgn-wallet-list');detail.replaceChildren();
    for(const w of g.wallets){const card=el('div',null,'copy-wallet');card.append(el('strong',GMGN_CHAINS.find(c=>c.key===w.chain)?.name||w.chain),el('code',w.address));for(const a of w.assets)card.append(el('small',`${a.symbol}：${decimal(a.raw,a.decimals)} ≈ ${money(a.usd)} USDT`));if(w.error)card.append(el('small',w.error,'error'));detail.append(card);}
    if(!g.wallets.length)detail.append(el('div','尚无已读取的钱包','empty'));
    const orders=$('gmgn-orders');orders.replaceChildren();$('gmgn-order-count').textContent=g.orders.length;
    for(const o of g.orders){const card=el('div',null,'copy-record '+o.status),top=el('div',null,'copy-record-head');top.append(el('strong',`${o.symbol||'代币'} · ${status[o.status]||o.status}`),el('span',o.usd?money(o.usd)+' USDT':'--'));card.append(top,el('small',`${o.profile} · ${o.chain||o.network} · ${beijing(o.createdAt)}`),el('p',o.reason));if(o.orderId)card.append(el('small','订单：'+o.orderId));if(o.hash)card.append(el('small','交易：'+o.hash));orders.append(card);}
    if(!g.orders.length)orders.append(el('div','启用后，新买入的处理结果显示在这里','empty'));
  }
  function message(m){
    if(m.type==='gmgn-sound'&&!sounds.has(m.id)){sounds.add(m.id);void play();}
    if(m.type==='saved'&&m.operation==='gmgn-auth'){$('gmgn-auth-form').reset();notify('GMGN 认证已保存，请刷新余额');}
    if(m.type==='saved'&&m.operation==='gmgn-rules'){if(revision===saves.get(m.requestId))dirty=false;saves.delete(m.requestId);notify('跟单规则已保存；真实跟单需手动启用');if(state)render(state);}
  }
  return {render,message};
}
