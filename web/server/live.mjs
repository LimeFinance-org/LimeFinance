// LimeLive public API for the Cloudflare Worker.
// Secrets stay in Cloudflare environment variables; no Binance credentials are
// stored in this repository.
const FAPI = 'https://fapi.binance.com';
const LOGO_API = 'https://www.binance.com/bapi/apex/v1/public/apex/marketing/futures/asset/logo';
const encoder = new TextEncoder();
const runtime = { users: null, positions: new Map(), history: new Map(), logos: null, logoImages: new Map() };

const json = (body, status = 200, headers = {}) => Response.json(body, {
  status,
  headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers },
});
const fail = (status, message) => { throw Object.assign(new Error(message), { status }); };
const number = (value) => { const n = Number(value); return Number.isFinite(n) ? n : 0; };
const slugify = (name) => String(name).trim().toLowerCase().replace(/\s+/g, '-').replace(/[^\w\-\u4e00-\u9fff]/g, '') || 'user';

function envValue(env, key) {
  const value = env[key];
  return typeof value === 'string' ? value.trim() : '';
}

async function decrypt(value, env) {
  const stored = String(value || '');
  const secret = envValue(env, 'STORAGE_KEY');
  if (!secret || !stored.startsWith('enc:v1:')) return stored;
  try {
    const [, version, iv64, tag64, data64] = stored.split(':');
    if (version !== 'v1' || !iv64 || !tag64 || !data64) return stored;
    const hex = secret.replace(/[^0-9a-f]/gi, '');
    if (hex.length !== 64) return stored;
    const bytes = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
    const keyBytes = new Uint8Array(hex.match(/.{2}/g).map((x) => parseInt(x, 16)));
    const key = await crypto.subtle.importKey('raw', keyBytes, { name: 'AES-GCM' }, false, ['decrypt']);
    const iv = bytes(iv64), tag = bytes(tag64), data = bytes(data64);
    const joined = new Uint8Array(data.length + tag.length);
    joined.set(data); joined.set(tag, data.length);
    return new TextDecoder().decode(await crypto.subtle.decrypt({ name: 'AES-GCM', iv }, key, joined));
  } catch { return stored; }
}

async function users(env) {
  if (runtime.users && Date.now() - runtime.users.at < 60000) return runtime.users.value;
  let raw = [];
  const configured = envValue(env, 'LIVE_USERS_JSON');
  if (configured) {
    try { raw = JSON.parse(configured); } catch { raw = []; }
  } else {
    raw = Object.keys(env).filter((key) => /^USER/i.test(key)).sort().map((key) => {
      const [name, apiKey, apiSecret, initialBalance] = envValue(env, key).split('&').map((v) => v.trim());
      return { name, apiKey, apiSecret, initialBalance };
    });
  }
  const result = [];
  for (const item of Array.isArray(raw) ? raw : []) {
    if (!item || !item.name) continue;
    const name = String(item.name).trim();
    const apiKey = await decrypt(item.apiKey, env);
    const apiSecret = await decrypt(item.apiSecret, env);
    result.push({
      name, apiKey, apiSecret,
      initialBalance: number(item.initialBalance),
      version: String(item.version || ''),
      binanceLead: String(item.binanceLead || ''),
      xLink: String(item.xLink || ''),
      telegramLink: String(item.telegramLink || ''),
      slug: String(item.slug || slugify(name)),
      enabled: item.enabled !== false,
    });
  }
  const value = result.filter((item) => item.enabled);
  runtime.users = { value, at: Date.now() };
  return value;
}

function userFor(url, list) {
  if (!list.length) return null;
  const query = url.searchParams.get('user') || decodeURIComponent(url.search.slice(1));
  return list.find((item) => item.slug === query || item.name === query) || list[0];
}

