import {test} from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto,generateKeyPairSync,verify,constants} from 'node:crypto';
import {GmgnApi,importSigningKey,signMessage,signatureMessage,sortedQuery} from '../gmgn-api.js';
import {GMGN_CHAINS,gmgnDefaults,chainOf,chainLabel,units,decimal,parseWallets,parseTokenInfo,parseBalance,findReportedBalance,parseReportedBalance,cashOf,cashSummary,planBuy,validateQuote,orderStatus,validateRules,validAddress} from '../gmgn-core.js';
import {CopyEngine} from '../gmgn-engine.js';
const NOW=1900000000000, evm='0x1111111111111111111111111111111111111111',token='0x2222222222222222222222222222222222222222';
const sol=GMGN_CHAINS.find(c=>c.key==='sol');
function rules(extra={}){return validateRules({...gmgnDefaults,wallets:{bsc:evm,sol:sol.native},...extra});}
function wallet(chain,cash){const c=GMGN_CHAINS.find(c=>c.key===chain);return {id:chain+':'+(chain==='sol'?sol.native:evm),chain,address:chain==='sol'?sol.native:evm,error:'',updatedAt:NOW,assets:[{address:c.native,decimals:c.decimals,symbol:c.symbol,price:'100',usd:String(cash+5),raw:units(String((cash+5)/100),c.decimals).toString()}]};}
function signal(extra={}){return {id:'unipcs:trade1',swapId:'trade1',profile:'unipcs',action:'BUY',network:'56',address:token,outAddress:token,inAddress:GMGN_CHAINS[1].usdc,inNetwork:'56',outNetwork:'56',value:1000,accountTotalAtDetection:10000,accountTotalCapturedAt:NOW,createdAt:new Date(NOW-1000).toISOString(),detectedAt:NOW,symbol:'TEST',...extra};}
test('ratio uses ALL chains: 1000/10000 × (800+200) = 100, not target-chain 80',()=>{
  const p=planBuy(signal(),[wallet('bsc',800),wallet('sol',200)],rules(),NOW,NOW-2000);
  assert.equal(p.usd,'100');assert.equal(p.allCashUsd,'1000');assert.equal(p.body.input_amount,'1000000000000000000');assert.equal(p.chain,'bsc');
});
test('fixed mode, exact base units and cash reserve; limits never silently resize',()=>{
  const p=planBuy(signal(),[wallet('bsc',800)],rules({mode:'fixed',fixedUsd:'20'}),NOW,NOW-2000);
  assert.equal(p.usd,'20');assert.equal(p.body.input_amount,'200000000000000000');
  assert.throws(()=>planBuy(signal(),[wallet('bsc',2000)],rules(),NOW,NOW-2000),/单笔上限/);
  assert.equal(units('0.000000001',9),1n);assert.equal(units('1.2345678912',9),1234567891n);assert.equal(decimal('100000000',8),'1');
  assert.equal(units('9007199254740993.123456789',18),9007199254740993123456789000000000n);
});
test('target-chain shortage does not misroute or auto-bridge; automatically selects other SAME-chain cash',()=>{
  assert.throws(()=>planBuy(signal(),[wallet('bsc',30),wallet('sol',970)],rules(),NOW,NOW-2000),/跨链调资/);
  const w=wallet('bsc',0);w.assets.push({address:GMGN_CHAINS[1].usdt,decimals:18,price:'1',raw:units(1000,18).toString(),usd:'1000',symbol:'USDT'});
  const p=planBuy(signal(),[w],rules({autoConvert:false,currencies:{bsc:'native'},wallets:{bsc:evm}}),NOW,NOW-2000);assert.equal(p.inputSymbol,'USDT');assert.equal(p.body.input_token,GMGN_CHAINS[1].usdt);
});
test('BUY only; transfer, SELL, old, future, stale, wrong-chain, bad denominator all fail closed',()=>{
  const bad=[{action:'SELL'},{action:'TRANSFER_IN'},{isOffPlatform:true},{createdAt:NOW-3000},{createdAt:NOW-70000},{createdAt:NOW+10000},{network:'9999'},{address:'bad'},{accountTotalAtDetection:0},{accountTotalAtDetection:null},{accountTotalCapturedAt:NOW-70000}];
  for(const extra of bad)assert.throws(()=>planBuy(signal(extra),[wallet('bsc',800)],rules(),NOW,NOW-2000));
  const stale=wallet('sol',200);stale.updatedAt=NOW-61000;assert.throws(()=>planBuy(signal(),[wallet('bsc',800),stale],rules(),NOW,NOW-2000),/过期/);
});
test('wallets dedupe only within chain; no arbitrary native-address inference',()=>{
  const ws=parseWallets({wallets:[{chain:'bsc',address:evm},{chain:'bsc',address:evm},{chain:'base',address:evm}]});assert.equal(ws.length,2);
  const unknown=parseWallets({wallets:[{chain:'not-known',address:evm}]})[0];
  assert.equal(unknown.supported,false);assert.match(unknown.error,/not-known/);assert.equal(unknown.chain,'not-known');
  assert.equal(validAddress('sol',sol.native),true);assert.equal(validAddress('sol','1'.repeat(31)),false);
  assert.throws(()=>parseWallets({wallets:[{chain:'bsc',address:'bad'}]}),/地址/);
  assert.throws(()=>parseWallets({}),/wallets/);
});
test('explicit chain aliases/IDs normalize; EVM and genuinely new chains are not guessed',()=>{
  for(const id of [' SOL ','Solana',1399811149])assert.equal(chainOf(id)?.key,'sol');
  for(const id of ['BSC','BNB','bnb-chain','binance-smart-chain',56,'56'])assert.equal(chainOf(id)?.key,'bsc');
  for(const id of ['ETH','Ethereum',1])assert.equal(chainOf(id)?.key,'eth');
  assert.equal(chainOf('Base')?.key,'base');assert.equal(chainOf('Robinhood')?.key,'robinhood');
  for(const id of ['evm','arc','stable','monad','tron',9999,null,{},['bsc']])assert.equal(chainOf(id),undefined);
  const ws=parseWallets({wallets:[{chain:' SOLANA ',address:sol.native},{chain:'sol',address:sol.native},{chain:'BSC',address:evm},{chain:'56',address:evm},{chain:'base',address:evm}]});
  assert.equal(ws.length,3);assert.equal(ws[0].address,sol.native);assert.equal(ws[0].supported,true);
});
test('arc and stable wallets are intentionally ignored',()=>{
  const ws=parseWallets({wallets:[
    {chain:'arc',address:evm},
    {chain:'STABLE',address:evm},
    {chain:'BSC',address:evm},
  ]});
  assert.equal(ws.length,1);assert.equal(ws[0].chain,'bsc');
});
test('unknown chains remain visible and invalidate ALL-chain cash, without hiding known balances',()=>{
  const [unknown]=parseWallets({wallets:[{chain:'newchain',address:evm}]}),ws=[wallet('bsc',800),wallet('sol',200),unknown];
  assert.deepEqual(cashSummary(ws,rules()),{knownCashUsd:'1000',readyWallets:2,totalWallets:3,complete:false,unsupportedChains:['newchain']});
  assert.throws(()=>cashOf(unknown,rules()),/不完整/);
  assert.throws(()=>planBuy(signal(),ws,rules(),NOW,NOW-2000),/不完整/);
  // Neither removing the error text nor attaching a fake price makes an unknown chain usable.
  assert.throws(()=>cashOf({...wallet('bsc',50),chain:'newchain',error:''},rules()),/不完整/);
  assert.throws(()=>cashOf({...wallet('bsc',50),supported:false},rules()),/不完整/);
  assert.equal(cashSummary(ws.slice(0,2),rules()).complete,true);
  assert.equal(cashSummary([unknown],rules()).knownCashUsd,null);
  assert.equal(cashSummary([],rules()).complete,false);
  assert.equal(cashSummary([wallet('bsc',0)],rules()).knownCashUsd,'0');
  const failed={...wallet('bsc',300),id:'bsc:second',error:'余额单位未明确'};
  assert.equal(cashSummary([wallet('bsc',800),failed],rules()).knownCashUsd,'800');
  assert.equal(cashSummary([wallet('bsc',800),failed],rules()).complete,false);
});
test('chain diagnostics only accept bounded chain labels; malformed rows still block the total',()=>{
  assert.equal(chainLabel({token:'never-log-this'}),'链名格式异常');
  for(const value of ['x'.repeat(100),'\nBearer secret','https://example.invalid/?token=secret'])assert.equal(chainLabel(value),'链名格式异常');
  const ws=parseWallets({wallets:[null,{address:evm},{chain:{token:'never-log-this'},address:'untrusted://address'}]});
  assert.equal(ws.length,3);assert.ok(ws.every(w=>w.supported===false));assert.equal(ws[2].address,'');
  assert.ok(!JSON.stringify(ws).includes('never-log-this'));
});
test('live token/info price.price shape, legacy prices, chain aliases and price address validation',()=>{
  // Sanitized public demo response sampled 2026-09-06; no account credentials.
  const address=GMGN_CHAINS[1].usdc;
  const info=parseTokenInfo({address,symbol:'USDC',decimals:18,price:{address,price:'0.99985431'}},'bsc',address);
  assert.equal(info.price,'0.99985431');assert.equal(parseBalance({human_balance:'1',chain:'BSC'},info).usd,'0.99985431');
  assert.equal(parseTokenInfo({address,chain:56,decimals:18,price:'1'},'BSC',address).chain,'bsc');
  assert.equal(parseTokenInfo({token:{address,decimals:18,price_usd:'1'}},'bsc',address).price,'1');
  for(const extra of [{price:{address:evm,price:'1'}},{price:{address,price:null}},{price:[]},{chain:'sol'},{chain:'arc'},{decimals:null},{decimals:''}]){
    assert.throws(()=>parseTokenInfo({address,decimals:18,price:'1',...extra},'bsc',address));
  }
  assert.throws(()=>parseBalance({chain:'base',human_balance:'1'},info),/其他链/);
});
test('ambiguous token balance is NOT guessed; explicit raw/human or verified USD required',()=>{
  const info=parseTokenInfo({address:evm,decimals:18,price:'100'},'bsc',evm);
  assert.equal(parseBalance({raw_balance:'1000000000000000000'},info).usd,'100');
  assert.equal(parseBalance({human_balance:'1'},info).raw,'1000000000000000000');
  assert.equal(parseBalance({balance:'1',usd_value:'100'},info).usd,'100');
  assert.equal(parseBalance({balance:'1',decimal:0},info).usd,'100');
  assert.equal(parseBalance({balances:[{wallet_address:evm,token_address:evm,balance:'1',decimal:0}]},info,evm).usd,'100');
  assert.equal(parseBalance({balances:[{wallet_address:evm,token_address:evm,balance:'0',decimal:0}]},info,evm).usd,'0');
  assert.throws(()=>parseBalance({balances:[]},info,evm),/数组为空/);
  assert.throws(()=>parseBalance({balances:[{wallet_address:evm,token_address:token,balance:'1',decimal:0}]},info,evm),/其他代币或钱包/);
  assert.throws(()=>parseBalance({balances:[{wallet_address:evm,token_address:evm,balance:'1',decimal:0},{wallet_address:evm,token_address:evm,balance:'2',decimal:0}]},info,evm),/多条/);
  assert.throws(()=>parseBalance({balance:'1000000000000000000',usd_value:100},info),/不一致/);
  assert.throws(()=>parseTokenInfo({address:token,decimals:18,price:1},'bsc',evm),/不一致/);
});
test('quote checks exact route, quantity and slippage; only confirmed is success',()=>{
  const b=planBuy(signal(),[wallet('bsc',1000)],rules(),NOW,NOW-2000).body;
  const q={...b,output_amount:'1000',min_output_amount:'990'};assert.equal(validateQuote(q,b).min_output_amount,'990');
  for(const extra of [{input_amount:'2'},{output_token:evm},{slippage:99},{min_output_amount:'0'},{min_output_amount:'1'}])assert.throws(()=>validateQuote({...q,...extra},b));
  assert.equal(orderStatus({order_id:'1',hash:'hash'}),'pending');assert.equal(orderStatus({status:'processed'}),'pending');assert.equal(orderStatus({status:'confirmed'}),'confirmed');assert.equal(orderStatus({state:30,status:'successful'}),'confirmed');assert.equal(orderStatus({state:10,status:'successful'}),'pending');
});
test('official signature canonicalization; RSA PSS SHA256 and Ed25519 verified independently in Node',async()=>{
  const q={timestamp:123,client_id:'id',b:['z','a'],a:'x y'};
  assert.equal(signatureMessage('/v1/trade/swap',q,'{}'),'/v1/trade/swap:a=x%20y&b=a&b=z&client_id=id&timestamp=123:{}:123');
  for(const algorithm of ['rsa','ed25519']){
    const pair=generateKeyPairSync(algorithm,algorithm==='rsa'?{modulusLength:2048}:{}),pem=pair.privateKey.export({format:'pem',type:'pkcs8'});
    const key=await importSigningKey(pem,webcrypto.subtle),sig=await signMessage(key,'test message',webcrypto.subtle);
    assert.equal(verify(algorithm==='rsa'?'sha256':null,Buffer.from('test message'),algorithm==='rsa'?{key:pair.publicKey,padding:constants.RSA_PKCS1_PSS_PADDING,saltLength:32}:pair.publicKey,Buffer.from(sig,'base64')),true);
  }
});
const pair=generateKeyPairSync('ed25519'),pem=pair.privateKey.export({format:'pem',type:'pkcs8'});
test('API uses fresh signatures, fixed origin, minimal headers; HTTP200 submit is not success',async()=>{
  const key=await importSigningKey(pem),requests=[],logs=[];
  const api=new GmgnApi({credentials:async()=>({apiKey:'TEST-SECRET-KEY',key}),now:()=>NOW,log:(...a)=>logs.push(a),fetcher:async(url,opts)=>{requests.push({url,opts});return new Response(JSON.stringify({code:0,data:{order_id:'abc',status:'pending'}}));}});
  for(let i=0;i<2;i++)await api.request('/v1/trade/swap',{body:{chain:'bsc',input_amount:'123',output_token:token}});
  assert.notEqual(requests[0].url,requests[1].url);
  const {url,opts}=requests[0],u=new URL(url);assert.equal(u.origin,'https://openapi.gmgn.ai');assert.equal(opts.headers['X-APIKEY'],'TEST-SECRET-KEY');assert.equal(opts.credentials,'omit');assert.equal(opts.redirect,'error');
  assert.equal(verify(null,Buffer.from(signatureMessage(u.pathname,Object.fromEntries(u.searchParams),opts.body)),pair.publicKey,Buffer.from(opts.headers['X-Signature'],'base64')),true);
  assert.ok(!JSON.stringify(logs).includes('TEST-SECRET-KEY'));
  await assert.rejects(()=>api.request('/v1/withdraw'),/不允许/);
});
test('ambiguous POST is never retried; 429 imposes cooldown before another request',async()=>{
  let calls=0;const key=await importSigningKey(pem);
  const api=new GmgnApi({credentials:async()=>({apiKey:'secret',key}),now:()=>NOW,fetcher:async()=>{calls++;throw Error('secret echoed');}});
  await assert.rejects(()=>api.request('/v1/trade/swap',{body:{}}),e=>e.unknown===true&&!e.message.includes('secret'));assert.equal(calls,1);
  const limited=new GmgnApi({credentials:async()=>({apiKey:'secret'}),now:()=>NOW,fetcher:async()=>{calls++;return new Response(JSON.stringify({code:429,reset_at:NOW/1000+60}),{status:429});}});
  await assert.rejects(()=>limited.request('/v1/user/info'));const count=calls;await assert.rejects(()=>limited.request('/v1/user/info'),/冷却/);assert.equal(calls,count);
});
async function engineHarness({outcome='pending',persistFails=false,stopAtQuote=false}={}){
  const storage={},sessions={},requests=[],sounds=[],logs=[];let now=NOW;
  const engine=new CopyEngine({persist:async v=>{if(persistFails&&v.orders.some(o=>o.status==='submitting'))throw Error('disk unavailable');storage.gmgn=structuredClone(v);},session:{get:async()=>sessions,set:async v=>Object.assign(sessions,v),remove:async key=>delete sessions[key]},log:(...a)=>logs.push(a),sound:id=>sounds.push(id),canTrade:()=>true,now:()=>now});
  await engine.load();engine.apiKey='test';engine.key=await importSigningKey(pem);engine.rules=rules();engine.wallets=[wallet('bsc',1000)];engine.lastRefresh=NOW;
  engine.refresh=async()=>{engine.wallets.forEach(w=>w.updatedAt=now);return engine.wallets;};
  engine.api.request=async(path,{query,body,authorize}={})=>{
    requests.push(path);
    if(path.endsWith('/quote')){if(stopAtQuote)engine.stop('user stopped');return {...query,output_amount:'1000',min_output_amount:'990'};}
    if(path.endsWith('/swap')){assert.equal(storage.gmgn.orders.at(-1).status,'submitting');if(!authorize())throw Error('stopped');if(outcome==='timeout'){const e=Error('timeout');e.unknown=true;throw e;}return {order_id:'order1',status:outcome};}
    if(path.endsWith('/query_order'))return {order_id:'order1',status:'confirmed',hash:'0xconfirmed'};
    throw Error('unexpected route');
  };
  await engine.arm();now+=2000;
  const s=signal({createdAt:now,detectedAt:now,accountTotalCapturedAt:now});
  return {engine,s,storage,requests,sounds,logs,advance:ms=>now+=ms};
}
test('new buy is durable before POST; dedup, query success once, sound only after confirmation',async()=>{
  const h=await engineHarness();h.engine.enqueue(h.s);h.engine.enqueue(h.s);await h.engine.queue;
  assert.equal(h.requests.filter(p=>p.endsWith('/swap')).length,1);assert.deepEqual(h.sounds,[]);assert.equal(h.engine.orders[0].status,'pending');
  h.advance(6000);await h.engine.tickImpl();assert.equal(h.engine.orders[0].status,'confirmed');assert.equal(h.sounds.length,1);
  h.advance(6000);await h.engine.tickImpl();assert.equal(h.sounds.length,1);
  assert.ok(!JSON.stringify(h.engine.snapshot()).includes('test'));assert.ok(!JSON.stringify(h.storage).includes('BEGIN PRIVATE KEY'));
});
test('POST timeout locks future orders; stop and restart never replay or auto-arm',async()=>{
  const h=await engineHarness({outcome:'timeout'});h.engine.enqueue(h.s);await h.engine.queue;
  assert.equal(h.engine.orders[0].status,'unknown');assert.equal(h.engine.armed,false);assert.equal(h.sounds.length,0);
  await assert.rejects(()=>h.engine.arm(),/未确认/);
  await h.engine.load(h.storage.gmgn);h.engine.enqueue(h.s);await h.engine.queue;assert.equal(h.requests.filter(p=>p.endsWith('/swap')).length,1);
});
test('failed durable write or stop while getting quote prevent actual POST',async()=>{
  for(const opts of [{persistFails:true},{stopAtQuote:true}]){const h=await engineHarness(opts);h.engine.enqueue(h.s);await h.engine.queue;assert.equal(h.requests.filter(p=>p.endsWith('/swap')).length,0);assert.equal(h.sounds.length,0);}
});
test('FOMO sell and transfer do not start a GMGN request',async()=>{
  const h=await engineHarness();h.engine.enqueue({...h.s,action:'SELL'});h.engine.enqueue({...h.s,action:'TRANSFER_IN'});await h.engine.queue;assert.equal(h.requests.length,0);
});
test('daily budget blocks after confirmed spend and preserves original order ledger',async()=>{
  const h=await engineHarness({outcome:'confirmed'});h.engine.rules.dailyBudgetUsd='100';
  h.engine.enqueue(h.s);await h.engine.queue;assert.equal(h.engine.orders[0].status,'confirmed');
  h.advance(61000);const newer={...h.s,id:'new2',swapId:'new2',createdAt:NOW+64000,detectedAt:NOW+64000,accountTotalCapturedAt:NOW+64000};
  h.engine.enqueue(newer);await h.engine.queue;assert.equal(h.engine.orders.at(-1).status,'skipped');assert.match(h.engine.orders.at(-1).reason,/预算/);assert.equal(h.requests.filter(p=>p.endsWith('/swap')).length,1);
});
test('stale pre-debit balance after confirmation is not spent again',async()=>{
  const h=await engineHarness({outcome:'confirmed'});h.engine.enqueue(h.s);await h.engine.queue;
  h.advance(2000);h.engine.enqueue({...h.s,id:'new2',swapId:'new2',createdAt:NOW+4000,detectedAt:NOW+4000,accountTotalCapturedAt:NOW+4000});await h.engine.queue;
  assert.equal(h.engine.orders.at(-1).status,'skipped');assert.match(h.engine.orders.at(-1).reason,/资金扣减/);assert.equal(h.requests.filter(p=>p.endsWith('/swap')).length,1);
});
test('chain-shortage records expected amount as funding-required, with NO quote or POST',async()=>{
  const h=await engineHarness();h.engine.wallets=[wallet('bsc',30),wallet('sol',970)];h.engine.enqueue(h.s);await h.engine.queue;
  assert.equal(h.engine.orders[0].status,'funding_required');assert.equal(h.engine.orders[0].usd,'100');assert.equal(h.requests.length,0);
});

