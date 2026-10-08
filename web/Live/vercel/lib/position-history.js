const DAY = 86400000;
const EPS = 1e-8;
const keyOf = t => `${t.symbol}|${t.positionSide || 'BOTH'}`;
const delta = t => (t.side === 'BUY' ? 1 : -1) * Number(t.qty);

// Include incomplete and still-open exposures so hedge funding is never assigned
// to a closed position merely because the other side is absent from the UI.
export function buildExposures(trades, positions = []) {
  const rows = [...new Map(trades.map(t => [`${t.symbol}|${t.id}`, t])).values()]
    .sort((a,b) => a.time - b.time || (BigInt(a.id) < BigInt(b.id) ? -1 : 1));
  const inventory = new Map(positions.map(p => [keyOf(p), Number(p.positionAmt)]));
  for (const t of rows) inventory.set(keyOf(t), (inventory.get(keyOf(t)) || 0) - delta(t));
  const active = new Map([...inventory].filter(([,q]) => Math.abs(q) > EPS)
    .map(([key]) => [key, { symbol: key.split('|')[0], start: 0, firstId: null }]));
  const spans = [];
  for (const t of rows) {
    const key = keyOf(t), before = inventory.get(key) || 0, change = delta(t);
    const closing = before * change < 0 ? Math.min(Math.abs(before), Math.abs(change)) : 0;
    if (closing > EPS && closing >= Math.abs(before) - EPS) {
      const span = active.get(key);
      if (span) spans.push({ ...span, end: Number(t.time), id: span.firstId == null ? null : `${key}|${span.firstId}|${t.id}` });
      active.delete(key);
    }
    if (Math.abs(change) - closing > EPS && (Math.abs(before) < EPS || closing >= Math.abs(before) - EPS)) {
      active.set(key, { symbol: t.symbol, start: Number(t.time), firstId: t.id });
    }
    inventory.set(key, Math.abs(before + change) < EPS ? 0 : before + change);
  }
  for (const span of active.values()) spans.push({ ...span, end: Number.MAX_SAFE_INTEGER, id: null });
  return spans;
}

export function applyFunding(records, events, exposures) {
  const result = records.map(p => ({ ...p, fundingFee: 0, fundingComplete: true }));
  const byId = new Map(result.map(p => [p.id, p]));
  const seen = new Set();
  for (const event of events) {
    const key = `${event.symbol}|${event.tranId}|${event.time}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const matches = exposures.filter(p => p.symbol === event.symbol && p.start <= event.time && event.time < p.end);
    for (const span of matches) {
      const p = byId.get(span.id);
      if (!p) continue;
      if (matches.length !== 1 || event.asset !== 'USDT') p.fundingComplete = false;
      else p.fundingFee += Number(event.income);
    }
  }
  return result.map(p => ({ ...p, realizedPnl: p.realizedPnl == null || !p.fundingComplete ? null : p.realizedPnl + p.fundingFee }));
}

// Query every fill, including pages sharing the same millisecond.
export async function fetchTrades(request, symbol, start, end) {
  const result = new Map();
  for (let a = start; a <= end; a += 7 * DAY) {
    const b = Math.min(end, a + 7 * DAY - 1);
    let params = { symbol, startTime: String(a), endTime: String(b), limit: '1000' };
    for (;;) {
      const rows = await request('/fapi/v1/userTrades', params);
      for (const t of rows) if (t.time >= a && t.time <= b) result.set(String(t.id), t);
      if (rows.length < 1000 || Number(rows.at(-1).time) > b) break;
      const fromId = String(BigInt(rows.at(-1).id) + 1n);
      if (params.fromId && BigInt(fromId) <= BigInt(params.fromId)) throw new Error('Trade pagination stalled');
      params = { symbol, fromId, limit: '1000' };
    }
  }
  return [...result.values()];
}

// Infer opening inventory from ending inventory. A cycle already open at the
// history boundary is deliberately omitted, rather than reporting partial PnL.
export function rebuildPositions(trades, positions = []) {
  const unique = new Map(trades.map(t => [`${t.symbol}|${t.id}`, t]));
  const rows = [...unique.values()].sort((a,b) => a.time - b.time || (BigInt(a.id) < BigInt(b.id) ? -1 : 1));
  const inventory = new Map(positions.map(p => [keyOf(p), Number(p.positionAmt)]));
  for (const t of rows) inventory.set(keyOf(t), (inventory.get(keyOf(t)) || 0) - delta(t));
  const cycles = new Map();
  const closed = [];
  for (const t of rows) {
    const key = keyOf(t), before = inventory.get(key) || 0, change = delta(t);
    const closing = before * change < 0 ? Math.min(Math.abs(before), Math.abs(change)) : 0;
    const opening = Math.abs(change) - closing;
    let cycle = cycles.get(key);
    const fee = Number(t.commission || 0);
    if (cycle && closing > EPS) {
      cycle.positionAmt += closing;
      cycle.closeNotional += closing * Number(t.price);
      cycle.grossPnl += Number(t.realizedPnl || 0);
      cycle.fees += fee * closing / Math.abs(change);
      cycle.feesComplete &&= !fee || t.commissionAsset === 'USDT';
      if (closing >= Math.abs(before) - EPS) {
        closed.push({ id: `${key}|${cycle.firstId}|${t.id}`, symbol: t.symbol,
          positionSide: before > 0 ? 'LONG' : 'SHORT', positionAmt: cycle.positionAmt,
          entryPrice: cycle.openNotional / cycle.openQty,
          closePrice: cycle.closeNotional / cycle.positionAmt,
          openTime: cycle.openTime, closedAt: new Date(Number(t.time)).toISOString(),
          grossPnl: cycle.grossPnl, commission: cycle.fees,
          realizedPnl: cycle.feesComplete ? cycle.grossPnl - cycle.fees : null,
          maxQty: cycle.maxQty, leverage: null, marginType: null, roi: null,
          source: 'trades-v2', feesComplete: cycle.feesComplete });
        cycles.delete(key);
        cycle = null;
      }
    }
    if (opening > EPS) {
      if (Math.abs(before) < EPS || closing >= Math.abs(before) - EPS) {
        cycle = { firstId: t.id, openTime: Number(t.time), openQty: 0, openNotional: 0,
          positionAmt: 0, closeNotional: 0, grossPnl: 0, fees: 0, feesComplete: true, maxQty: 0 };
        cycles.set(key, cycle);
      }
      if (cycle) {
        cycle.openQty += opening;
        cycle.openNotional += opening * Number(t.price);
        cycle.fees += fee * opening / Math.abs(change);
        cycle.feesComplete &&= !fee || t.commissionAsset === 'USDT';
        cycle.maxQty = Math.max(cycle.maxQty, Math.abs(before + change));
      }
    }
    inventory.set(key, Math.abs(before + change) < EPS ? 0 : before + change);
  }
  return closed.sort((a,b) => Date.parse(a.closedAt) - Date.parse(b.closedAt));
}
