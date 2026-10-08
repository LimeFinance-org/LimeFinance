import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
const core=await import('data:text/javascript;base64,'+Buffer.from(fs.readFileSync(new URL('../core.js',import.meta.url),'utf8')).toString('base64'));
test('handles validate host and reject markup',()=>{assert.equal(core.handleOf('https://fomo.family/profile/unipcs'),'unipcs');assert.equal(core.handleOf('@baby'),'baby');assert.throws(()=>core.handleOf('https://evil.example/profile/foo'));assert.throws(()=>core.handleOf('<script>'));});
test('ratios never invent denominator',()=>{assert.equal(core.ratio(1000,10000),10);assert.equal(core.ratio(0,10000),0);assert.equal(core.ratio(1,0),null);assert.equal(core.ratio(null,1000),null);});
test('Telegram chain filters default to all supported icons and normalize SOL aliases',()=>{
  assert.deepEqual(core.normalizeTelegramChains(undefined),['4663','56','1399811149','8453','1']);
  assert.deepEqual(core.normalizeTelegramChains(['101','56','56','unknown']),['1399811149','56']);
  assert.equal(core.telegramChainOf(101),'1399811149');
  assert.equal(core.telegramChainOf(999999),null);
});
test('parse balances equity and missing values',()=>{const row={balance:{shiftedBalance:5,tokenAddress:'a'},tokenFilterResult:{priceUSD:'200',token:{networkId:56,symbol:'X'}},valuation:{includeInEquity:true}};const result=core.parseBalances({balances:[row],nativeEvmBalances:[{valueUsd:50}]});assert.equal(result.total,1000);assert.equal(result.positions[0].value,1000);assert.equal(core.parseBalances({balances:[{...row,valuation:{}}]}).total,null);assert.throws(()=>core.parseBalances({}));});
test('filter inclusive threshold and retain unknown',()=>{const rows=[999,1000,1001,null].map(value=>({value}));assert.equal(core.filterPositions(rows,true,1000).length,3);assert.equal(core.filterPositions(rows,false,1000).length,4);});
test('new signals dedupe and reject pre-start history',()=>{const swaps=[{id:'old',createdAt:'2026-01-01'},{id:'seen',createdAt:'2026-01-03'},{id:'new',createdAt:'2026-01-03'}];assert.deepEqual(core.newSwaps(swaps,new Set(['seen']),Date.parse('2026-01-02')).map(s=>s.id),['new']);});
test('do not misclassify ambiguous swaps',()=>{const base={id:'1',inTradeId:'a',outTradeId:'b',inHumanAmount:100,humanUsdAmountIn:100};assert.equal(core.swapSignal(base,'u',{}).action,'SWAP');assert.equal(core.swapSignal({...base,inTradeId:null},'u',{}).action,'BUY');assert.equal(core.swapSignal({...base,outTradeId:null},'u',{}).action,'SELL');});
test('logs redact credential keys',()=>{const preview=core.safePreview({Authorization:'secret',cookie:'private',refresh_token:'private',tokenAddress:'0xabc'});assert.ok(!preview.includes('secret'));assert.ok(!preview.includes('private'));assert.ok(preview.includes('0xabc'));});

test('tiny prices and quantities retain nonzero precision',()=>{
  assert.equal(core.formatPrice(0.000123),'$0.000123');
  assert.equal(core.formatPrice(0.0049),'$0.0049');
  assert.equal(core.formatPrice(0.0153),'$0.0153');
  assert.equal(core.formatPrice(1.23e-12),'$1.23e-12');
  assert.equal(core.formatPrice(0),'$0');
  assert.equal(core.formatPrice(null),'未知');
  assert.equal(core.formatPrice(Infinity),'未知');
  assert.equal(core.formatQuantity(1.23e-7),'0.000000123');
  assert.equal(core.formatQuantity(1e-12),'1e-12');
});

test('small nonzero amounts and ratios are not displayed as zero',()=>{
  assert.equal(core.formatMoney(0.0000123),'<$0.01');
  assert.equal(core.formatMoney(123),'$123');
  assert.equal(core.formatMoney(0),'$0');
  assert.equal(core.formatPercent(0.00001),'<0.01%');
  assert.equal(core.formatPercent(10),'10.00%');
  assert.equal(core.formatPercent(0),'0.00%');
});