function balanceHarness(rows,{failList=false,malformed=false,wrongNative=false,mismatchedNative=false,nativeInfoDecimals={},nativeBalances={},nestedNativeInfo=false,rpcSolLamports=null}={}){
  const requests=[],logs=[];
  const fetcher=rpcSolLamports===null?undefined:async(url)=>{
    assert.equal(url,'https://api.mainnet-beta.solana.com');
    return new Response(JSON.stringify({jsonrpc:'2.0',id:1,result:{value:rpcSolLamports}}));
  };
  const engine=new CopyEngine({persist:async()=>{},session:{get:async()=>({})},now:()=>NOW,canTrade:()=>true,log:(...a)=>logs.push(a),fetcher});
  engine.apiKey='not-logged-test-key';engine.key={};engine.rules=rules();engine.armed=true;
  engine.api.request=async(path,{query,body}={})=>{
    requests.push({path,query,body});assert.equal(body,undefined,'balance refresh is read-only');
    if(path==='/v1/user/info'){if(failList)throw Error('模拟列表请求失败');return {wallets:rows};}
    const c=chainOf(query.chain);assert.ok(c);assert.equal(query.chain,c.key,'API uses canonical chain slug');
    if(path==='/v1/token/info'){
      const native=query.address===c.native||query.address===c.nativePrice;
      const symbol=native?(wrongNative&&c.key==='bsc'?'ETH':c.symbol):query.address===c.usdc?(c.usdcSymbol||'USDC'):'USDT';
      const info={chain:c.key,address:query.address,decimals:native&&nativeInfoDecimals[c.key]!==undefined?nativeInfoDecimals[c.key]:c.decimals,symbol,price:{address:query.address,price:native?'100':'1'}};
      return nestedNativeInfo&&native?{token:info}:info;
    }
    if(path==='/v1/user/wallet_token_balance'){
      const native=query.token_address===c.native;
      const balance=native&&nativeBalances[c.key]!==undefined?nativeBalances[c.key]:'1';
      const tokenAddress=mismatchedNative&&native&&c.key==='sol'?'11111111111111111111111111111111':query.token_address;
      return {balances:[{chain:c.key.toUpperCase(),wallet_address:query.wallet_address,token_address:tokenAddress,...(malformed?{decimal:0}:{balance,decimal:0})}]};
    }
    throw Error('Unexpected non-balance request');
  };
  return {engine,requests,logs};
}
test('balance refresh continues past unknown chains, logs names, preserves partial sums and stops trading',async()=>{
  const h=balanceHarness([{chain:'newchain',address:evm},{chain:'BSC',address:evm},{chain:'Solana',address:sol.native}]);
  await h.engine.refresh();
  assert.equal(h.engine.wallets.length,3);assert.equal(h.engine.wallets[1].assets.length,3);assert.equal(h.engine.wallets[2].assets.length,3);
  assert.equal(cashSummary(h.engine.wallets,rules()).knownCashUsd,'194');
  assert.equal(h.engine.lastRefresh,NOW);assert.equal(h.engine.armed,false);assert.match(h.engine.error,/newchain.*2\/3/);
  await assert.rejects(()=>h.engine.arm(),/完整的全链/);
  assert.ok(h.requests.every(r=>!r.query||['bsc','sol'].includes(r.query.chain)));
  assert.ok(h.requests.every(r=>!r.path.includes('/trade/')));
  assert.ok(h.logs.some(row=>row[1]==='GMGN 钱包链'&&row[2].includes('newchain × 1')&&row[2].includes('Solana × 1')));
  assert.ok(!JSON.stringify(h.logs).includes('not-logged-test-key'));
  h.engine.enqueue(signal());await h.engine.queue;assert.equal(h.engine.orders.length,0);
});
test('alias-only wallets refresh completely; unknown-only wallets make no balance queries',async()=>{
  const good=balanceHarness([{chain:'BSC',address:evm},{chain:'56',address:evm},{chain:'Solana',address:sol.native}]);
  await good.engine.refresh();assert.equal(good.engine.error,'');assert.equal(good.engine.wallets.length,2);assert.equal(cashSummary(good.engine.wallets,rules()).complete,true);
  assert.equal(good.engine.armed,true);
  const unknown=balanceHarness([{chain:'newchain',address:evm},{chain:'testnet',address:evm}]);
  await unknown.engine.refresh();assert.equal(unknown.requests.length,1);assert.equal(unknown.engine.armed,false);assert.match(unknown.engine.error,/newchain、testnet/);
});
test('balance parse errors remain conservative; a list failure clears stale usable balances',async()=>{
  const malformed=balanceHarness([{chain:'BSC',address:evm}],{malformed:true});
  await malformed.engine.refresh();assert.equal(malformed.engine.armed,false);assert.equal(malformed.engine.wallets[0].assets.length,0);assert.match(malformed.engine.wallets[0].error,/缺少 balance/);
  const failed=balanceHarness([],{failList:true});failed.engine.wallets=[wallet('bsc',1000)];failed.engine.lastRefresh=NOW;
  await assert.rejects(()=>failed.engine.refresh(),/模拟列表请求失败/);
  assert.deepEqual(failed.engine.wallets,[]);assert.equal(failed.engine.lastRefresh,0);assert.equal(failed.engine.armed,false);
  assert.equal(cashSummary(failed.engine.wallets,rules()).knownCashUsd,null);
});
test('a native price from the wrong chain is rejected instead of inflating cash',async()=>{
  const wrong=balanceHarness([{chain:'BSC',address:evm}],{wrongNative:true});
  await wrong.engine.refresh();
  assert.equal(wrong.engine.wallets[0].assets.length,0);assert.match(wrong.engine.wallets[0].error,/原生资产报价返回/);
  assert.equal(cashSummary(wrong.engine.wallets,rules()).knownCashUsd,null);assert.equal(wrong.engine.armed,false);
});
test('Robinhood uses USDG and BSC native balance uses WBNB only for price metadata',async()=>{
  const robinhood=GMGN_CHAINS.find(c=>c.key==='robinhood');
  const rhInfo=parseTokenInfo({address:robinhood.usdc,symbol:'USDG',decimals:6,price:'1'},'robinhood',robinhood.usdc);
  assert.equal(parseBalance({balances:[{wallet_address:evm,token_address:robinhood.usdc,balance:'12.5',decimal:0}]},rhInfo,evm).usd,'12.5');

  const h=balanceHarness([{chain:'BSC',address:evm}]);
  await h.engine.refresh();
  const bsc=GMGN_CHAINS.find(c=>c.key==='bsc');
  assert.equal(h.engine.wallets[0].error,'');
  assert.equal(h.engine.wallets[0].assets[0].address,bsc.native);
  assert.equal(h.engine.wallets[0].assets[0].symbol,'BNB');
  assert.ok(h.requests.some(r=>r.path==='/v1/token/info'&&r.query.address===bsc.nativePrice));
  assert.ok(h.requests.some(r=>r.path==='/v1/user/wallet_token_balance'&&r.query.token_address===bsc.native));
});
test('native SOL precision remains 9 when GMGN metadata reports zero decimals',async()=>{
  const h=balanceHarness([{chain:'SOL',address:sol.native}],{nativeInfoDecimals:{sol:0},nativeBalances:{sol:'0.001978999'}});
  await h.engine.refresh();
  const asset=h.engine.wallets[0].assets[0];
  assert.equal(h.engine.wallets[0].error,'');assert.equal(asset.decimals,9);assert.equal(asset.raw,'1978999');assert.equal(decimal(asset.raw,asset.decimals),'0.001978999');
});
test('nested native SOL metadata override keeps a dust balance instead of truncating it',async()=>{
  const h=balanceHarness([{chain:'SOL',address:sol.native}],{nativeBalances:{sol:'0.001978999'},nestedNativeInfo:true});
  await h.engine.refresh();
  const asset=h.engine.wallets[0].assets[0];
  assert.equal(h.engine.wallets[0].error,'');assert.equal(asset.decimals,9);assert.equal(asset.raw,'1978999');assert.equal(asset.usd,'0.1978999');
});
test('native SOL uses the /v1/user/info balance row instead of querying SOL as a token',async()=>{
  const h=balanceHarness([{chain:'SOL',address:sol.native,balances:[{chain:'SOL',wallet_address:sol.native,token_address:sol.native,balance:'0.001978999',decimal:0}]}]);
  await h.engine.refresh();
  const asset=h.engine.wallets[0].assets[0];
  assert.equal(h.engine.wallets[0].error,'');assert.equal(asset.raw,'1978999');assert.equal(asset.usd,'0.1978999');
  assert.equal(asset.source,'/v1/user/info wallets[].balances');
  assert.equal(h.requests.some(r=>r.path==='/v1/user/wallet_token_balance'&&r.query.token_address===sol.native),false);
});
test('native SOL wallet-level balance fields are used when balances is absent',async()=>{
  const h=balanceHarness([{chain:'SOL',address:sol.native,native_balance:'1978999'}]);
  await h.engine.refresh();
  const asset=h.engine.wallets[0].assets[0];
  assert.equal(h.engine.wallets[0].error,'');assert.equal(asset.raw,'1978999');assert.equal(asset.source,'/v1/user/info wallets[].balances');
  assert.equal(h.requests.some(r=>r.path==='/v1/user/wallet_token_balance'&&r.query.token_address===sol.native),false);
});
test('live GMGN native SOL identity is distinct from WSOL used for pricing',async()=>{
  const h=balanceHarness([{chain:'sol',address:'DH9BNMyHwKE6ni8CM6Hy27Q3rot7EqDVuZKmoq8FrDw1',balances:[{symbol:'SOL',token_address:'So11111111111111111111111111111111111111111',balance:'0.001978999',usd_value:''}]}]);
  await h.engine.refresh();
  const w=h.engine.wallets[0];
  assert.equal(w.error,'');
  assert.equal(w.assets[0].address,'So11111111111111111111111111111111111111111');
  assert.equal(w.assets[0].raw,'1978999');
  assert.equal(w.assets[0].source,'/v1/user/info wallets[].balances');
  assert.ok(h.requests.some(r=>r.path==='/v1/token/info'&&r.query.address==='So11111111111111111111111111111111111111112'));
});
test('native SOL zero placeholder is verified with read-only Solana RPC',async()=>{
  const h=balanceHarness([{chain:'SOL',address:sol.native}],{nativeBalances:{sol:'0'},rpcSolLamports:'1978999'});
  await h.engine.refresh();
  const asset=h.engine.wallets[0].assets[0];
  assert.equal(h.engine.wallets[0].error,'');assert.equal(asset.raw,'1978999');assert.equal(asset.source,'/solana getBalance');
});
test('native SOL token mismatch falls back to read-only Solana RPC',async()=>{
  const h=balanceHarness([{chain:'SOL',address:sol.native}],{mismatchedNative:true,rpcSolLamports:'1978999'});
  await h.engine.refresh();
  const asset=h.engine.wallets[0].assets[0];
  assert.equal(h.engine.wallets[0].error,'');assert.equal(asset.raw,'1978999');assert.equal(asset.source,'/solana getBalance');
});
test('native balance aliases support lamports without treating them as human SOL',()=>{
  const info=parseTokenInfo({address:sol.native,symbol:'SOL',decimals:9,price:'100'},'sol',sol.native);
  const asset=parseReportedBalance({chain:'sol',walletAddress:sol.native,tokenAddress:sol.native,native_balance:'1978999'},info,sol.native);
  assert.equal(asset.raw,'1978999');assert.equal(asset.usd,'0.1978999');
});
test('native_balance precision applies to SOL and every supported EVM chain',()=>{
  for(const c of GMGN_CHAINS){
    const address=c.key==='sol'?sol.native:evm,raw=c.key==='sol'?'1978999.0':'1000000000000000000.0';
    const info=parseTokenInfo({address:c.native,symbol:c.symbol,decimals:c.decimals,price:'1'},c.key,c.native);
    const asset=parseReportedBalance({chain:c.key,wallet_address:address,token_address:c.native,native_balance:raw},info,address);
    assert.equal(asset.raw,c.key==='sol'?'1978999':'1000000000000000000');
    assert.equal(decimal(asset.raw,asset.decimals),c.key==='sol'?'0.001978999':'1');
  }
});
test('explicit native_balance wins over a zero wrapped-native balance row',()=>{
  const info=parseTokenInfo({address:sol.native,symbol:'SOL',decimals:9,price:'100'},'sol',sol.native);
  const row=findReportedBalance([{chain:'sol',wallet_address:sol.native,token_address:sol.native,balance:'0'},{chain:'sol',wallet_address:sol.native,native_balance:'1978999'}],info,sol.native,'SOL');
  assert.equal(row.native_balance,'1978999');
});
test('positive native raw balance wins over a zero generic balance placeholder',()=>{
  const info=parseTokenInfo({address:sol.native,symbol:'SOL',decimals:9,price:'100'},'sol',sol.native);
  const asset=parseReportedBalance({chain:'sol',wallet_address:sol.native,token_address:sol.native,balance:'0',native_balance:'1978999'},info,sol.native);
  assert.equal(asset.raw,'1978999');assert.equal(asset.usd,'0.1978999');
});
test('positive native raw balance wins even when an earlier raw alias is zero',()=>{
  const info=parseTokenInfo({address:sol.native,symbol:'SOL',decimals:9,price:'100'},'sol',sol.native);
  const asset=parseReportedBalance({chain:'sol',wallet_address:sol.native,token_address:sol.native,raw_balance:'0',native_balance:'1978999'},info,sol.native);
  assert.equal(asset.raw,'1978999');assert.equal(asset.usd,'0.1978999');
});
test('user/info prefers human balance and ignores formatted USD or zero raw aliases',()=>{
  const info=parseTokenInfo({address:sol.native,symbol:'SOL',decimals:9,price:'100'},'sol',sol.native);
  const asset=parseReportedBalance({chain:'sol',walletAddress:sol.native,tokenAddress:sol.native,balance:'0.001978999',native_balance:'0',usd_value:'$0.20',value_usd:'0.20'},info,sol.native);
  assert.equal(asset.raw,'1978999');assert.equal(asset.usd,'0.1978999');
});
test('user/info falls back from invalid raw field to a human native amount',()=>{
  const info=parseTokenInfo({address:'0x0000000000000000000000000000000000000000',symbol:'ETH',decimals:18,price:'2000'},'base','0x0000000000000000000000000000000000000000');
  const asset=parseReportedBalance({chain:'base',walletAddress:evm,tokenAddress:'0x0000000000000000000000000000000000000000',native_balance:'0.000001',usd_value:'$0.00'},info,evm);
  assert.equal(asset.raw,'1000000000000');assert.equal(asset.usd,'0.002');
});
