import {test} from 'node:test';
import assert from 'node:assert/strict';
import {parseBalances,ratio} from '../core.js';

const sol='EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',bsc='0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d';
const row=(address,networkId,quantity,symbol='USDC')=>({balance:{tokenAddress:address,shiftedBalance:quantity},tokenFilterResult:{priceUSD:0.9999,token:{address,networkId,symbol}},valuation:{includeInEquity:true,useLivePrice:true}});

test('existing SOL USDC row supplies cash at face value without adding it twice to equity',()=>{
  const result=parseBalances({balances:[row(sol,1399811149,369.354)],otherEquity:1000});
  assert.equal(result.cashUsd,369.354);assert.equal(result.cashStatus,'available');
  assert.equal(result.cashBalances.length,1);assert.equal(result.cashBalances[0].address,sol);
  assert.equal(result.total,1369.354);assert.equal(ratio(result.cashUsd,result.total),369.354/1369.354*100);
});

test('cash only sums already-returned exact chain/address matches, not similar tickers or native/perp equity',()=>{
  const result=parseBalances({balances:[row(sol,1399811149,100),row(bsc,56,200),row('imposter',56,300),row(bsc,8453,400)],otherEquity:10000,nativeEvmBalances:[{valueUsd:9999}],hyperliquidPerps:{marginSummary:{accountValue:7777}}});
  assert.equal(result.cashUsd,300);assert.equal(result.cashBalances.length,2);
  const renamed=parseBalances({balances:[row(sol,1399811149,100,'NOT-USDC')]});assert.equal(renamed.cashUsd,100);
});

test('missing cash rows are unknown, not zero and not inferred from otherEquity',()=>{
  for(const balances of [[],[row('other',56,10)], [row(sol.toLowerCase(),1399811149,10)]]){
    const result=parseBalances({balances,otherEquity:999});assert.equal(result.cashUsd,null);assert.equal(result.cashStatus,'missing');
  }
});

test('an explicit zero cash balance is available data; total zero never produces a percentage',()=>{
  const result=parseBalances({balances:[row(sol,1399811149,0)]});assert.equal(result.cashUsd,0);assert.equal(result.cashStatus,'available');
  assert.equal(ratio(result.cashUsd,result.total),null);
});

test('cash reads the same userToken/tokenId fallback as holdings',()=>{
  const userToken={userToken:{tokenAddress:bsc,networkId:56,humanAmountRemaining:12},valuation:{includeInEquity:false}};
  const tokenId={balance:{tokenAddress:sol,tokenId:sol+':1399811149',shiftedBalance:8}};
  assert.equal(parseBalances({balances:[userToken,tokenId]}).cashUsd,20);
});

test('invalid or conflicting cash amounts cannot masquerade as a complete cash total',()=>{
  for(const quantity of [null,-1,'invalid',Infinity]){
    const result=parseBalances({balances:[row(sol,1399811149,5),row(bsc,56,quantity)]});
    assert.equal(result.cashUsd,null);assert.equal(result.cashStatus,'invalid');assert.ok(result.cashError);
  }
  const conflict=parseBalances({balances:[row(bsc,56,5),row(bsc.toUpperCase(),56,7)]});
  assert.equal(conflict.cashUsd,null);assert.equal(conflict.cashStatus,'invalid');
});

test('identical repeated cash rows are not counted twice, including SOL network aliases',()=>{
  const result=parseBalances({balances:[row(bsc,56,10),row(bsc.toUpperCase(),56,10),row(sol,101,15),row(sol,1399811149,15)]});
  assert.equal(result.cashUsd,25);assert.equal(result.cashBalances.length,2);
});
