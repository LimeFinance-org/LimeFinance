import {isTradeSignal} from './core.js';
const ZERO='0x0000000000000000000000000000000000000000';
// Chain IDs come from FOMO; GMGN uses chain slugs. Never infer a chain from 0x.
export const GMGN_CHAINS=[
  // Robinhood's verified cash token at this address is USDG, not USDC.
  // GMGN must still return matching address/symbol/decimals before it is used.
  {id:'4663',key:'robinhood',name:'Robinhood',symbol:'ETH',native:ZERO,decimals:18,usdc:'0x5fc5360d0400a0fd4f2af552add042d716f1d168',usdcSymbol:'USDG'},
  // GMGN's BSC zero-address token metadata currently reports ETH. Use WBNB
  // only as the price source; the balance query remains on the native zero address.
  {id:'56',key:'bsc',name:'BSC',symbol:'BNB',native:ZERO,nativePrice:'0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c',decimals:18,usdc:'0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d',usdt:'0x55d398326f99059ff775485246999027b3197955'},
  // Live GMGN responses distinguish native SOL (...11111) from WSOL (...11112).
  // Use native SOL for balance/payment identity and WSOL only for its quote.
  {id:'1399811149',key:'sol',name:'SOL',symbol:'SOL',native:'So11111111111111111111111111111111111111111',nativePrice:'So11111111111111111111111111111111111111112',decimals:9,usdc:'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',usdt:'Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB'},
  {id:'8453',key:'base',name:'Base',symbol:'ETH',native:ZERO,decimals:18,usdc:'0x833589fcd6edb6e08f4c7c32d4f71b54bda02913'},
  {id:'1',key:'eth',name:'ETH',symbol:'ETH',native:ZERO,decimals:18,usdc:'0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48',usdt:'0xdac17f958d2ee523a2206206994597c13d831ec7'},
];
// These GMGN-linked wallets are intentionally outside this copy-trading scope.
// They must not make the five supported wallets look incomplete.
const IGNORED_CHAINS=new Set(['arc','stable']);
export const gmgnDefaults={mode:'ratio',fixedUsd:'20',maxOrderUsd:'100',dailyBudgetUsd:'500',gasReserveUsd:'5',slippage:1,maxAgeSeconds:60,autoConvert:true,wallets:{},currencies:{}};
// Only explicit aliases; an EVM-looking wallet is not proof of a particular chain.
const CHAIN_ALIASES=new Map([
  ['solana','sol'],['ethereum','eth'],['bnb','bsc'],['bnb-chain','bsc'],
  ['bnbchain','bsc'],['binance-smart-chain','bsc'],
]);
export function chainOf(id){
  if(typeof id!=='string'&&typeof id!=='number')return undefined;
  const value=String(id).trim().toLowerCase(),key=CHAIN_ALIASES.get(value)||value;
  return GMGN_CHAINS.find(c=>c.id===key||c.key===key);
}
// Log only the chain field, never the whole user response or arbitrary objects.
export function chainLabel(value){
  if(value==null||value==='')return '未返回链名';
  if(typeof value!=='string'&&typeof value!=='number')return '链名格式异常';
  const text=String(value).trim();return /^[a-z0-9][a-z0-9_-]{0,31}$/i.test(text)?text:'链名格式异常';
}
export function addressKey(chain,address){return chain==='sol'?String(address||''):String(address||'').toLowerCase();}
export function validAddress(chain,address){
  if(typeof address!=='string')return false;
  if(chain!=='sol')return /^0x[0-9a-fA-F]{40}$/.test(address);
  if(!/^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(address))return false;
  let n=0n;const alphabet='123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz';
  for(const c of address)n=n*58n+BigInt(alphabet.indexOf(c));
  return (address.match(/^1*/)[0].length)+(n===0n?0:Math.ceil(n.toString(16).length/2))===32;
}
// Exact decimal arithmetic, rounded down only at the final base-unit conversion.
export function fraction(v){
  if(v==null||typeof v==='boolean')throw new Error('金额缺失');
  const m=String(v).match(/^(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/i);
  if(!m||String(v).length>100)throw new Error('金额格式无效');
  const places=(m[2]?.length||0)-Number(m[3]||0);if(Math.abs(places)>80)throw new Error('金额精度异常');
  let n=BigInt(m[1]+(m[2]||'')),d=1n;if(places>=0)d=10n**BigInt(places);else n*=10n**BigInt(-places);return {n,d};
}
export function units(value,decimals){const f=fraction(value);if(!Number.isInteger(decimals)||decimals<0||decimals>30)throw new Error('代币精度无效');return f.n*10n**BigInt(decimals)/f.d;}
export function decimal(raw,decimals){const s=BigInt(raw).toString().padStart(decimals+1,'0');return decimals?(s.slice(0,-decimals)+'.'+s.slice(-decimals)).replace(/\.?0+$/,''):s;}
export const USD_SCALE=100000000n;
export function validateRules(value){
  // Manual wallet/payment selections are legacy fields. They are deliberately
  // discarded so an old config cannot override automatic asset selection.
  const v={...gmgnDefaults,...value,wallets:{},currencies:{},autoConvert:true};
  if(!['ratio','fixed'].includes(v.mode))throw new Error('请选择比例或固定金额');
  for(const k of ['fixedUsd','maxOrderUsd','dailyBudgetUsd','gasReserveUsd'])if(units(v[k],8)<=0n||units(v[k],8)>10000000000000000n)throw new Error('金额须大于0且不超过1亿');
  if(units(v.fixedUsd,8)>units(v.maxOrderUsd,8))throw new Error('固定金额不能超过单笔上限');
  if(!Number.isInteger(Number(v.slippage))||v.slippage<1||v.slippage>50)throw new Error('滑点须为1–50的整数百分比');
  if(!Number.isInteger(Number(v.maxAgeSeconds))||v.maxAgeSeconds<5||v.maxAgeSeconds>300)throw new Error('信号有效期须为5–300秒');
  return {...v,slippage:Number(v.slippage),maxAgeSeconds:Number(v.maxAgeSeconds),autoConvert:!!v.autoConvert};
}
const WALLET_BALANCE_FIELDS=['native_balance','nativeBalance','native_amount','nativeAmount','lamports','wei','raw_balance','rawBalance','shiftedBalance','human_balance','humanBalance','human_amount','humanAmount','amount','quantity','token_address','tokenAddress','mint','mintAddress','symbol','token_symbol','tokenSymbol','is_native','isNative','native','token_type','tokenType','type','decimals','decimal','chain','wallet_address','walletAddress'];
function walletBalanceRow(wallet){
  const row={};
  for(const key of WALLET_BALANCE_FIELDS)if(wallet?.[key]!==undefined&&wallet?.[key]!==null)row[key]=wallet[key];
  if(wallet?.balance&&typeof wallet.balance==='object')row.balance=wallet.balance;
  if(!Object.keys(row).some(key=>!['chain','wallet_address','walletAddress'].includes(key)))return null;
  row.chain=wallet.chain;row.wallet_address=wallet.address;return row;
}
export function parseWallets(data){
  if(!Array.isArray(data?.wallets))throw new Error('GMGN 钱包响应缺少 wallets 数组；不推测地址');
  const seen=new Set(),out=[];
  for(const [index,w] of data.wallets.entries()){
    const c=chainOf(w?.chain),reportedChain=chainLabel(w?.chain);
    if(!c){
      if(IGNORED_CHAINS.has(String(reportedChain).toLowerCase()))continue;
      // Keep an explicit incomplete row: dropping it would understate ALL-chain cash.
      // Its address is display-only and must never become a route or API query.
      const address=typeof w?.address==='string'&&/^(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,100})$/.test(w.address)?w.address:'';
      out.push({id:`unsupported:${index}`,chain:reportedChain,reportedChain,supported:false,address,assets:[],error:`未接入链 ${reportedChain}：未查询余额，不按0计入全链资金`});
      continue;
    }
    if(!validAddress(c.key,w.address))throw new Error('GMGN 钱包地址或链无效');
    const address=addressKey(c.key,w.address),id=`${c.key}:${address}`;
    if(!seen.has(id)){
      seen.add(id);
      // /v1/user/info normally carries the main/native balance in
      // wallets[].balances. Some responses put it directly on the wallet
      // object instead, so retain only known balance fields from both shapes.
      const rows=Array.isArray(w?.balances)?w.balances:w?.balances&&typeof w.balances==='object'?[w.balances]:[];
      const sourceBalances=rows.filter(row=>row&&typeof row==='object').slice(0,100);
      const direct=walletBalanceRow(w);if(direct)sourceBalances.push(direct);
      out.push({id,chain:c.key,reportedChain,supported:true,address,sourceBalances,assets:[],error:''});
    }
  }return out;
}
export function parseTokenInfo(data,chain,address,decimalsOverride){
  const c=chainOf(chain);if(!c)throw new Error('尚未接入此链的代币信息');chain=c.key;
  const source=data?.token||data;if(!source||typeof source!=='object')throw new Error('代币信息缺失');
  // Some GMGN deployments wrap the token object as {token:{...}}.  The
  // wrapped SOL metadata has occasionally reported decimals=0 even though
  // SOL is always 9 decimals.  Override the parsed token object itself, not
  // only the outer response, so small native balances cannot be truncated.
  const v=decimalsOverride==null?source:{...source,decimals:decimalsOverride};
  const actual=v.address??v.token_address;if(!actual||addressKey(chain,actual)!==addressKey(chain,address))throw new Error('GMGN 代币信息与请求地址不一致');
  if(v.chain!=null&&chainOf(v.chain)?.key!==chain)throw new Error('GMGN 代币信息链不一致');
  // Current /v1/token/info returns price:{address,price,...}; older replies use a scalar.
  const nested=v.price!==null&&typeof v.price==='object';
  if(nested&&v.price.address!=null&&addressKey(chain,v.price.address)!==addressKey(chain,address))throw new Error('GMGN 价格信息与请求地址不一致');
  const decimals=v.decimals==null||v.decimals===''?NaN:Number(v.decimals),price=nested?v.price.price:(v.price??v.price_usd);
  if(!Number.isInteger(decimals)||decimals<0||decimals>30||fraction(price).n<=0n)throw new Error('代币精度或美元价格无效');
  return {chain,address:addressKey(chain,address),decimals,price:String(price),symbol:String(v.symbol||'').slice(0,32)};
}
export function parseBalance(data,info,expectedWallet=''){
  if(!data||typeof data!=='object')throw new Error('余额格式未知');
  let v=data;
  if(Array.isArray(data.balances)){
    const rows=data.balances;
    if(!rows.length)throw new Error('余额数组为空');
    const matches=rows.filter(row=>{
      if(!row||typeof row!=='object')return false;
      const token=row.token_address??row.address;
      const wallet=row.wallet_address??row.wallet;
      if(token&&addressKey(info.chain,token)!==info.address)return false;
      if(expectedWallet&&wallet&&addressKey(info.chain,wallet)!==addressKey(info.chain,expectedWallet))return false;
      return true;
    });
    if(matches.length!==1)throw new Error(matches.length?'余额数组包含多条无法区分的记录':'余额返回了其他代币或钱包');
    v=matches[0];
  }
  if(!v||typeof v!=='object')throw new Error('余额格式未知');
  const actual=v.token_address??v.address;
  if(actual&&addressKey(info.chain,actual)!==info.address)throw new Error('余额返回了其他代币');
  const returnedWallet=v.wallet_address??v.wallet;
  if(expectedWallet&&returnedWallet&&addressKey(info.chain,returnedWallet)!==addressKey(info.chain,expectedWallet))throw new Error('余额返回了其他钱包');
  if(v.chain!=null&&chainOf(v.chain)?.key!==info.chain)throw new Error('余额返回了其他链');
  if(v.decimals!=null&&Number(v.decimals)!==info.decimals)throw new Error('余额精度与代币信息不一致');
  // Current GMGN returns {balances:[{balance:"human amount",decimal:0}]}.
  // The singular `decimal` is not the token precision (live responses report 0),
  // so use the independently verified /v1/token/info decimals for conversion.
  let raw;
  if(v.raw_balance!=null){if(!/^\d{1,100}$/.test(String(v.raw_balance)))throw new Error('原始余额不是整数');raw=BigInt(v.raw_balance);if(v.human_balance!=null&&units(v.human_balance,info.decimals)!==raw)throw new Error('原始余额与可读余额不一致');}
  else if(v.human_balance!=null)raw=units(v.human_balance,info.decimals);
  else if(v.balance!=null){
    // GMGN's current balance field is a human-unit decimal string, including
    // EVM responses. If an independent USD value is present, still cross-check it.
    const candidate=units(v.balance,info.decimals),p=fraction(info.price),calculated=candidate*p.n*USD_SCALE/(10n**BigInt(info.decimals)*p.d);
    if(v.usd_value!=null){
      const reported=units(v.usd_value,8);
      const difference=calculated>reported?calculated-reported:reported-calculated;
      if(difference>reported/100n+10000n)throw new Error('余额单位/美元估值不一致，禁止使用此金额');
    }
    raw=candidate;
  }else throw new Error('余额缺少 balance：需要 GMGN balances 数组中的 balance 字段');
  const price=fraction(info.price),usd=raw*price.n*USD_SCALE/(10n**BigInt(info.decimals)*price.d);
  return {...info,raw:raw.toString(),usd:decimal(usd,8)};
}
function field(row,...keys){for(const key of keys){const value=row?.[key];if(value!==undefined&&value!==null&&value!=='')return value;}return undefined;}
function sourceToken(row){const token=field(row,'token_address','tokenAddress','mint','mintAddress');if(token!=null)return token;const nested=row?.token;return nested&&typeof nested==='object'?field(nested,'token_address','tokenAddress','mint','mintAddress','address'):undefined;}
function sourceWallet(row){return field(row,'wallet_address','walletAddress','owner','ownerAddress','wallet');}
function sourceChain(row){return field(row,'chain','chainName','network','networkName');}
function sourceSymbol(row){const symbol=field(row,'symbol','token_symbol','tokenSymbol');if(symbol!=null)return symbol;const nested=row?.token;return nested&&typeof nested==='object'?field(nested,'symbol','token_symbol','tokenSymbol'):undefined;}
function sourceNative(row){const nested=row?.balance&&typeof row.balance==='object'?row.balance:null;return row?.is_native===true||row?.isNative===true||row?.native===true||String(field(row,'token_type','tokenType','type')||'').toLowerCase()==='native'||['native_balance','nativeBalance','native_amount','nativeAmount','lamports','wei'].some(key=>row?.[key]!==undefined&&row?.[key]!==null)||!!nested&&['native_balance','nativeBalance','native_amount','nativeAmount','lamports','wei'].some(key=>nested[key]!==undefined&&nested[key]!==null);}
// Find the one native/main-currency row that belongs to a wallet. A row with
// no token address is accepted only when GMGN explicitly marks it native or
// its symbol matches the expected chain currency; this prevents a missing
// token address from being mistaken for SOL/ETH/BNB.
export function findReportedBalance(rows,info,expectedWallet='',expectedSymbol=''){
  if(!Array.isArray(rows))return null;
  const candidates=rows.filter(row=>{
    if(!row||typeof row!=='object')return false;
    const wallet=sourceWallet(row);if(expectedWallet&&wallet&&addressKey(info.chain,wallet)!==addressKey(info.chain,expectedWallet))return false;
    const chain=sourceChain(row);if(chain!=null&&chainOf(chain)?.key!==info.chain)return false;
    return true;
  });
  const unique=matches=>{
    if(matches.length>1)throw new Error('GMGN user/info 原生余额包含多条无法区分的记录');
    return matches[0]||null;
  };
  // Prefer an explicitly native row over a wrapped-native/token row with the
  // same address. The latter can legitimately report zero while native SOL,
  // BNB or ETH is present in the wallet.
  const marked=candidates.filter(sourceNative);if(marked.length)return unique(marked);
  const bySymbol=expectedSymbol?candidates.filter(row=>{const symbol=sourceSymbol(row);return symbol&&String(symbol).toUpperCase()===String(expectedSymbol).toUpperCase();}):[];
  if(bySymbol.length)return unique(bySymbol);
  const matches=candidates.filter(row=>{
    const token=sourceToken(row);
    if(token!=null)return addressKey(info.chain,token)===info.address;
    // A few responses use `address` for the asset while others use it for
    // the wallet. Treat it as an asset only when it is not the requested
    // wallet; otherwise continue with native/symbol matching below.
    const rowAddress=field(row,'address');
    if(rowAddress!=null&&(!expectedWallet||addressKey(info.chain,rowAddress)!==addressKey(info.chain,expectedWallet))&&addressKey(info.chain,rowAddress)===info.address)return true;
    return false;
  });
  return unique(matches);
}
function scalarAmount(value){return value!==undefined&&value!==null&&typeof value!=='object'&&typeof value!=='function'&&typeof value!=='boolean'?value:undefined;}
function humanAmount(value){const scalar=scalarAmount(value);if(scalar===undefined)return undefined;try{fraction(scalar);return String(scalar);}catch{return undefined;}}
function rawAmount(value){const scalar=scalarAmount(value);if(scalar===undefined)return undefined;try{const f=fraction(scalar);if(f.n%f.d!==0n)return undefined;const text=(f.n/f.d).toString();return /^\d{1,100}$/.test(text)?text:undefined;}catch{return undefined;}}
// GMGN documents native_balance as a raw base-unit value, but some responses
// serialize it as a decimal string such as "1978999.0". Accept exact
// integer-valued decimals as raw units. A sub-one value remains supported as
// a legacy human-unit response and is handled by nativeHumanAmount below.
function nativeHumanAmount(value){const scalar=scalarAmount(value);if(scalar===undefined)return undefined;try{const f=fraction(scalar);return f.n<f.d?String(scalar):undefined;}catch{return undefined;}}
function amountIsPositive(value){try{return fraction(value).n>0n;}catch{return false;}}
function firstAmount(values,parser){let first;for(const value of values){const parsed=parser(value);if(parsed===undefined)continue;if(first===undefined)first=parsed;if(amountIsPositive(parsed))return parsed;}return first;}
function values(row,...keys){return keys.map(key=>row?.[key]);}
// /v1/user/info has appeared with both snake_case and camelCase balance
// fields. Build a clean object instead of spreading the source row: source
// rows may also contain a formatted USD value or an unrelated zero field.
// GMGN's `balance` is human units; raw/native aliases are base units.
export function parseReportedBalance(row,info,expectedWallet=''){
  if(!row||typeof row!=='object')throw new Error('GMGN user/info 原生余额格式未知');
  const out={},directToken=sourceToken(row),rowAddress=field(row,'address');
  const token=directToken??(rowAddress!=null&&addressKey(info.chain,rowAddress)===info.address?rowAddress:undefined);
  const wallet=sourceWallet(row),chain=sourceChain(row);
  if(token!=null)out.token_address=token;
  if(wallet!=null)out.wallet_address=wallet;
  if(chain!=null)out.chain=chain;
  const nested=row.balance&&typeof row.balance==='object'?row.balance:null;
  const human=firstAmount([
    ...values(row,'human_balance','humanBalance','human_amount','humanAmount','amount_cur','amountCur','ui_amount','uiAmount','quantity'),
    row.balance,
    ...values(row,'amount'),
    ...(nested?values(nested,'human_balance','humanBalance','human_amount','humanAmount','amount_cur','amountCur','ui_amount','uiAmount','amount','quantity','value'):[])
  ],humanAmount);
  const raw=firstAmount([
    ...values(row,'raw_balance','rawBalance','native_balance','nativeBalance','lamports','wei','shiftedBalance'),
    ...(nested?values(nested,'raw_balance','rawBalance','native_balance','nativeBalance','lamports','wei','shiftedBalance','raw'):[])
  ],rawAmount);
  // Some older deployments label a human native amount `native_balance`.
  // Only use it as human units when no valid raw candidate exists.
  const nativeHuman=firstAmount([...values(row,'native_balance','nativeBalance','native_amount','nativeAmount'),...(nested?values(nested,'native_balance','nativeBalance','native_amount','nativeAmount'):[])],nativeHumanAmount);
  // GMGN user/info can include a zero-valued generic `balance` alongside the
  // real native amount in `native_balance` (lamports for SOL, wei for EVM).
  // Prefer an explicit positive raw amount so that the placeholder cannot
  // erase a dust balance. Keep a nonzero human amount when the raw alias is
  // explicitly zero, preserving compatibility with older responses where
  // `native_balance` was mislabeled as a zero raw field.
  let humanRaw=null;try{if(human!==undefined)humanRaw=units(human,info.decimals);}catch{}
  const rawNonzero=raw!==undefined&&BigInt(raw)>0n,nativeHumanNonzero=nativeHuman!==undefined&&amountIsPositive(nativeHuman),humanNonzero=humanRaw!==null&&humanRaw>0n;
  if(rawNonzero)out.raw_balance=raw;
  else if(nativeHumanNonzero&&!humanNonzero)out.human_balance=nativeHuman;
  else if(humanNonzero||human!==undefined)out.human_balance=human;
  else if(nativeHuman!==undefined)out.human_balance=nativeHuman;
  else if(raw!==undefined)out.raw_balance=raw;
  else throw new Error('GMGN user/info 原生余额缺少可解析金额');
  return parseBalance(out,info,expectedWallet);
}
export function walletValue(wallet){
  if(wallet.supported===false||!chainOf(wallet.chain)||wallet.error||!wallet.updatedAt||!wallet.assets?.length)throw new Error('钱包余额不完整');
  return wallet.assets.reduce((sum,a)=>sum+units(a.usd,8),0n);
}
export function cashOf(wallet,rules){
  if(wallet.supported===false||!chainOf(wallet.chain)||wallet.error||!wallet.updatedAt||!wallet.assets?.length)throw new Error('钱包余额不完整');
  const total=walletValue(wallet),reserve=units(rules.gasReserveUsd,8);
  return total>reserve?total-reserve:0n;
}
export function cashSummary(wallets,rules){
  let value=0n,ready=0;const unsupported=new Set();
  for(const w of wallets){
    if(w.supported===false||!chainOf(w.chain))unsupported.add(chainLabel(w.reportedChain??w.chain));
    try{value+=cashOf(w,rules);ready++;}catch{/* A missing balance stays unknown, not zero. */}
  }
  return {knownCashUsd:ready?decimal(value,8):null,readyWallets:ready,totalWallets:wallets.length,complete:wallets.length>0&&ready===wallets.length,unsupportedChains:[...unsupported]};
}
function readyWallet(wallet){return wallet?.supported!==false&&!!chainOf(wallet?.chain)&&!wallet.error&&!!wallet.updatedAt&&Array.isArray(wallet.assets)&&wallet.assets.length>0;}
function choosePaymentAsset(wallet,chain,budget,rules,outputAddress){
  const reserve=units(rules.gasReserveUsd,8),nativeAddress=addressKey(chain.key,chain.native);
  const native=wallet.assets.find(a=>addressKey(chain.key,a.address)===nativeAddress);
  if(!native||units(native.usd,8)<reserve)return null;
  // Only use the cash assets queried by the balance refresh. Never spend an
  // arbitrary held token just because its USD value is large.
  const priority=[chain.native,chain.usdc,chain.usdt].filter(Boolean).map(a=>addressKey(chain.key,a));
  const candidates=priority.map(address=>wallet.assets.find(a=>addressKey(chain.key,a.address)===address)).filter(Boolean);
  const output=addressKey(chain.key,outputAddress);
  return candidates.find(a=>addressKey(chain.key,a.address)!==output&&units(a.usd,8)-(addressKey(chain.key,a.address)===nativeAddress?reserve:0n)>=budget)||null;
}
export function planBuy(signal,wallets,rules,now,armedAt){
  if(signal.action!=='BUY'||!isTradeSignal(signal))throw new Error('仅处理 FOMO 新买入，不处理卖出/转账');
  const created=typeof signal.createdAt==='number'?signal.createdAt:Date.parse(signal.createdAt);
  if(!signal.swapId||!Number.isFinite(created)||created<=armedAt||signal.detectedAt<armedAt||created>now+5000||now-created>rules.maxAgeSeconds*1000)throw new Error('历史、过期或时间异常的信号，已跳过');
  const chain=chainOf(signal.network);if(!chain)throw new Error('GMGN 尚未接入此链');
  if(!validAddress(chain.key,signal.address))throw new Error('信号代币地址无效');
  const targetWallets=wallets.filter(w=>w.chain===chain.key&&readyWallet(w));
  if(!targetWallets.length)throw new Error(`${chain.name} 没有可用的钱包余额`);
  const active=rules.mode==='ratio'?wallets:targetWallets;let all=0n;
  if(!active.length)throw new Error('没有钱包余额');
  for(const w of active){if(now-w.updatedAt>60000)throw new Error('全链钱包余额已过期，跳过本次跟单');all+=cashOf(w,rules);}
  let budget;
  if(rules.mode==='fixed')budget=units(rules.fixedUsd,8);
  else{
    const value=fraction(signal.value),total=fraction(signal.accountTotalAtDetection);
    if(total.n<=0n||value.n<=0n||value.n*total.d>total.n*value.d||!signal.accountTotalCapturedAt||now-signal.accountTotalCapturedAt>60000)throw new Error('对方账户占比缺失、异常或资产快照已过期');
    budget=all*value.n*total.d/(value.d*total.n);
  }
  if(budget<=0n)throw new Error('计算金额低于最小单位');
  if(budget>units(rules.maxOrderUsd,8))throw new Error('计算金额超过单笔上限，已跳过（不会擅自缩单）');
  const choice=targetWallets.map(wallet=>({wallet,asset:choosePaymentAsset(wallet,chain,budget,rules,signal.address)})).find(v=>v.asset);
  if(!choice){const error=new Error('目标链支付余额不足：待跨链调资（尚未接入），未下单；不会卖出已有持仓或错误跨链下单');Object.assign(error,{funding:{chain:chain.key,wallet:targetWallets[0]?.address||'',usd:decimal(budget,8),allCashUsd:decimal(all,8)}});throw error;}
  const {wallet,asset}=choice;
  if(asset.address===addressKey(chain.key,signal.address))throw new Error('支付币与买入币相同，已跳过');
  const price=fraction(asset.price),raw=budget*price.d*10n**BigInt(asset.decimals)/(USD_SCALE*price.n);
  if(raw<=0n||raw>BigInt(asset.raw))throw new Error('下单数量超出可用余额');
  return {chain:chain.key,wallet:wallet.address,usd:decimal(budget,8),allCashUsd:decimal(all,8),inputSymbol:asset.symbol,inputRawBefore:asset.raw,
    body:{chain:chain.key,from_address:wallet.address,input_token:asset.address,output_token:addressKey(chain.key,signal.address),input_amount:raw.toString(),slippage:rules.slippage,swap_mode:'ExactIn',...(['sol','bsc','eth'].includes(chain.key)?{is_anti_mev:true}:{})}};
}
export function validateQuote(quote,body){
  if(!quote||addressKey(body.chain,quote.input_token)!==body.input_token||addressKey(body.chain,quote.output_token)!==body.output_token||String(quote.input_amount)!==body.input_amount)throw new Error('报价币种/数量与跟单指令不符');
  if(!/^\d+$/.test(String(quote.output_amount))||BigInt(quote.output_amount)<=0n||!/^\d+$/.test(String(quote.min_output_amount))||BigInt(quote.min_output_amount)<=0n||BigInt(quote.min_output_amount)>BigInt(quote.output_amount))throw new Error('报价没有有效的输出下限');
  if(quote.slippage==null||!Number.isFinite(Number(quote.slippage))||Number(quote.slippage)>body.slippage||Number(quote.slippage)<0)throw new Error('报价滑点超出设置');
  if(BigInt(quote.min_output_amount)<BigInt(quote.output_amount)*BigInt(100-body.slippage)/100n)throw new Error('报价最小输出低于滑点保护下限');
  return {...body,min_output_amount:String(quote.min_output_amount)};
}
export function orderStatus(data){
  if(data?.status==='confirmed'||Number(data?.state)===30&&data?.status==='successful')return 'confirmed';
  if(['failed','expired'].includes(data?.status))return 'failed';
  return 'pending';
}