async function hmac(secret, message) {
  const key = await crypto.subtle.importKey('raw', encoder.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign']);
  const bytes = new Uint8Array(await crypto.subtle.sign('HMAC', key, encoder.encode(message)));
  return [...bytes].map((b) => b.toString(16).padStart(2, '0')).join('');
}

async function signed(user, pathname, params = {}) {
  if (!user.apiKey || !user.apiSecret) fail(400, '该用户未配置 Binance API');
  const query = new URLSearchParams({ ...params, timestamp: String(Date.now()), recvWindow: '5000' }).toString();
  const signature = await hmac(user.apiSecret, query);
  const response = await fetch(`${FAPI}${pathname}?${query}&signature=${signature}`, { headers: { 'X-MBX-APIKEY': user.apiKey } });
  const body = await response.text();
  if (!response.ok) fail(502, `Binance API 返回 ${response.status}: ${body.slice(0, 240)}`);
  try { return JSON.parse(body); } catch { fail(502, 'Binance 返回格式无效'); }
}

async function positions(user) {
  if (!user.apiKey || !user.apiSecret) {
    const balance = user.initialBalance;
    return { account: { totalWalletBalance: balance, totalMarginBalance: balance, totalUnrealizedProfit: 0, availableBalance: balance, totalMaintMargin: 0, totalInitialMargin: 0, maxWithdrawAmount: balance, marginRatio: 0, initialBalance: balance, realizedPnl: 0 }, positions: [], updatedAt: new Date().toISOString() };
  }
  const account = await signed(user, '/fapi/v2/account');
  const risk = await signed(user, '/fapi/v3/positionRisk');
  const riskMap = new Map((Array.isArray(risk) ? risk : []).map((item) => [`${item.symbol}|${item.positionSide}`, item]));
  const result = {
    account: {
      totalWalletBalance: number(account.totalWalletBalance), totalMarginBalance: number(account.totalMarginBalance),
      totalUnrealizedProfit: number(account.totalUnrealizedProfit), availableBalance: number(account.availableBalance),
      totalMaintMargin: number(account.totalMaintMargin), totalInitialMargin: number(account.totalInitialMargin),
      maxWithdrawAmount: number(account.maxWithdrawAmount), marginRatio: 0, initialBalance: user.initialBalance, realizedPnl: 0,
    }, positions: [], updatedAt: new Date().toISOString(),
  };
  if (result.account.totalMarginBalance > 0) result.account.marginRatio = result.account.totalMaintMargin / result.account.totalMarginBalance * 100;
  result.account.realizedPnl = result.account.totalWalletBalance - result.account.initialBalance;
  for (const item of account.positions || []) {
    const amount = number(item.positionAmt);
    if (!amount) continue;
    const extra = riskMap.get(`${item.symbol}|${item.positionSide}`) || {};
    const notional = number(item.notional), leverage = Math.trunc(number(item.leverage));
    const initialMargin = leverage > 0 ? Math.abs(notional) / leverage : 0;
    const pnl = number(item.unrealizedProfit ?? item.unRealizedProfit);
    result.positions.push({ symbol: item.symbol, positionSide: item.positionSide, positionAmt: amount, entryPrice: number(item.entryPrice), markPrice: number(extra.markPrice || item.markPrice), liquidationPrice: number(extra.liquidationPrice || item.liquidationPrice), unRealizedProfit: pnl, leverage, marginType: number(extra.isolatedMargin) > 0 ? 'isolated' : 'cross', isolatedMargin: number(extra.isolatedMargin), initialMargin, maintMargin: number(item.maintMargin), notionalValue: notional, roi: initialMargin ? pnl / initialMargin * 100 : 0, updateTime: item.updateTime });
  }
  return result;
}

async function redis(env, commands) {
  const url = envValue(env, 'UPSTASH_REDIS_REST_URL'), token = envValue(env, 'UPSTASH_REDIS_REST_TOKEN');
  if (!url || !token) return [];
  const response = await fetch(`${url}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' }, body: JSON.stringify(commands) });
  if (!response.ok) throw new Error(`Redis ${response.status}`);
  return response.json();
}

async function loadHistory(user, env) {
  const key = `hist:${user.slug}`;
  const cached = runtime.history.get(key);
  if (cached && Date.now() - cached.at < 60000) return cached.value;
  const data = await redis(env, [['LRANGE', key, '0', '-1']]);
  const raw = data?.[0]?.result;
  const value = Array.isArray(raw) ? raw.map((row) => { try { return JSON.parse(row); } catch { return null; } }).filter(Boolean) : [];
  runtime.history.set(key, { value, at: Date.now() });
  return value;
}

async function recordHistory(user, result, env) {
  const history = await loadHistory(user, env);
  const minute = new Date().toISOString().slice(0, 16);
  if (history.at(-1)?.time?.slice(0, 16) === minute) return;
  const entry = { time: new Date().toISOString(), balance: result.account.totalMarginBalance };
  history.push(entry); if (history.length > 43200) history.splice(0, history.length - 43200);
  runtime.history.set(`hist:${user.slug}`, { value: history, at: Date.now() });
  await redis(env, [['RPUSH', `hist:${user.slug}`, JSON.stringify(entry)], ['LTRIM', `hist:${user.slug}`, '-43200', '-1'], ['EXPIRE', `hist:${user.slug}`, '2592000']]);
}

async function assetLogos(env) {
  if (runtime.logos && Date.now() - runtime.logos.at < 86400000) return runtime.logos.value;
  try {
    const response = await fetch(LOGO_API);
    const body = await response.json(); const value = {};
    for (const item of body.data || []) value[String(item.asset).toUpperCase()] = item.logo;
    runtime.logos = { value, at: Date.now() }; return value;
  } catch { return runtime.logos?.value || {}; }
}

async function publicAPI(request, env) {
  const url = new URL(request.url), action = url.pathname.replace(/^\/api\/?/, '');
  const list = await users(env);
  if (action === 'users') {
    const value = await Promise.all(list.map(async (user) => ({ name: user.name, slug: user.slug, version: user.version, binanceLead: user.binanceLead, xLink: user.xLink, telegramLink: user.telegramLink, balance: runtime.positions.get(user.slug)?.result?.account?.totalMarginBalance || (await loadHistory(user, env)).at(-1)?.balance || 0 })));
    return json({ users: value });
  }
  const user = userFor(url, list);
  if (!user) return json({ error: '没有可用的用户配置' }, 400);
  if (action === 'positions') {
    const cached = runtime.positions.get(user.slug);
    if (cached && Date.now() - cached.at < 3000) return json(cached.result);
    const result = await positions(user);
    runtime.positions.set(user.slug, { result, at: Date.now() });
    if (envValue(env, 'UPSTASH_REDIS_REST_URL')) await recordHistory(user, result, env);
    return json(result);
  }
  if (action === 'balance-history') {
    let history = await loadHistory(user, env); if (!history.length) history = [{ time: new Date().toISOString(), balance: user.initialBalance }];
    const samples = Math.trunc(number(url.searchParams.get('samples')));
    if (samples > 1 && samples < history.length) history = Array.from({ length: samples }, (_, i) => history[Math.round(i * (history.length - 1) / (samples - 1))]);
    return json({ initial_balance: user.initialBalance, history });
  }
  if (action === 'closed-positions') {
    const data = await redis(env, [['GET', `closed-v3:${user.slug}`]]); let closed = [];
    try { closed = data?.[0]?.result ? JSON.parse(data[0].result) : []; } catch {}
    return json({ closed: Array.isArray(closed) ? closed : [], source: 'cloudflare-cache' });
  }
  if (action === 'asset-logo') {
    const asset = String(url.searchParams.get('asset') || '').toUpperCase(); const logo = (await assetLogos(env))[asset];
    return logo ? json({ logo }, 200, { 'Cache-Control': 'public, max-age=86400' }) : json({ error: '图标不存在' }, 404);
  }
  if (action === 'asset-logo-img') {
    const asset = String(url.searchParams.get('asset') || '').toUpperCase(); const logo = (await assetLogos(env))[asset];
    if (!logo) return new Response('', { status: 404 });
    let response = runtime.logoImages.get(asset);
    if (!response) { const upstream = await fetch(logo); if (!upstream.ok) return new Response('', { status: 502 }); response = new Response(await upstream.arrayBuffer(), { headers: { 'Content-Type': upstream.headers.get('content-type') || 'image/png', 'Cache-Control': 'public, max-age=86400' } }); runtime.logoImages.set(asset, response.clone()); }
    return new Response(await response.arrayBuffer(), { headers: response.headers });
  }
  return json({ error: '接口不存在' }, 404);
}

export async function liveAPI(request, env) {
  try { return await publicAPI(request, env); } catch (error) { console.error('[Live API]', error); return json({ error: error.status ? error.message : 'Live 服务暂时不可用，请稍后重试' }, error.status || 500); }
}
