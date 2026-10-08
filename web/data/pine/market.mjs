// SPDX-License-Identifier: AGPL-3.0-only
export const intervals = { '1': '1m', '3': '3m', '5': '5m', '15': '15m', '30': '30m', '60': '1h', '240': '4h', D: '1d' };
const memory = new Map();
let dbPromise;
let blockedUntil = 0;
function openCache() {
  return dbPromise ||= new Promise((resolve, reject) => {
    const request = indexedDB.open('lime-pine-candles-v1', 1);
    request.onupgradeneeded = () => request.result.createObjectStore('candles', { keyPath: 'key' });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}
async function cached(key) {
  if (memory.has(key)) return memory.get(key);
  try {
    const db = await openCache();
    return await new Promise(resolve => {
      const request = db.transaction('candles').objectStore('candles').get(key);
      request.onsuccess = () => resolve(request.result?.data || []);
      request.onerror = () => resolve([]);
    });
  } catch { return []; }
}
async function cache(key, data) {
  memory.delete(key); memory.set(key, data);
  while (memory.size > 40) memory.delete(memory.keys().next().value);
  try {
    const db = await openCache();
    await new Promise((resolve, reject) => {
      const transaction = db.transaction('candles', 'readwrite');
      const store = transaction.objectStore('candles');
      store.put({ key, data, saved: Date.now() });
      const all = store.getAll();
      all.onsuccess = () => all.result.sort((a, b) => b.saved - a.saved).slice(40).forEach(item => store.delete(item.key));
      transaction.oncomplete = resolve; transaction.onerror = reject;
    });
  } catch { /* Storage unavailable/full: memory cache remains usable. */ }
}
export function mergeCandles(previous, next) {
  return [...new Map([...previous, ...next].map(bar => [bar.openTime, bar])).values()]
    .sort((a, b) => a.openTime - b.openTime).slice(-5000);
}
export async function getCandles(symbol, interval, signal, before) {
  if (!intervals[interval] || !/^[\p{L}\p{N}_]{1,40}USDT$/u.test(symbol)) throw new Error('合约或周期无效');
  const key = `${symbol}|${interval}`;
  const previous = await cached(key);
  if (Date.now() < blockedUntil) throw new Error('币安请求限流，请稍后重试');
  const params = new URLSearchParams({ symbol, interval: intervals[interval], limit: '1000' });
  if (before) params.set('endTime', String(before - 1));
  try {
    const response = await fetch(`https://fapi.binance.com/fapi/v1/klines?${params}`, {
      signal: AbortSignal.any([signal, AbortSignal.timeout(12000)]), credentials: 'omit',
    });
    if ([418, 429].includes(response.status)) blockedUntil = Date.now() + 60000;
    if (!response.ok) throw new Error(`币安行情请求失败 (${response.status})`);
    const raw = await response.json();
    if (!Array.isArray(raw)) throw new Error('币安行情响应无效');
    const next = raw.map(row => ({ openTime: Number(row[0]), open: Number(row[1]), high: Number(row[2]),
      low: Number(row[3]), close: Number(row[4]), volume: Number(row[5]), closeTime: Number(row[6]) }))
      .filter(bar => Object.values(bar).every(Number.isFinite));
    const data = mergeCandles(previous, next);
    if (!data.length) throw new Error('此合约暂无可用 K 线');
    await cache(key, data);
    return { data, stale: false, hasOlder: next.length === 1000 && data.length < 5000 };
  } catch (error) {
    if (signal.aborted || before || !previous.length) throw error;
    return { data: previous, stale: true, hasOlder: previous.length < 5000 };
  }
}