test('Retry-After supports seconds and HTTP dates without shortening a long server delay',()=>{
  const now=Date.parse('2026-09-06T00:00:00Z');
  assert.equal(core.retryAfterMs('900',now),900000);
  assert.equal(core.retryAfterMs(new Date(now+3600000).toUTCString(),now),3600000);
  assert.equal(core.retryAfterMs('0',now),30000);
  assert.equal(core.retryAfterMs(null,now),30000);
  assert.equal(core.retryAfterMs('invalid',now),30000);
});

test('JWT without a finite expiry is unavailable',()=>{
  const jwt=data=>'Bearer x.'+Buffer.from(JSON.stringify(data)).toString('base64url')+'.test';
  assert.equal(core.tokenExpiry(jwt({})),0);
  assert.equal(core.tokenExpiry(jwt({exp:'not-a-date'})),0);
  assert.equal(core.tokenExpiry(jwt({exp:1788652800})),1788652800000);
});

test('closed trade metadata fills name and price without requiring a current holding',()=>{
  const trade={id:'closed-trade',tokenAddress:'asset',networkId:4663,closedAt:'2026-09-06',humanTokenAmount:0,tokenMetadata:{symbol:'GLD',networkId:4663,currentPrice:410}};
  const metadata=core.metadataFromTrade(trade,1000);
  const account={positions:[],total:10000,tradeMetadata:{'closed-trade':metadata}};
  const swap={id:'sale',inTradeId:trade.id,inTokenAddress:'asset',inNetworkId:4663,inHumanAmount:2,humanUsdAmountOut:800};
  const signal=core.swapSignal(swap,'user',account);
  assert.equal(signal.symbol,'GLD');assert.equal(signal.price,410);assert.equal(signal.priceAt,1000);
  assert.equal(signal.chain,'Robinhood');assert.equal(signal.ratio,8);assert.equal(signal.executionPrice,400);
  assert.equal(core.swapSignal(swap,'user',{...account,tradeMetadata:{}}).price,null);
});

test('metadata never crosses token or network boundaries; Solana case is preserved',()=>{
  const account={positions:[],tradeMetadata:{x:{address:'Abc',network:'1399811149',symbol:'WRONG',price:1}}};
  assert.equal(core.swapSignal({id:'1',inTradeId:'x',inTokenAddress:'abc',inNetworkId:1399811149},'u',account).symbol,'未知代币');
  assert.equal(core.swapSignal({id:'1',inTradeId:'x',inTokenAddress:'Abc',inNetworkId:56},'u',account).symbol,'未知代币');
  const address='0x'+'Ab'.repeat(20);
  assert.equal(core.sameAsset({address,network:56},'56',address.toLowerCase()),true);
  assert.equal(core.metadataFromTrade({id:'x',tokenAddress:address,networkId:56,tokenMetadata:{symbol:'BAD',networkId:1}}),null);
});

test('most recently captured valid quote wins, without replacing price with execution average',()=>{
  const account={updatedAt:2000,positions:[{address:'a',network:'56',symbol:'X',price:3}],tradeMetadata:{t:{address:'a',network:'56',symbol:'X',price:2,updatedAt:1000}}};
  const s={id:'s',outTradeId:'t',outTokenAddress:'a',outNetworkId:56,outHumanAmount:10,humanUsdAmountIn:10};
  assert.equal(core.swapSignal(s,'u',account).price,3);
  account.updatedAt=500;assert.equal(core.swapSignal(s,'u',account).price,2);
  account.positions=[];account.tradeMetadata={};
  assert.equal(core.swapSignal(s,'u',account).price,null);assert.equal(core.swapSignal(s,'u',account).executionPrice,1);
});

test('credential strings echoed inside messages are redacted',()=>{
  const text=core.safePreview({message:'failed Bearer eyJhbGciOiJ4In0.eyJleHAiOjF9.signature and 123456:abcdefghijklmnopqrstuvwxyz1234567890'});
  assert.ok(!text.includes('eyJhb'));assert.ok(!text.includes('abcdefghijklmnopqrstuvwxyz'));
});

