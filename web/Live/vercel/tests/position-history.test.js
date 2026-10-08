import test from 'node:test';
import assert from 'node:assert/strict';
import { rebuildPositions, fetchTrades, buildExposures, applyFunding } from '../lib/position-history.js';
const fill = (id, side, qty, price, pnl = 0, positionSide = 'BOTH') => ({
  id, symbol: 'ZECUSDT', side, qty, price, realizedPnl: pnl, positionSide,
  time: 1700000000000 + id * 60000, commission: 0, commissionAsset: 'USDT',
});
test('partial closes across more than five minutes form one precise cycle', () => {
  const rows = [fill(1,'BUY',9.236,1224.72), fill(10,'SELL',7.236,1210,-106.51392), fill(36,'SELL',2,1220.99,-7.46)];
  rows[0].commission = 4.79608;
  const [p] = rebuildPositions([...rows, rows[2]]);
  assert.equal(p.positionAmt,9.236);
  assert.equal(p.openTime,rows[0].time);
  assert.equal(p.closedAt,new Date(rows[2].time).toISOString());
  assert.ok(Math.abs(p.realizedPnl + 118.77) < 1e-8);
  assert.equal(p.positionSide,'LONG');
  assert.equal(p.roi,null);
});
test('hedged long and short cycles stay independent', () => {
  const rows = [fill(1,'BUY',2,100,0,'LONG'),fill(2,'SELL',1,110,0,'SHORT'),fill(3,'BUY',1,105,5,'SHORT'),fill(4,'SELL',2,101,2,'LONG')];
  assert.deepEqual(rebuildPositions(rows).map(p=>[p.positionSide,p.realizedPnl]),[['SHORT',5],['LONG',2]]);
});
test('reversal splits quantity and commission and keeps short direction', () => {
  const rows = [fill(1,'BUY',2,100),fill(2,'SELL',3,110,20),fill(3,'BUY',1,105,5)];
  rows[1].commission=3;
  assert.deepEqual(rebuildPositions(rows).map(p=>[p.positionSide,p.positionAmt,p.realizedPnl]),[['LONG',2,18],['SHORT',1,4]]);
});
test('two quick round trips remain distinct; incomplete boundary cycle omitted', () => {
  const rows=[fill(1,'SELL',3,100,10),fill(2,'BUY',1,100),fill(3,'SELL',1,101,1),fill(4,'BUY',1,100),fill(5,'SELL',1,102,2)];
  assert.deepEqual(rebuildPositions(rows).map(p=>p.realizedPnl),[1,2]);
});
test('open position is not a completed cycle; non-USDT fee is not mislabeled', () => {
  assert.equal(rebuildPositions([fill(1,'BUY',2,100)],[{symbol:'ZECUSDT',positionSide:'BOTH',positionAmt:2}]).length,0);
  const rows=[fill(1,'BUY',1,100),fill(2,'SELL',1,101,1)];
  rows[0].commissionAsset='BNB';rows[0].commission=0.01;
  assert.equal(rebuildPositions(rows)[0].realizedPnl,null);
});
test('pagination preserves fills at same timestamp without mixing time and ID params', async () => {
  const calls=[];
  const rows=Array.from({length:1001},(_,i)=>({...fill(i+1,'BUY',1,100),time:100}));
  const result=await fetchTrades(async (_,params)=>{calls.push(params);return params.fromId ? rows.slice(1000):rows.slice(0,1000);},'ZECUSDT',0,200);
  assert.equal(result.length,1001);
  assert.equal(calls[1].fromId,'1001');
  assert.equal(calls[1].startTime,undefined);
});
test('API errors abort reconstruction instead of returning partial history', async () => {
  await assert.rejects(fetchTrades(async()=>{throw new Error('upstream');},'ZECUSDT',0,1),/upstream/);
});
test('funding income is included once and ambiguous hedge funding is unknown', () => {
  const rows=[fill(1,'BUY',2,100),fill(4,'SELL',2,110,20)];
  const events=[{symbol:'ZECUSDT',tranId:1,time:rows[0].time+1,income:'2.03',asset:'USDT'}];
  const result=applyFunding(rebuildPositions(rows),[...events,...events],buildExposures(rows));
  assert.equal(result[0].realizedPnl,22.03);
  const hedge=[fill(1,'BUY',2,100,0,'LONG'),fill(2,'SELL',1,105,0,'SHORT'),fill(4,'SELL',2,110,20,'LONG')];
  const current=[{symbol:'ZECUSDT',positionSide:'SHORT',positionAmt:-1}];
  events[0].time=hedge[1].time+1;
  const ambiguous=applyFunding(rebuildPositions(hedge,current),events,buildExposures(hedge,current));
  assert.equal(ambiguous[0].realizedPnl,null);
  assert.equal(ambiguous[0].fundingComplete,false);
});
test('funding exposure includes inventory already open at the history boundary', () => {
  const rows=[fill(1,'BUY',2,100,0,'LONG'),fill(4,'SELL',2,110,20,'LONG')];
  const current=[{symbol:'ZECUSDT',positionSide:'SHORT',positionAmt:-1}];
  const spans=buildExposures(rows,current);
  assert.equal(spans.filter(p=>p.start<=rows[0].time+1 && rows[0].time+1<p.end).length,2);
});
