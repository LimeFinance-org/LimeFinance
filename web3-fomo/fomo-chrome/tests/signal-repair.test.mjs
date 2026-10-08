import {test} from 'node:test';
import assert from 'node:assert/strict';
import {swapSignal,classifySwap,tradeDisplaySymbol,rawSwapFromSignal,reconcileSignal,signalDisposition,isTradeSignal} from '../core.js';
import {memeBuy,newestMemeBuy,ethSale,smallEthSale,legacyMemeSignal} from './fixtures/unipcs-swaps.mjs';

const account={total:100000,updatedAt:1234,positions:[
  {address:memeBuy.outTokenAddress,network:'4663',symbol:'MEME',price:0.05,imageUrl:'https://images.example/meme.png'},
  {address:ethSale.inTokenAddress,network:'4663',symbol:'WETH',price:2500,imageUrl:'https://images.example/weth.png'}
]};

test('all four screenshot transactions match website direction, name, quantity and USD fields',()=>{
  const signals=[newestMemeBuy,ethSale,memeBuy,smallEthSale].map(s=>swapSignal(s,'unipcs',account));
  assert.deepEqual(signals.map(s=>[s.action,s.symbol,s.quantity,s.value]),[
    ['BUY','MEME',177173.07,9029.1],['SELL','ETH',3.64957,9035.86],['BUY','MEME',745098.65,31857.22],['SELL','ETH',0.54744,1356.13]
  ]);
  assert.equal(signals[1].rawSymbol,'WETH');assert.equal(signals[1].address,ethSale.inTokenAddress);
  assert.equal(signals[2].valueSource,'humanUsdAmountIn');assert.notEqual(signals[2].value,memeBuy.inHumanAmount);
});

test('known cash direction works even before trade IDs arrive; near-one-dollar assets are not guessed',()=>{
  assert.equal(classifySwap({...memeBuy,outTradeId:null}).action,'BUY');
  assert.equal(classifySwap({...ethSale,inTradeId:null}).action,'SELL');
  assert.equal(classifySwap({inTokenAddress:'unknownA',outTokenAddress:'unknownB',inNetworkId:56,outNetworkId:56,inHumanAmount:100,humanUsdAmountIn:100}).action,'SWAP');
  assert.equal(classifySwap({...memeBuy,outTokenAddress:'0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d',outNetworkId:56}).action,'SWAP');
  assert.equal(classifySwap({...memeBuy,inTokenAddress:memeBuy.inTokenAddress.toLowerCase(),outTradeId:null}).action,'SWAP');
  assert.equal(classifySwap({...memeBuy,inNetworkId:56,outTradeId:null}).action,'SWAP');
});

test('legacy screenshot SWAP is corrected without fabricating its historical ratio or changing delivery state',()=>{
  const event=legacyMemeSignal(),identity={id:event.id,createdAt:event.createdAt,detectedAt:event.detectedAt,telegram:event.telegram};
  const result=reconcileSignal(event,memeBuy,account);
  assert.ok(result.changes.includes('方向'));assert.equal(event.action,'BUY');assert.equal(event.symbol,'MEME');assert.equal(event.value,31857.22);assert.equal(event.quantity,745098.65);
  assert.equal(event.address,memeBuy.outTokenAddress);assert.equal(event.inUsdAmount,31857.22);assert.equal(event.outUsdAmount,31505.74);
  assert.equal(event.ratio,null);assert.match(event.ratioNote,/未保存首次检测/);assert.equal(event.accountTotalAtDetection,undefined);
  for(const [key,value] of Object.entries(identity))assert.equal(event[key],value);
  assert.deepEqual(reconcileSignal(event,memeBuy,{...account,total:200000}).changes,[]);
});

test('a newly captured ambiguous signal repairs using its original account total, not the later balance',()=>{
  const initial={...memeBuy,inTokenAddress:'non-cash',outTradeId:null};
  const event=swapSignal(initial,'unipcs',account);assert.equal(event.action,'SWAP');assert.equal(event.ratio,null);
  reconcileSignal(event,{...initial,outTradeId:memeBuy.outTradeId},{...account,total:200000});
  assert.equal(event.action,'BUY');assert.equal(event.accountTotalAtDetection,100000);assert.equal(event.accountTotalCapturedAt,1234);
  assert.equal(event.ratio,31857.22/100000*100);
});