test('token destinations use chain-specific routes and preserve address case',()=>{
  const bsc='0xf49725118cb0707b8706ffffe895f3ab16da7777';
  assert.deepEqual(core.tokenLinks(56,bsc),{fomo:'https://fomo.family/tokens/bnb/'+bsc,binance:'https://web3.binance.com/zh-CN/token/bsc/'+bsc,gmgn:'https://gmgn.ai/bsc/token/'+bsc,debot:'https://debot.ai/token/bsc/'+bsc});
  const sol='EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v';
  assert.equal(core.tokenLinks(1399811149,sol).gmgn,'https://gmgn.ai/sol/token/'+sol);
  assert.equal(core.tokenLinks(1399811149,sol).binance,'https://web3.binance.com/zh-CN/token/sol/'+sol);
  assert.equal(core.tokenLinks(1399811149,sol).debot,'https://debot.ai/token/solana/'+sol);
  assert.equal(core.tokenLinks(8453,bsc).fomo,'https://fomo.family/tokens/base/'+bsc);
  assert.equal(core.tokenLinks(8453,bsc).gmgn,'https://gmgn.ai/base/token/'+bsc);
  assert.equal(core.tokenLinks(8453,bsc).debot,'https://debot.ai/token/base/'+bsc);
  assert.equal(core.tokenLinks(1,bsc).debot,'https://debot.ai/token/eth/'+bsc);
  assert.deepEqual(core.tokenLinks(4663,bsc),{fomo:'https://fomo.family/tokens/robinhood/'+bsc,binance:'https://web3.binance.com/zh-CN/token/robinhood/'+bsc,gmgn:'https://gmgn.ai/robinhood/token/'+bsc,debot:'https://debot.ai/token/robinhood/'+bsc});
});

test('unknown or hostile routes cannot generate navigation URLs',()=>{
  const empty={fomo:null,binance:null,gmgn:null,debot:null};
  for(const network of [undefined,'__proto__','constructor','toString',999999])assert.deepEqual(core.tokenLinks(network,'asset'),empty);
  for(const address of ['',null,'javascript:alert(1)','https://evil.example','../asset','abc?auth=secret','abc#bad','abc\n','a'.repeat(161)])assert.deepEqual(core.tokenLinks(56,address),empty);
});

test('avatars only accept credential-free HTTPS image URLs',()=>{
  assert.equal(core.safeImageUrl('https://images.example/avatar.png'),'https://images.example/avatar.png');
  for(const url of [null,'javascript:alert(1)','data:image/svg+xml,abc','http://images.example/a','https://user:password@images.example/a'])assert.equal(core.safeImageUrl(url),'');
});

test('position and trade avatars propagate to both buy and sell signals',()=>{
  const image='https://images.example/token.png';
  const account=core.parseBalances({balances:[{balance:{shiftedBalance:2,tokenAddress:'asset'},tokenFilterResult:{priceUSD:5,token:{networkId:56,symbol:'TEST',info:{imageSmallUrl:image}}},valuation:{includeInEquity:true}}]});
  assert.equal(account.positions[0].imageUrl,image);
  assert.equal(core.swapSignal({id:'buy',outTradeId:'t',outTokenAddress:'asset',outNetworkId:56},'unipcs',account).imageUrl,image);
  const metadata=core.metadataFromTrade({id:'t',networkId:56,tokenAddress:'asset',tokenMetadata:{symbol:'TEST',imageLargeUrl:image}});
  assert.equal(core.swapSignal({id:'sell',inTradeId:'t',inTokenAddress:'asset',inNetworkId:56},'unipcs',{tradeMetadata:{t:metadata}}).imageUrl,image);
});

test('session light is green only for a current credential without a known error',()=>{
  const auth={available:true,capturedAt:100,expiresAt:2000};
  assert.equal(core.sessionStatus(auth,true,1000).kind,'ready');
  assert.equal(core.sessionStatus(auth,true,2000).kind,'error');
  assert.match(core.sessionStatus(auth,true,2000).label,/已过期/);
  assert.equal(core.sessionStatus({...auth,error:'HTTP 403'},true,1000).kind,'error');
  assert.equal(core.sessionStatus(auth,false,1000).kind,'waiting');
  assert.equal(core.sessionStatus({available:false,expiresAt:0},true,1000).kind,'waiting');
  assert.equal(core.sessionStatus({available:false,expiresAt:2000},true,1000).kind,'waiting');
});

test('current balances include otherEquity, never confuse PnL with account assets',()=>{
  const row={balance:{shiftedBalance:10,tokenAddress:'asset'},tokenFilterResult:{priceUSD:100,token:{symbol:'TEST',networkId:56}},valuation:{includeInEquity:true}};
  const result=core.parseBalances({balances:[row],nativeEvmBalances:[],otherEquity:250,otherPnl:99000,otherPnlV2:88000,livePerpPnl:77000});
  assert.equal(result.total,1250);assert.deepEqual(result.equityBreakdown,{holdings:1000,other:250});assert.deepEqual(result.valuationIssues,[]);
  assert.equal(core.parseBalances({balances:[row],otherEquity:0}).total,1000);
  assert.equal(core.parseBalances({balances:[row],otherEquity:-10}).total,990);
  assert.equal(core.parseBalances({balances:[row],otherEquity:null}).total,1000);
  const bad=core.parseBalances({balances:[row],otherEquity:'invalid'});assert.equal(bad.total,null);assert.match(bad.valuationIssues.join(' '),/otherEquity/);
});

