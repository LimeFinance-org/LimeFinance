export const API = 'https://prod-api.fomo.family';
export const defaults = {profiles:[],interval:3,lowValue:true,minimum:1000,telegram:{enabled:false,token:'',chatId:'-1004446627093',topicId:'1369'}};
export const num = v => v === null || v === undefined || v === '' || !Number.isFinite(Number(v)) ? null : Number(v);
export const ratio = (value,total) => num(value)!==null && num(total)>0 ? Number(value)/Number(total)*100 : null;
export const chain = id => ({'1':'ETH','56':'BSC','8453':'Base','4663':'Robinhood','42161':'Arbitrum','1399811149':'SOL','101':'SOL'}[String(id)] || '链 '+String(id || '未知'));
// Telegram 推送筛选只暴露当前界面已有头像的链；未知链不会被误推送。
export const TELEGRAM_CHAINS=[
  {network:'4663',key:'robinhood',name:'Robinhood',icon:'assets/chains/robinhood.svg'},
  {network:'56',key:'bsc',name:'BSC',icon:'assets/chains/bsc.svg'},
  {network:'1399811149',key:'sol',name:'SOL',icon:'assets/chains/sol.svg'},
  {network:'8453',key:'base',name:'Base',icon:'assets/chains/base.svg'},
  {network:'1',key:'eth',name:'ETH',icon:'assets/chains/eth.svg'}
];
const canonicalTelegramNetwork=value=>String(value??'')==='101'?'1399811149':String(value??'');
export function normalizeTelegramChains(value){
  const all=TELEGRAM_CHAINS.map(item=>item.network);
  if(!Array.isArray(value))return all;
  const allowed=new Set(all);
  return [...new Set(value.map(canonicalTelegramNetwork).filter(id=>allowed.has(id)))];
}
export function telegramChainOf(network){
  const id=canonicalTelegramNetwork(network);
  return TELEGRAM_CHAINS.some(item=>item.network===id)?id:null;
}
export function safeImageUrl(value){
  if(typeof value!=='string'||value.length>4096)return '';
  try{const url=new URL(value);return url.protocol==='https:'&&!url.username&&!url.password?url.href:'';}catch{return '';}
}
export function imageCandidates(...values){return [...new Set(values.flat(2).map(safeImageUrl).filter(Boolean))].slice(0,6);}
export function sessionStatus(auth,connected=true,now=Date.now()){
  if(!connected)return {kind:'waiting',label:'扩展连接已断开，正在重连'};
  if(auth?.error)return {kind:'error',label:'会话异常：'+auth.error};
  if(auth?.expiresAt>0&&auth.expiresAt<=now)return {kind:'error',label:'凭证已过期，等待FOMO网页取得新凭证'};
  if(auth?.available&&auth.expiresAt>now)return {kind:'ready',label:'网页凭证有效；接口权限以请求结果为准'};
  return {kind:'waiting',label:'等待网页登录：请在Chrome登录FOMO，然后刷新页面'};
}
export function tokenLinks(network,address){
  const empty={fomo:null,binance:null,gmgn:null,debot:null};
  if(!/^\d+$/.test(String(network))||typeof address!=='string'||!address||address.length>160||/[^A-Za-z0-9]/.test(address))return empty;
  const id=String(network),encoded=encodeURIComponent(address);
  const fomo={'1':'ethereum','56':'bnb','8453':'base','4663':'robinhood','1399811149':'solana','101':'solana'}[id];
  const gmgn={'1':'eth','56':'bsc','8453':'base','4663':'robinhood','1399811149':'sol','101':'sol'}[id];
  // Verified against the sites' own token links; Robinhood is not a BSC alias.
  const binance={'56':'bsc','4663':'robinhood','1399811149':'sol','101':'sol'}[id];
  const debot={'1':'eth','56':'bsc','8453':'base','4663':'robinhood','1399811149':'solana','101':'solana'}[id];
  return {fomo:fomo?`https://fomo.family/tokens/${fomo}/${encoded}`:null,binance:binance?`https://web3.binance.com/zh-CN/token/${binance}/${encoded}`:null,gmgn:gmgn?`https://gmgn.ai/${gmgn}/token/${encoded}`:null,debot:debot?`https://debot.ai/token/${debot}/${encoded}`:null};
}
export function formatPrice(value) {
  const n=num(value);if(n===null)return '未知';
  const text=n!==0&&Math.abs(n)<1e-8?n.toExponential(5).replace(/\.?0+e/,'e'):n.toLocaleString('en-US',{maximumSignificantDigits:8});
  return '$'+text;
}
export function formatQuantity(value) {
  const n=num(value);if(n===null)return '未知';
  if(n!==0&&Math.abs(n)<1e-8)return n.toExponential(5).replace(/\.?0+e/,'e');
  return n.toLocaleString('en-US',Math.abs(n)<1?{maximumSignificantDigits:8}:{maximumFractionDigits:6});
}
export function formatMoney(value){const n=num(value);if(n===null)return '未知';if(n!==0&&Math.abs(n)<0.01)return n>0?'<$0.01':'>-$0.01';return '$'+n.toLocaleString('en-US',{maximumFractionDigits:2});}
export function formatPercent(value){const n=num(value);if(n===null)return '未知';if(n!==0&&Math.abs(n)<0.01)return n>0?'<0.01%':'>-0.01%';return n.toFixed(2)+'%';}
export function retryAfterMs(value,now=Date.now()) {
  const text=String(value??'').trim();
  const seconds=/^\d+(?:\.\d+)?$/.test(text)?Number(text):(Date.parse(text)-now)/1000;
  return Number.isFinite(seconds)&&Number.isFinite(now+seconds*1000)?Math.max(30000,Math.ceil(seconds*1000)):30000;
}
export function sameAsset(a,network,address) {
  if(!a||String(a.network)!==String(network)||!a.address||!address)return false;
  // Base58 (Solana) addresses are case-sensitive; only EVM hex is case-insensitive.
  const canonical=v=>/^0x[0-9a-f]{40}$/i.test(v)?v.toLowerCase():v;
  return canonical(a.address)===canonical(address);
}
export function metadataFromTrade(trade,updatedAt=Date.now()) {
  if(!trade?.id||!trade.tokenAddress||trade.networkId==null)return null;
  const metadata=trade.tokenMetadata||{},price=num(metadata.currentPrice);
  const symbol=tokenName(metadata.symbol)||tokenName(metadata.name);
  if(metadata.networkId!=null&&String(metadata.networkId)!==String(trade.networkId))return null;
  const imageUrls=imageCandidates(metadata.imageSmallUrl,metadata.imageLargeUrl,metadata.imageThumbUrl);
  if(!symbol&&price===null&&!imageUrls.length)return null;
  return {tradeId:trade.id,address:trade.tokenAddress,network:String(trade.networkId),symbol,imageUrl:imageUrls[0]||'',imageUrls,price:price!==null&&price>=0?price:null,updatedAt};
}
export function handleOf(input) {
  let h=input.trim();
  if (/^https?:/i.test(h)) {
    const u=new URL(h);if(u.origin!=='https://fomo.family')throw new Error('只接受 fomo.family 主页链接');
    const m=u.pathname.match(/^\/profile\/([^/]+)\/?$/);if(!m)throw new Error('请输入 /profile/用户名 主页链接');h=decodeURIComponent(m[1]);
  }
  h=h.replace(/^@/,'');if(!/^[A-Za-z0-9_.-]{1,80}$/.test(h))throw new Error('用户名格式不正确');return h;
}
export function tokenExpiry(auth){try{const expiry=Number(JSON.parse(atob(auth.split('.')[1].replace(/-/g,'+').replace(/_/g,'/'))).exp)*1000;return Number.isFinite(expiry)&&expiry>0?expiry:0;}catch{return 0;}}
// Verified against the current FOMO website's chains/token/profile modules.
// EVM cash rows are excluded by the website; SOL USDC is valued at face value.
const webCashAddresses={
  '1':'0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48',
  '56':'0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d',
  '8453':'0x833589fcd6edb6e08f4c7c32d4f71b54bda02913',
  '143':'0x754704bc059f8c67012fed69bc8a327a5aafb603',
  '4663':'0x5fc5360d0400a0fd4f2af552add042d716f1d168'
};
const isWebCash=(network,address)=>typeof address==='string'&&webCashAddresses[String(network)]===address.toLowerCase();
const isSolCash=(network,address)=>['1399811149','101'].includes(String(network))&&address==='EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v';
function cashSummary(positions){
  const balances=new Map(),issues=[];
  for(const p of positions){
    if(!isWebCash(p.network,p.address)&&!isSolCash(p.network,p.address))continue;
    const network=String(p.network)==='101'?'1399811149':String(p.network);
    const key=network+':'+(isWebCash(network,p.address)?p.address.toLowerCase():p.address);
    if(p.quantity==null||p.quantity<0){issues.push(`${p.chain} USDC现金数量无效`);continue;}
    if(balances.has(key)&&balances.get(key).quantity!==p.quantity){issues.push(`${p.chain} USDC现金数量冲突`);continue;}
    balances.set(key,{network,chain:p.chain,address:p.address,quantity:p.quantity});
  }
  const rows=[...balances.values()],sum=rows.reduce((value,row)=>value+row.quantity,0);
  if(!Number.isFinite(sum))issues.push('USDC现金合计超出有效范围');
  const status=issues.length?'invalid':rows.length?'available':'missing';
  return {cashUsd:status==='available'?sum:null,cashStatus:status,cashBalances:rows,
    cashSource:'复用 /balances 已返回的USDC现金数量，按1 USDC = 1美元展示；不代表实际下单限额',
    cashError:issues.join('；')||(status==='missing'?'现有 /balances 未返回可识别的USDC现金项；不额外请求':'')};
}
export function parseBalances(data) {
  if(!Array.isArray(data?.balances))throw new Error('持仓响应缺少 balances 数组');
  const positions=data.balances.map(row=>{
    const b=row.balance||{}, f=row.tokenFilterResult||{}, t=f.token||{};
    const quantity=num(b.shiftedBalance ?? row.userToken?.humanAmountRemaining), price=num(f.priceUSD);
    const network=String(t.networkId ?? row.userToken?.networkId ?? row.activeTrade?.networkId ?? b.tokenId?.split(':').pop() ?? '');
    const address=b.tokenAddress||t.address||row.userToken?.tokenAddress||'';
    const cash=isWebCash(network,address),solCash=isSolCash(network,address);
    const imageUrls=imageCandidates(t.info?.imageSmallUrl,t.info?.imageLargeUrl,t.info?.imageThumbUrl);
    const useLivePrice=row.valuation?.useLivePrice!==false;
    const product=quantity===0?0:quantity!==null&&(price!==null||!useLivePrice)?quantity*(useLivePrice?price:0):null;
    return {address,symbol:t.symbol||t.name||'未知代币',imageUrl:imageUrls[0]||'',imageUrls,network,chain:chain(network),quantity,price:solCash?1:price,value:solCash?quantity:num(product),include:!cash&&(solCash||row.valuation?.includeInEquity===true),useLivePrice,webCashExcluded:cash};
  });
  // Missing valuation must not silently become a made-up complete account value.
  const issues=[];
  const missingFlags=data.balances.filter((r,i)=>!positions[i].webCashExcluded&&!isSolCash(positions[i].network,positions[i].address)&&typeof r.valuation?.includeInEquity!=='boolean').length;
  if(missingFlags)issues.push(`${missingFlags}项余额缺少includeInEquity标记`);
  const totals={holdings:0,other:0};
  for(const p of positions.filter(p=>p.include)){if(p.value===null)issues.push(`${p.symbol}（${p.chain}）缺少有效数量或价格`);else totals.holdings+=p.value;}
  // Match the profile's actual total: holdings + otherEquity. Native raw balances
  // and perps details are auxiliary fields, NOT extra summands or required quotes.
  if(data.otherEquity!=null){const value=num(data.otherEquity);if(value===null)issues.push('otherEquity不是有效数值');else totals.other=value;}
  const total=totals.holdings+totals.other;
  if(!Number.isFinite(total))issues.push('资产合计超出有效数值范围');
  const complete=issues.length===0;
  return {positions,...cashSummary(positions),total:complete?total:null,complete,valuationIssues:issues.slice(0,20),equityBreakdown:totals,equityVersion:2,equitySource:'FOMO网页口径：持仓估值 + otherEquity；原生余额/永续明细不另加',nativeBalanceCount:Array.isArray(data.nativeEvmBalances)?data.nativeEvmBalances.length:0,updatedAt:Date.now()};
}
const tokenName=value=>typeof value==='string'&&value.trim()!=='未知代币'?value.trim().slice(0,128):'';
const isKnownCash=(network,address)=>isWebCash(network,address)||isSolCash(network,address);
export function classifySwap(s){
  if(sameAsset({network:s.inNetworkId??s.networkId,address:s.inTokenAddress},s.outNetworkId??s.networkId,s.outTokenAddress))return {action:'SWAP',source:'same-asset'};
  const inputCash=isKnownCash(s.inNetworkId??s.networkId,s.inTokenAddress),outputCash=isKnownCash(s.outNetworkId??s.networkId,s.outTokenAddress);
  // Exact chain + verified cash address only. A token priced near $1 is NOT proof.
  if(inputCash&&outputCash)return {action:'SWAP',source:'cash-pair'};
  if(inputCash&&s.outTokenAddress)return {action:'BUY',source:'cash-in'};
  if(outputCash&&s.inTokenAddress)return {action:'SELL',source:'cash-out'};
  if(s.outTradeId&&!s.inTradeId)return {action:'BUY',source:'trade-id'};
  if(s.inTradeId&&!s.outTradeId)return {action:'SELL',source:'trade-id'};
  return {action:'SWAP',source:'unresolved'};
}
export function tradeDisplaySymbol(network,address,symbol){
  // Verified website history alias. Keep the actual wrapped contract and raw name.
  return String(network)==='4663'&&String(address).toLowerCase()==='0x0bd7d308f8e1639fab988df18a8011f41eacad73'&&symbol==='WETH'?'ETH':symbol;
}
export function swapSides(s) {
  const {action}=classifySwap(s);
  const sides=action==='BUY'?['out']:action==='SELL'?['in']:['in','out'];
  return sides.map(side=>({side,tradeId:s[side+'TradeId']||null,address:s[side+'TokenAddress']||'',network:String(s[side+'NetworkId']??s.networkId??'')}));
}
export function assetMetadata(account,network,address,tradeId) {
  const exact=account?.tradeMetadata?.[tradeId];
  const p=account?.positions?.find(p=>sameAsset(p,network,address));
  const matches=[...Object.values(account?.tradeMetadata||{}),...(account?.positionMetadata||[])].filter(m=>sameAsset(m,network,address)).sort((a,b)=>b.updatedAt-a.updatedAt);
  const verified=sameAsset(exact,network,address)?exact:null;
  const sources=[verified,p,...matches].filter(Boolean);
  const symbol=sources.map(m=>tokenName(m.symbol)).find(Boolean)||(isKnownCash(network,address)?'USDC':'未知代币');
  const imageUrls=imageCandidates(...sources.flatMap(m=>[m.imageUrls,m.imageUrl]));
  const quotes=[{price:p?.price,at:account?.updatedAt||0,source:'持仓行情'},...matches.map(m=>({price:m.price,at:m.updatedAt||0,source:'头寸行情'}))]
    .filter(q=>num(q.price)!==null&&q.price>=0).sort((a,b)=>b.at-a.at);
  const quote=quotes[0];
  return {symbol,imageUrls,imageUrl:imageUrls[0]||'',price:quote?.price??null,priceAt:quote?.at||null,priceSource:quote?.source||''};
}
export function signalNeedsMetadata(e) {
  return e.metadataPending===true||!e.symbol||e.symbol.includes('未知代币')||(e.action!=='SWAP'&&e.price==null)||!e.imageUrl||!e.imageUrls?.length;
}
export function rawSwapFromSignal(e) {
  // Preserve only public transaction identifiers/amounts, not credentials or a whole response.
  return {id:e.swapId,createdAt:e.createdAt,isOffPlatform:e.isOffPlatform,inTradeId:e.inTradeId||(e.action==='SELL'?e.tradeId:null),outTradeId:e.outTradeId||(e.action==='BUY'?e.tradeId:null),
    inTokenAddress:e.inAddress||(e.action==='SELL'?e.address:null),outTokenAddress:e.outAddress||(e.action==='BUY'?e.address:null),
    inNetworkId:e.inNetwork||(e.action==='SELL'?e.network:null),outNetworkId:e.outNetwork||(e.action==='BUY'?e.network:null),
    inHumanAmount:e.inQuantity??(e.action==='SELL'?e.quantity:null),outHumanAmount:e.outQuantity??(e.action==='BUY'?e.quantity:null),
    humanUsdAmountIn:e.inUsdAmount??(e.action==='BUY'?e.value:null),humanUsdAmountOut:e.outUsdAmount??(e.action==='SELL'?e.value:null)};
}
export function signalDisposition(event){
  // Only /swaps rows enter this pipeline. Balance changes and /trades.transfers
  // are never signal sources; a same-asset movement is not a buy/sell either.
  if(event.isOffPlatform===true)return {kind:'ignored',reason:'接口标记为站外交易'};
  const {source}=classifySwap(rawSwapFromSignal(event));
  if(source==='same-asset')return {kind:'ignored',reason:'同链同币转移，不是买卖'};
  if(source==='cash-pair')return {kind:'ignored',reason:'现金之间的兑换或转移，不是代币买卖'};
  if(['BUY','SELL'].includes(event.action)&&event.address)return {kind:'accepted',reason:''};
  return {kind:'pending',reason:'买卖方向或目标代币地址尚未明确'};
}
export const isTradeSignal=event=>signalDisposition(event).kind==='accepted';
export function swapSignal(s,profile,account) {
  const {action,source:directionSource}=classifySwap(s);
  const buy=action==='BUY', sell=action==='SELL';
  const address=buy?s.outTokenAddress:sell?s.inTokenAddress:null;
  const network=String(buy?(s.outNetworkId??s.networkId):sell?(s.inNetworkId??s.networkId):(s.networkId??s.outNetworkId??''));
  const tradeId=buy?s.outTradeId:sell?s.inTradeId:null;
  const sides=swapSides(s).map(side=>{const metadata=assetMetadata(account,side.network,side.address,side.tradeId);return {...side,...metadata,rawSymbol:metadata.symbol,symbol:tradeDisplaySymbol(side.network,side.address,metadata.symbol)};});
  const target=buy||sell?sides[0]:null;
  const symbol=target?.symbol||sides.map(side=>side.symbol).join(' → ');
  const metadataPending=sides.some(side=>side.symbol==='未知代币');
  const value=num(buy?s.humanUsdAmountIn:sell?s.humanUsdAmountOut:null);
  const quantity=num(buy?s.outHumanAmount:sell?s.inHumanAmount:null);
  const imageUrls=imageCandidates(...sides.map(side=>side.imageUrls));
  return {id:profile+':'+s.id,swapId:s.id,profile,action,directionSource,isOffPlatform:s.isOffPlatform===true,address,tradeId,network,chain:chain(network),symbol,rawSymbol:target?.rawSymbol||symbol,metadataPending,imageUrl:imageUrls[0]||'',imageUrls,quantity,value,valueSource:buy?'humanUsdAmountIn':sell?'humanUsdAmountOut':'',price:target?.price??null,priceAt:target?.priceAt||null,priceSource:target?.priceSource||'',executionPrice:quantity>0&&value!==null?value/quantity:null,ratio:ratio(value,account?.total),accountTotalAtDetection:num(account?.total),accountTotalCapturedAt:account?.updatedAt||null,createdAt:s.createdAt,detectedAt:Date.now(),inTradeId:s.inTradeId||null,outTradeId:s.outTradeId||null,inSymbol:sides.find(side=>side.side==='in')?.symbol||'',outSymbol:sides.find(side=>side.side==='out')?.symbol||'',inAddress:s.inTokenAddress,outAddress:s.outTokenAddress,inNetwork:s.inNetworkId??s.networkId,outNetwork:s.outNetworkId??s.networkId,inQuantity:num(s.inHumanAmount),outQuantity:num(s.outHumanAmount),inUsdAmount:num(s.humanUsdAmountIn),outUsdAmount:num(s.humanUsdAmountOut),signalVersion:2,telegram:'未推送'};
}
export function reconcileSignal(event,raw,account){
  if(!event.swapId||raw?.id!==event.swapId)return {changes:[],rejected:'交易ID不一致'};
  // Reject reused/mismatched IDs instead of combining two different assets.
  const previous=rawSwapFromSignal(event);
  for(const side of ['in','out']){
    const address=previous[side+'TokenAddress'],network=previous[side+'NetworkId']||undefined;
    const nextAddress=raw[side+'TokenAddress'],nextNetwork=raw[side+'NetworkId']??raw.networkId;
    if(address&&nextAddress&&!sameAsset({address,network:network??nextNetwork},nextNetwork??network,nextAddress))return {changes:[],rejected:side+'侧的链或地址不一致'};
  }
  const merged={...previous};
  for(const [key,value] of Object.entries(raw))if(value!=null)merged[key]=value;
  const repaired=swapSignal(merged,event.profile,account),directionChanged=repaired.action!==event.action;
  event.isOffPlatform=repaired.isOffPlatform;
  // A partial response must not turn an already identified trade back into "unknown".
  if(directionChanged&&repaired.action==='SWAP')return {changes:[],rejected:''};
  const changes=[],oldValue=event.value;
  const set=(key,value,label)=>{if(event[key]!==value){event[key]=value;if(label&&!changes.includes(label))changes.push(label);}};
  if(directionChanged)set('action',repaired.action,'方向');
  for(const key of ['address','network','chain','tradeId','directionSource','valueSource'])if(repaired[key]!=null&&repaired[key]!=='')set(key,repaired[key]);
  if(!repaired.metadataPending||directionChanged){set('symbol',repaired.symbol,'币种');event.rawSymbol=repaired.rawSymbol;event.metadataPending=repaired.metadataPending;}
  for(const key of ['quantity','value'])if(repaired[key]!=null||directionChanged)set(key,repaired[key],key==='quantity'?'数量':'金额');
  const amountChanged=event.value!==oldValue;
  if(directionChanged||amountChanged){
    // Never backfill a historical percentage from today's portfolio value.
    event.ratio=ratio(event.value,event.accountTotalAtDetection);
    event.ratioNote=num(event.value)===null?'接口尚未提供有效订单金额，无法计算账户占比':event.ratio==null?'未保存首次检测时的有效总资产，无法还原账户占比':'按首次检测时保存的总资产计算';
  }
  if(directionChanged||amountChanged||changes.includes('数量'))event.executionPrice=event.quantity>0&&num(event.value)!==null?event.value/event.quantity:null;
  if((directionChanged||event.price==null)&&repaired.price!=null){event.price=repaired.price;event.priceAt=repaired.priceAt;event.priceSource=repaired.priceSource;}
  else if(directionChanged){event.price=null;event.priceAt=null;event.priceSource='';}
  if(directionChanged||!event.imageUrl)event.imageUrl=repaired.imageUrl||'';
  if(repaired.imageUrls?.length||directionChanged)event.imageUrls=repaired.imageUrls;
  for(const key of ['inTradeId','outTradeId','inAddress','outAddress','inNetwork','outNetwork','inQuantity','outQuantity','inUsdAmount','outUsdAmount'])if(repaired[key]!=null&&repaired[key]!=='')event[key]=repaired[key];
  for(const key of ['inSymbol','outSymbol'])if(repaired[key]&&!repaired[key].includes('未知代币'))event[key]=repaired[key];
  event.signalVersion=2;
  if(changes.length){event.correctedAt=Date.now();event.correctionSummary=changes.join('、')+'已按同一交易ID校正；未重复推送';}
  // Deliberately preserve id, timestamps, original equity snapshot and Telegram state.
  return {changes,rejected:''};
}
export function holdingCount(positions){return positions?.filter(p=>p.include!==false&&num(p.quantity)>0).length??null;}
export function filterPositions(rows,enabled,threshold){const t=num(threshold);return enabled?rows.filter(p=>p.value===null||p.value>=(t!==null&&t>=0?t:1000)):rows;}
export function newSwaps(swaps,seen,startAt){return swaps.filter(s=>s.id&&!seen.has(s.id)&&Number.isFinite(Date.parse(s.createdAt))&&Date.parse(s.createdAt)>=startAt);}
export function beijing(value){return new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});}
export function safePreview(value){
  return redact(JSON.stringify(value,(key,v)=>/authorization|cookie|token$|password|secret|refresh|signature/i.test(key)?'[已隐藏]':v)||'').slice(0,700);
}
export function redact(value){return String(value??'').replace(/Bearer\s+\S+/gi,'Bearer <已隐藏>').replace(/\beyJ[\w-]+\.[\w-]+\.[\w-]+/g,'<凭证已隐藏>').replace(/\b\d{5,}:[A-Za-z0-9_-]{20,}/g,'<Bot密钥已隐藏>');}
