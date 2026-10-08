import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';

test('endpoint rebuilds legacy duplicates, caches progress and enforces request budget', async () => {
  process.env.USER_HISTORY_OTHER = 'historyother&fake-key2&fake-secret2&1500';
  process.env.USER_HISTORY_TEST = 'historytest&fake-key&fake-secret&1500';
  process.env.UPSTASH_REDIS_REST_URL = 'https://redis.test';
  process.env.UPSTASH_REDIS_REST_TOKEN = 'fake-token';
  const realFetch = globalThis.fetch;
  const now = Date.now();
  const store = new Map();
  let tradeCalls = 0;
  let exhausted = false;
  const rows = [
    { id:1,symbol:'ZECUSDT',positionSide:'BOTH',side:'BUY',qty:'9.236',price:'1224.72',time:now-3600000,realizedPnl:'0',commission:'1',commissionAsset:'USDT' },
    { id:2,symbol:'ZECUSDT',positionSide:'BOTH',side:'SELL',qty:'7.236',price:'1210',time:now-1800000,realizedPnl:'-100',commission:'1',commissionAsset:'USDT' },
    { id:3,symbol:'ZECUSDT',positionSide:'BOTH',side:'SELL',qty:'2',price:'1220',time:now-600000,realizedPnl:'-10',commission:'1',commissionAsset:'USDT' },
  ];
  globalThis.fetch = async (input, opts) => {
    const url = new URL(input);
    let data;
    if (url.hostname === 'redis.test') {
      data = JSON.parse(opts.body).map(command => {
        const [cmd,key,value] = command;
        if(cmd==='EVAL') {
          if(key.includes('INCRBY')) return {result:exhausted ? 1201 : 5};
          if(store.get(command[3])===command[4]) store.delete(command[3]);
          return {result:1};
        }
        if(cmd==='GET') return {result:store.get(key) || null};
        if(cmd==='SET') {if(command.includes('NX') && store.has(key))return {result:null};store.set(key,value);return {result:'OK'};}
        if(cmd==='LRANGE') return {result:[JSON.stringify({symbol:'ZECUSDT',realizedPnl:-6.56}),JSON.stringify({symbol:'ZECUSDT',realizedPnl:-6.56})]};
        return {result:[]};
      });
    } else if (url.pathname.endsWith('/time')) data={serverTime:Date.now()};
    else if (url.pathname.endsWith('/income')) data=url.searchParams.has('incomeType') ? [] : [{symbol:'ZECUSDT'}];
    else if (url.pathname.endsWith('/account')) data={positions:[]};
    else if (url.pathname.endsWith('/positionRisk')) data=[];
    else if (url.pathname.endsWith('/userTrades')) {
      tradeCalls++;
      data=rows.filter(t=>t.time>=Number(url.searchParams.get('startTime')) && t.time<=Number(url.searchParams.get('endTime')));
    } else throw new Error('Unexpected request');
    return new Response(JSON.stringify(data),{status:200});
  };
  const {default:handler}=await import('../api/index.js');
  const server=http.createServer(handler);
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try {
    const url=`http://127.0.0.1:${server.address().port}/api/closed-positions?user=historytest`;
    const response=await realFetch(url);
    assert.equal(response.status,200);
    const data=await response.json();
    assert.equal(data.closed.length,1);
    assert.equal(data.closed[0].positionAmt,9.236);
    assert.equal(data.closed[0].realizedPnl,-113);
    const count=tradeCalls;
    await realFetch(url);
    assert.equal(tradeCalls,count);
    assert.ok(store.has('history-symbol-cache:historytest:ZECUSDT'));
    exhausted=true;
    const throttled=await realFetch(url.replace('historytest','historyother'));
    assert.equal(throttled.status,502);
    assert.equal(tradeCalls,count);
    assert.equal(store.has('history-sync-lock'),false);
  } finally {
    await new Promise(resolve=>server.close(resolve));
    globalThis.fetch=realFetch;
  }
});
