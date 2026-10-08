import {test} from 'node:test';
import assert from 'node:assert/strict';
import {parseBalances} from '../core.js';

const row=(address,networkId,quantity,price,valuation={includeInEquity:true,useLivePrice:true})=>({balance:{tokenAddress:address,shiftedBalance:quantity},tokenFilterResult:{priceUSD:price,token:{address,networkId,symbol:'TEST'}},valuation});

test('real Robinhood native-balance response shape must not invalidate or inflate website equity',()=>{
  // Public field fragments from the 2026-09-06 unipcs response. Not a full portfolio.
  const weth=row('0x0bd7d308f8e1639fab988df18a8011f41eacad73',4663,5.44972,'2488.71299765');
  const result=parseBalances({balances:[weth],nativeEvmBalances:[{balance:'4459540000000000000',networkId:4663}],otherEquity:2032.0644888917914});
  assert.equal(result.total,5.44972*2488.71299765+2032.0644888917914);
  assert.equal(result.complete,true);assert.deepEqual(result.valuationIssues,[]);assert.equal(result.nativeBalanceCount,1);
});

test('native and perp auxiliary values are never independently added on top of otherEquity',()=>{
  const result=parseBalances({balances:[row('asset',56,10,100)],otherEquity:250,nativeEvmBalances:[{balance:'1',valueUsd:10000}],hyperliquidPerps:{marginSummary:{accountValue:20000}},otherPnl:99999,livePerpPnl:88888});
  assert.equal(result.total,1250);
});

test('website cash exclusions match exact EVM chain and address, not ticker names',()=>{
  const address='0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d';
  const result=parseBalances({balances:[row(address,56,500,1),row(address,8453,3,2),row('not-real-usdc',56,4,5)],otherEquity:500});
  assert.equal(result.total,526);assert.equal(result.positions[0].include,false);assert.equal(result.positions[1].include,true);
  assert.equal(parseBalances({balances:[row(address.toUpperCase(),56,500,null)],otherEquity:500}).total,500);
});

test('SOL USDC uses the website face-value rule instead of a fluctuating spot quote',()=>{
  const result=parseBalances({balances:[row('EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',1399811149,208.31,'0.99990225')],otherEquity:0});
  assert.equal(result.total,208.31);assert.equal(result.positions[0].value,208.31);assert.equal(result.positions[0].price,1);
});

test('cash classification also reads userToken network when token metadata is missing',()=>{
  const address='0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d';
  const result=parseBalances({balances:[{userToken:{tokenAddress:address,networkId:56},balance:{shiftedBalance:500},valuation:{includeInEquity:true,useLivePrice:true}}],otherEquity:500});
  assert.equal(result.total,500);assert.equal(result.complete,true);assert.equal(result.positions[0].webCashExcluded,true);
});

test('explicitly disabled live valuations and zero holdings do not require a quote',()=>{
  const result=parseBalances({balances:[row('no-live',56,50,null,{includeInEquity:true,useLivePrice:false}),row('zero',56,0,null)],otherEquity:25});
  assert.equal(result.total,25);assert.equal(result.complete,true);
  assert.equal(parseBalances({balances:[row('missing-quote',56,1,null)]}).total,null);
});