test('incomplete valuations explain why total is unknown rather than manufacturing zero',()=>{
  const result=core.parseBalances({balances:[{balance:{shiftedBalance:2},tokenFilterResult:{token:{symbol:'NOQUOTE',networkId:56}},valuation:{includeInEquity:true}}]});
  assert.equal(result.total,null);assert.equal(result.complete,false);assert.match(result.valuationIssues[0],/NOQUOTE.*价格/);
});

test('holding count excludes zero balances and non-equity rows, without applying the UI value filter',()=>{
  assert.equal(core.holdingCount([{quantity:1,include:true,value:1},{quantity:10,include:true,value:10000},{quantity:0,include:true},{quantity:9,include:false},{quantity:null}]),2);
  assert.equal(core.holdingCount(undefined),null);assert.equal(core.holdingCount([]),0);
});

test('image URLs retain small/large/thumb fallbacks without unsafe schemes or duplicates',()=>{
  assert.deepEqual(core.imageCandidates(['https://images.example/small.png','https://images.example/large.png'],'https://images.example/small.png','javascript:bad'),['https://images.example/small.png','https://images.example/large.png']);
  const r=core.parseBalances({balances:[{balance:{shiftedBalance:1},tokenFilterResult:{priceUSD:1,token:{info:{imageSmallUrl:'https://images.example/s.png',imageLargeUrl:'https://images.example/l.png',imageThumbUrl:'https://images.example/t.png'}}},valuation:{includeInEquity:true}}]});
  assert.equal(r.positions[0].imageUrls.length,3);
});

test('two-sided swaps resolve BOTH names while retaining the ambiguous action',()=>{
  const account={positions:[{address:'a',network:56,symbol:'AAA',price:2}],tradeMetadata:{out:{tradeId:'out',address:'b',network:56,symbol:'BBB',price:3}}};
  const swap={id:'two-sided',inTradeId:'in',outTradeId:'out',inTokenAddress:'a',outTokenAddress:'b',inNetworkId:56,outNetworkId:56};
  const signal=core.swapSignal(swap,'u',account);
  assert.equal(signal.action,'SWAP');assert.equal(signal.symbol,'AAA → BBB');assert.equal(signal.metadataPending,false);
  assert.equal(signal.price,null);assert.equal(signal.ratio,null);assert.equal(signal.inSymbol,'AAA');assert.equal(signal.outSymbol,'BBB');
  assert.deepEqual(core.swapSides(core.rawSwapFromSignal(signal)),core.swapSides(swap));
});

test('old stored events retain enough public fields to resolve after falling out of the swaps window',()=>{
  const event={id:'u:old',swapId:'old',profile:'u',action:'SELL',tradeId:'old-id',address:'asset',network:56,symbol:'未知代币',quantity:5,value:100,createdAt:'2026-09-06'};
  const raw=core.rawSwapFromSignal(event);
  assert.equal(raw.inTradeId,'old-id');assert.equal(raw.inTokenAddress,'asset');assert.equal(raw.inHumanAmount,5);
  const account={tradeMetadata:{'other-head':{tradeId:'other-head',address:'asset',network:56,symbol:'RESOLVED',price:22,updatedAt:100}}};
  assert.equal(core.swapSignal(raw,'u',account).symbol,'RESOLVED');
  assert.equal(core.swapSignal({...raw,inNetworkId:1},'u',account).symbol,'未知代币');
});

test('previous holdings metadata can resolve a sold-out asset without a trade-ID match',()=>{
  const account={positions:[],positionMetadata:[{network:'1399811149',address:'AbC',symbol:'FORMER',price:5,updatedAt:10}]};
  assert.equal(core.assetMetadata(account,'1399811149','AbC',null).symbol,'FORMER');
  assert.equal(core.assetMetadata(account,'1399811149','abc',null).symbol,'未知代币');
  const name=core.metadataFromTrade({id:'x',networkId:56,tokenAddress:'a',tokenMetadata:{name:'Only Name'}});assert.equal(name.symbol,'Only Name');
});
