// Reference implementation copied from fomo-family-api-spec.md §7 (validated end-to-end).
// Usage: set FOMO_TOKEN env, then: node fomo.js <profileUrlOrHandle>
const { execFileSync } = require('child_process');
const BASE = 'https://prod-api.fomo.family';
const CHAINS = '1,56,143,4663,8453,1399811149';
const TOKEN = process.env.FOMO_TOKEN; // "Bearer eyJ..." or raw JWT

function get(path) {
  const args = ['-sS', '--compressed', '--max-time', '30',
    '-H', 'authorization: ' + (/^Bearer/i.test(TOKEN) ? TOKEN : 'Bearer ' + TOKEN),
    '-H', 'x-supported-chains: ' + CHAINS,
    '-H', 'origin: https://fomo.family', '-H', 'referer: https://fomo.family/',
    '-A', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/152.0.0.0 Safari/537.36',
    BASE + path];
  return JSON.parse(execFileSync('curl.exe', args, { encoding: 'utf8', maxBuffer: 1 << 27 }));
}
const STABLE = new Set(['epjfwdd5aufqssqem2qn1xzybapc8g4weggkzwytdt1v']);
const num = (v) => Number(v);

const handle = (process.argv[2] || 'unipcs').split('/').filter(Boolean).pop();
const user = get('/v2/users/userHandle/' + encodeURIComponent(handle)).responseObject;
const uid = user.id;

const bal = get('/v2/users/' + uid + '/balances').responseObject;
const addrToSym = {};
const holdings = bal.balances.map(b => {
  const t = b.tokenFilterResult.token, q = num(b.balance.shiftedBalance), p = num(b.tokenFilterResult.priceUSD);
  const valueUsd = q * p, cost = num(b.userToken.currentCostBasisUsd);
  addrToSym[t.address.toLowerCase()] = t.symbol;
  return { symbol: t.symbol, name: t.name, networkId: t.networkId, quantity: q, priceUsd: p,
    valueUsd, costBasisUsd: cost, pnlPct: cost ? (valueUsd - cost) / cost * 100 : null,
    holdingSince: b.userToken.holdingSince, includeInEquity: b.valuation.includeInEquity };
}).sort((a, b) => b.valueUsd - a.valueUsd);

const trades = get('/trades?userId=' + uid + '&orderBy=closedAt&tradeType=both').responseObject;
const tradeSym = {};
for (const w of [].concat(trades.activeTrades, trades.closedTrades))
  tradeSym[w.trade.id] = w.trade.tokenMetadata.symbol;

const swaps = get('/v2/users/' + uid + '/swaps?limit=100').responseObject.swaps;
const txns = swaps.map(s => {
  const inUsd = STABLE.has(s.inTokenAddress.toLowerCase()) ||
    Math.abs(num(s.inHumanAmount) / num(s.humanUsdAmountIn) - 1) < 0.11;
  const buy = inUsd;
  const amount = buy ? num(s.humanUsdAmountIn) : num(s.humanUsdAmountOut);
  const addr = (buy ? s.outTokenAddress : s.inTokenAddress).toLowerCase();
  const symbol = tradeSym[buy ? s.outTradeId : s.inTradeId] || addrToSym[addr] || addr.slice(0, 8);
  return { action: buy ? 'BUY' : 'SELL', symbol, amountUsd: amount, createdAt: s.createdAt };
});

console.log('USER: ' + user.displayName + ' (@' + user.userHandle + ')  id=' + uid);
console.log('\nHOLDINGS (top 8 by valueUsd):');
holdings.slice(0, 8).forEach((h, i) => console.log('  ' + (i + 1) + '. ' + h.symbol.padEnd(10) +
  ' value=$' + h.valueUsd.toLocaleString('en-US', { maximumFractionDigits: 2 }) +
  '  qty=' + h.quantity + '  pnl=' + (h.pnlPct != null ? h.pnlPct.toFixed(2) + '%' : 'n/a') + '  chain=' + h.networkId));
console.log('  (total holdings rows=' + holdings.length + ')');
console.log('\nRECENT TXNS (first 11, API native order):');
txns.slice(0, 11).forEach((t, i) => console.log('  ' + (i + 1) + '. ' + t.symbol.padEnd(10) +
  ' ' + t.action.padEnd(4) + ' $' + t.amountUsd.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + '   ' + t.createdAt));