test('USD corrections use the frozen denominator, while current quotes do not rewrite signal-time quotes',()=>{
  const event=swapSignal(memeBuy,'unipcs',account),at=event.detectedAt;
  reconcileSignal(event,{...memeBuy,humanUsdAmountIn:32000},{...account,total:200000,positions:account.positions.map(p=>({...p,price:0.08}))});
  assert.equal(event.value,32000);assert.equal(event.ratio,32);assert.equal(event.price,0.05);assert.equal(event.detectedAt,at);
});

test('identity checks reject a different swap, contract or chain without mutating the record',()=>{
  for(const raw of [{...memeBuy,id:newestMemeBuy.id},{...memeBuy,outTokenAddress:'wrong-token'},{...memeBuy,outNetworkId:56}]){
    const event=legacyMemeSignal(),before=structuredClone(event),result=reconcileSignal(event,raw,account);
    assert.ok(result.rejected);assert.deepEqual(event,before);
  }
});

test('stored USD sides survive leaving the latest 100 swaps; missing old USD values are not reconstructed from quantity',()=>{
  const event=swapSignal(memeBuy,'unipcs',account),raw=rawSwapFromSignal(event);
  assert.equal(raw.humanUsdAmountIn,31857.22);assert.equal(raw.humanUsdAmountOut,31505.74);
  const legacy=legacyMemeSignal();reconcileSignal(legacy,rawSwapFromSignal(legacy),account);
  assert.equal(legacy.action,'BUY');assert.equal(legacy.symbol,'MEME');assert.equal(legacy.value,null);assert.equal(legacy.ratio,null);
  assert.match(legacy.ratioNote,/订单金额/);
});

test('partial later data cannot downgrade a known noncash trade or erase financial fields',()=>{
  const raw={...memeBuy,inTokenAddress:'other',outTradeId:'trade'},event=swapSignal(raw,'unipcs',account);
  reconcileSignal(event,{id:raw.id,outTradeId:null,humanUsdAmountIn:null},account);
  assert.equal(event.action,'BUY');assert.equal(event.value,31857.22);assert.equal(event.quantity,745098.65);
});

test('ETH alias is restricted to the verified Robinhood wrapper and does not rename other WETH tokens',()=>{
  assert.equal(tradeDisplaySymbol(4663,ethSale.inTokenAddress.toUpperCase(),'WETH'),'ETH');
  assert.equal(tradeDisplaySymbol(56,ethSale.inTokenAddress,'WETH'),'WETH');
  assert.equal(tradeDisplaySymbol(4663,'0x1111111111111111111111111111111111111111','WETH'),'WETH');
  assert.equal(tradeDisplaySymbol(4663,ethSale.inTokenAddress,'OTHER'),'OTHER');
});

test('signal gate accepts buy/sell only and ignores same-asset moves, cash pairs and explicit off-platform rows',()=>{
  assert.equal(isTradeSignal(swapSignal(memeBuy,'u',account)),true);
  assert.equal(isTradeSignal(swapSignal(ethSale,'u',account)),true);
  const offPlatform=swapSignal({...memeBuy,isOffPlatform:true},'u',account);
  assert.equal(signalDisposition(offPlatform).kind,'ignored');
  assert.equal(rawSwapFromSignal(offPlatform).isOffPlatform,true);
  const moved=swapSignal({...memeBuy,inTokenAddress:memeBuy.outTokenAddress,inNetworkId:memeBuy.outNetworkId},'u',account);
  assert.equal(moved.action,'SWAP');assert.equal(signalDisposition(moved).kind,'ignored');
  const cashPair=swapSignal({...memeBuy,outTokenAddress:'0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d',outNetworkId:56},'u',account);
  assert.equal(signalDisposition(cashPair).kind,'ignored');
  const ambiguous=swapSignal({...memeBuy,inTokenAddress:'non-cash',outTradeId:null},'u',account);
  assert.equal(signalDisposition(ambiguous).kind,'pending');
  assert.equal(isTradeSignal({...ambiguous,action:'TRANSFER_IN'}),false);
  assert.equal(isTradeSignal({...ambiguous,action:'TRANSFER_OUT'}),false);
  assert.equal(isTradeSignal({...swapSignal(memeBuy,'u',account),address:null}),false);
});

test('a later explicit off-platform flag hides a retained record and survives local reconstruction',()=>{
  const event=swapSignal(memeBuy,'u',account);
  reconcileSignal(event,{...memeBuy,isOffPlatform:true},account);
  assert.equal(isTradeSignal(event),false);
  reconcileSignal(event,rawSwapFromSignal(event),account);
  assert.equal(isTradeSignal(event),false);
});
