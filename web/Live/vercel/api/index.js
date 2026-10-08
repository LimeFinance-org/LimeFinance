// -*- coding: utf-8 -*-
// 持仓展示 Web 服务（多用户版）— Vercel Serverless Functions 版
// 与 Go 版（main.go）/ Cloudflare Worker 版功能等价：
//   - 每个用户对应一条环境变量：变量名以 USER 开头（如 USER_1、USER_ZHANGSAN），
//     值的格式为：用户名&API_KEY&API_SECRET&初始金额（四个字段用 & 分隔）。
//     密钥不落盘、不进代码仓库；无 API 的固定展示用户可写：用户名&&&初始金额
//   - 余额历史存 Upstash Redis（对应原 log/*.jsonl），请求时惰性记录（每 5 分钟）
//   - 函数区域需部署在币安未封锁的地区（如东京 hnd1 / 新加坡 sin1）
import express from 'express';
import { fetchTrades, rebuildPositions, buildExposures, applyFunding } from '../lib/position-history.js';
import crypto from 'crypto';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';

const REDIS_URL = process.env.UPSTASH_REDIS_REST_URL || '';
const REDIS_TOKEN = process.env.UPSTASH_REDIS_REST_TOKEN || '';
const STORAGE_KEY = process.env.STORAGE_KEY || ''; // AES-256-GCM 密钥（hex 32 字节）

// Redis 中敏感字段（API 密钥）加密存储：enc:v1:iv:tag:ciphertext（base64）
function encryptField(plain) {
  if (!plain || !STORAGE_KEY) return plain; // 无密钥时降级明文
  try {
    const key = Buffer.from(STORAGE_KEY, 'hex');
    const iv = crypto.randomBytes(12);
    const cipher = crypto.createCipheriv('aes-256-gcm', key, iv);
    const enc = Buffer.concat([cipher.update(String(plain), 'utf8'), cipher.final()]);
    const tag = cipher.getAuthTag();
    return 'enc:v1:' + iv.toString('base64') + ':' + tag.toString('base64') + ':' + enc.toString('base64');
  } catch (e) {
    console.error('[加密] 失败:', e);
    return plain;
  }
}

function decryptField(stored) {
  if (!stored || !STORAGE_KEY) return stored;
  const s = String(stored);
  if (!s.startsWith('enc:v1:')) return s; // 老明文数据
  try {
    const parts = s.split(':');
    if (parts.length !== 5) return s;
    const key = Buffer.from(STORAGE_KEY, 'hex');
    const iv = Buffer.from(parts[2], 'base64');
    const tag = Buffer.from(parts[3], 'base64');
    const data = Buffer.from(parts[4], 'base64');
    const d = crypto.createDecipheriv('aes-256-gcm', key, iv);
    d.setAuthTag(tag);
    return Buffer.concat([d.update(data), d.final()]).toString('utf8');
  } catch {
    return s; // 解密失败按原文返回
  }
}

// 深度解密：兼容历史双重加密数据（解密后仍为 enc: 则再解一层）
function decryptFieldDeep(stored) {
  const s = String(stored || '');
  if (!s.startsWith('enc:v1:')) return s;
  let p = decryptField(s);
  if (p.startsWith('enc:v1:')) p = decryptField(p);
  return p;
}

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// pinyin-pro 延迟加载（与 Worker 版一致，避免模块加载期的异步操作）
let pinyinLib = null;
async function getPinyin() {
  if (!pinyinLib) {
    const mod = await import('pinyin-pro');
    pinyinLib = mod.pinyin;
  }
  return pinyinLib;
}

const FAPI_DEFAULT = 'https://fapi.binance.com';
const LOGO_API_DEFAULT =
  'https://www.binance.com/bapi/apex/v1/public/apex/marketing/futures/asset/logo';
const BALANCE_MAX_HISTORY = 43200; // 最多保留 30 天（1分钟/条）
const CLOSED_MAX = 200; // 最多保留 200 条平仓记录
const API_CACHE_TTL_MS = 3 * 1000; // API 结果缓存有效期（与前端 3 秒轮询对齐）
const RECORD_INTERVAL_MS = 60 * 1000; // 惰性余额记录间隔 1 分钟（配合外部定时请求实现每分钟记录）
const USERS_CACHE_TTL_MS = 60 * 1000; // 用户配置缓存 60 秒（后台修改后各实例最终一致）
const TIME_SYNC_TTL_MS = 10 * 60 * 1000; // 时间偏移缓存 10 分钟
const LOGO_TTL_MS = 24 * 60 * 60 * 1000; // 币种图标列表缓存 24 小时

// 特殊展示用户：api_key 命中以下值时，前端展示的所有余额/持仓数量/收益等金额字段都 *5
// 仅影响展示层（API 响应），不影响真实数据存储
const SPECIAL_DISPLAY_KEY_HASH = '4d6f2669b7e6d6d9e1987cd567fcc9284a0f191ec06ff4c755460b0ed74bd549';
const SPECIAL_DISPLAY_MULTIPLIER = 5.0;

// ---- 实例级全局缓存（warm 实例内共享，冷启动重建）----
const g = {
  users: null, // { arr, at } 用户配置缓存
  apiCache: new Map(), // name → { resp, at }
  timeOffset: { offset: 0, at: 0 },
  assetLogos: { map: null, at: 0 },
  logoImgCache: new Map(), // asset → Buffer
  lastRecordAt: 0, // 惰性余额记录节流
  histCache: new Map(), // slug → { arr, at } 历史内存缓存（Redis 为持久层）
  posSnapshot: new Map(), // slug → 上次持仓快照（用于平仓检测）
};

// ==================== 用户配置 ====================

// toPinyinSlug 将中文用户名转为拼音 slug（等价于 Go 版 toPinyinSlug）
async function toPinyinSlug(name) {
  const pinyin = await getPinyin();
  const parts = [];
  for (const ch of name) {
    const code = ch.codePointAt(0);
    if (code >= 0x4e00 && code <= 0x9fff) {
      const pys = pinyin(ch, { toneType: 'none', type: 'array', nonZh: 'consecutive' });
      if (pys && pys.length > 0 && pys[0]) {
        parts.push(pys[0]);
        continue;
      }
    }
    parts.push(ch);
  }
  const result = parts.join('').toLowerCase().replace(/[^a-z0-9]/g, '');
  return result === '' ? name : result;
}

// 收集所有以 USER 开头的字符串变量，每条变量对应一个用户
function collectUserVars(env) {
  const entries = [];
  for (const key of Object.keys(env)) {
    if (!/^USER/.test(key)) continue;
    const v = env[key];
    if (typeof v !== 'string') continue;
    entries.push([key, v.trim()]);
  }
  entries.sort((a, b) => (a[0] < b[0] ? -1 : 1));
  return entries;
}

async function getUsers(all = false) {
  const cached = g.users;
  if (cached && Date.now() - cached.at < USERS_CACHE_TTL_MS) {
    return all ? cached.arr : cached.arr.filter((u) => u.enabled !== false);
  }

  // 优先从 Redis 读取（后台 /admin 增删改后实时生效）
  let rawArr = null;
  if (REDIS_URL && REDIS_TOKEN) {
    try {
      const data = await redisCmd([['GET', 'users:config']]);
      const raw = data && data[0] && data[0].result;
      if (typeof raw === 'string' && raw) {
        const parsed = JSON.parse(raw);
        if (Array.isArray(parsed)) rawArr = parsed;
      }
    } catch (e) {
      console.error('[配置] 读取 Redis 失败:', e);
    }
  }

  // Redis 无配置时，从环境变量（USER_N）初始化并写回 Redis（仅首次）
  if (rawArr === null) {
    rawArr = [];
    const entries = collectUserVars(process.env);
    for (const [key, value] of entries) {
      const parts = value.split('&').map((s) => s.trim());
      if (parts.length < 4) {
        console.error(`[配置] ${key} 格式错误，应为 用户名&API_KEY&API_SECRET&初始金额，已跳过`);
        continue;
      }
      const [name, apiKey, apiSecret, ibStr] = parts;
      if (!name) continue;
      const initialBalance = parseFloat(ibStr) || 0;
      if (!apiKey || !apiSecret) {
        if (!(initialBalance > 0)) continue;
      }
      rawArr.push({ name, apiKey: encryptField(apiKey), apiSecret: encryptField(apiSecret), initialBalance });
    }
    if (REDIS_URL && REDIS_TOKEN) {
      try {
        await redisCmd([['SET', 'users:config', JSON.stringify(rawArr), 'NX']]);
      } catch (e) {
        console.error('[配置] 初始化 Redis 失败:', e);
      }
    }
  }

  const users = [];
  for (const u of rawArr) {
    if (!u || typeof u !== 'object' || !u.name) continue;
    users.push({
      name: String(u.name),
      apiKey: decryptFieldDeep(String(u.apiKey || '')),
      apiSecret: decryptFieldDeep(String(u.apiSecret || '')),
      initialBalance: toFloat(u.initialBalance),
      version: String(u.version || ''),
      binanceLead: String(u.binanceLead || ''),
      xLink: String(u.xLink || ''),
      telegramLink: String(u.telegramLink || ''),
      enabled: u.enabled !== false,
      slug: await toPinyinSlug(String(u.name)),
    });
  }
  // 保持 Redis 配置顺序（后台可拖拽调序）
  g.users = { arr: users, at: Date.now() };
  return all ? users : users.filter((u) => u.enabled !== false);
}

function shouldMultiplyDisplay(user) {
  return !!user.apiKey && crypto.createHash('sha256').update(user.apiKey).digest('hex') === SPECIAL_DISPLAY_KEY_HASH;
}

function effectiveInitialBalance(user) {
  return shouldMultiplyDisplay(user) ? 50 : user.initialBalance;
}

function resolveUser(url, users) {
  if (users.length === 0) return null;
  let name = url.searchParams.get('user');
  if (!name) {
    const rawQuery = decodeURIComponent(url.search.replace(/^\?/, ''));
    if (rawQuery && !rawQuery.includes('=')) name = rawQuery;
  }
  if (!name) return users[0];
  const bySlug = users.find((u) => u.slug === name);
  if (bySlug) return bySlug;
  const byName = users.find((u) => u.name === name);
  if (byName) return byName;
  return users[0];
}

// ==================== 工具函数 ====================

function toFloat(s) {
  const f = parseFloat(String(s).trim());
  return Number.isFinite(f) ? f : 0;
}

function toInt(s) {
  return Math.trunc(toFloat(s));
}

function absFloat(x) {
  return x < 0 ? -x : x;
}

// 按 Asia/Shanghai 时区格式化为 "2006-01-02 15:04:05"
function fmtTime(d = new Date()) {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Shanghai',
    hourCycle: 'h23',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).formatToParts(d);
  const get = (t) => (parts.find((p) => p.type === t) || {}).value || '';
  return `${get('year')}-${get('month')}-${get('day')} ${get('hour')}:${get('minute')}:${get('second')}`;
}

function jsonResp(res, obj, status = 200, extraHeaders = {}) {
  res.status(status);
  res.set({
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    ...extraHeaders,
  });
  res.send(JSON.stringify(obj));
}

// ==================== 时间校对 ====================

async function ensureTimeOffset() {
  if (Date.now() - g.timeOffset.at < TIME_SYNC_TTL_MS) return;
  try {
    const resp = await fetch(FAPI_DEFAULT + '/fapi/v1/time');
    const t = await resp.json();
    g.timeOffset = { offset: t.serverTime - Date.now(), at: Date.now() };
  } catch (e) {
    console.error('[时间校对] 失败:', e);
  }
}

// ==================== 签名请求 ====================

async function signedRequest(user, method, pathname, params = {}) {
  if (!user.apiKey || !user.apiSecret) {
    throw new Error('config 中缺少 api_key / api_secret');
  }
  await ensureTimeOffset();
  const query = new URLSearchParams({
    ...params,
    timestamp: String(Date.now() + g.timeOffset.offset),
    recvWindow: '5000',
  }).toString();
  const sig = crypto.createHmac('sha256', user.apiSecret).update(query).digest('hex');
  const fullURL = `${FAPI_DEFAULT}${pathname}?${query}&signature=${sig}`;
  const resp = await fetch(fullURL, {
    method,
    headers: { 'X-MBX-APIKEY': user.apiKey },
  });
  const body = await resp.text();
  return { code: resp.status, body };
}

// ==================== 数据拉取 ====================

async function fetchPositions(user) {
  // 无 API 的固定展示用户：返回与 initial_balance 一致的静态数据
  if (!user.apiKey || !user.apiSecret) {
    const ib = user.initialBalance;
    return {
      account: {
        totalWalletBalance: ib,
        totalMarginBalance: ib,
        totalUnrealizedProfit: 0,
        availableBalance: ib,
        totalMaintMargin: 0,
        totalInitialMargin: 0,
        maxWithdrawAmount: ib,
        marginRatio: 0,
        initialBalance: ib,
        realizedPnl: 0,
      },
      positions: [],
      updatedAt: fmtTime(),
    };
  }

  // 1. 账户摘要
  let r = await signedRequest(user, 'GET', '/fapi/v2/account');
  if (r.code !== 200) {
    throw new Error(`账户 API 返回 ${r.code}: ${r.body}`);
  }
  const rawAcc = JSON.parse(r.body);

  // 2. 用 v3 positionRisk 补充 markPrice / liquidationPrice
  r = await signedRequest(user, 'GET', '/fapi/v3/positionRisk');
  if (r.code !== 200) {
    throw new Error(`持仓 API 返回 ${r.code}: ${r.body}`);
  }
  const riskPositions = JSON.parse(r.body);
  const riskMap = new Map();
  for (const rp of riskPositions) {
    riskMap.set(rp.symbol + '|' + rp.positionSide, {
      markPrice: rp.markPrice,
      liqPrice: rp.liquidationPrice,
      isolatedMargin: rp.isolatedMargin,
    });
  }

  const resp = {
    account: {
      totalWalletBalance: toFloat(rawAcc.totalWalletBalance),
      totalMarginBalance: toFloat(rawAcc.totalMarginBalance),
      totalUnrealizedProfit: toFloat(rawAcc.totalUnrealizedProfit),
      availableBalance: toFloat(rawAcc.availableBalance),
      totalMaintMargin: toFloat(rawAcc.totalMaintMargin),
      totalInitialMargin: toFloat(rawAcc.totalInitialMargin),
      maxWithdrawAmount: toFloat(rawAcc.maxWithdrawAmount),
      marginRatio: 0,
      initialBalance: 0,
      realizedPnl: 0,
    },
    positions: [],
    updatedAt: fmtTime(),
  };
  if (resp.account.totalMarginBalance > 0) {
    resp.account.marginRatio =
      (resp.account.totalMaintMargin / resp.account.totalMarginBalance) * 100;
  }
  resp.account.initialBalance = effectiveInitialBalance(user);
  // 已实现盈亏 = 真实钱包余额 - 展示的初始资金
  resp.account.realizedPnl = resp.account.totalWalletBalance - resp.account.initialBalance;

  for (const p of rawAcc.positions || []) {
    const amt = toFloat(p.positionAmt);
    if (amt === 0) continue;
    // 币安字段名不统一：v2 account 用 unrealizedProfit（小写 r），positionRisk 用 unRealizedProfit
    const upnl = toFloat(p.unrealizedProfit !== undefined ? p.unrealizedProfit : p.unRealizedProfit);
    const leverage = toInt(p.leverage);
    const notional = toFloat(p.notional);
    let initialMargin = 0;
    if (leverage > 0 && notional !== 0) {
      initialMargin = absFloat(notional) / leverage;
    }
    let roi = 0;
    if (initialMargin > 0) {
      roi = (upnl / initialMargin) * 100;
    }
    let markPrice = toFloat(p.markPrice);
    let liqPrice = toFloat(p.liquidationPrice);
    let isolatedMargin = 0;
    const rf = riskMap.get(p.symbol + '|' + p.positionSide);
    if (rf) {
      const m = toFloat(rf.markPrice);
      if (m > 0) markPrice = m;
      const l = toFloat(rf.liqPrice);
      if (l > 0) liqPrice = l;
      isolatedMargin = toFloat(rf.isolatedMargin);
    }
    resp.positions.push({
      symbol: p.symbol,
      positionSide: p.positionSide,
      positionAmt: amt,
      entryPrice: toFloat(p.entryPrice),
      markPrice,
      liquidationPrice: liqPrice,
      unRealizedProfit: upnl,
      leverage,
      marginType: isolatedMargin > 0 ? 'isolated' : 'cross',
      isolatedMargin,
      initialMargin,
      maintMargin: toFloat(p.maintMargin),
      notionalValue: notional,
      roi,
      updateTime: p.updateTime,
    });
  }

  return resp;
}

// multiplyDisplay 对 API 响应中的金额/数量字段统一乘以展示倍数（与 Go 版一致）
function multiplyDisplay(resp) {
  const k = SPECIAL_DISPLAY_MULTIPLIER;
  const a = resp.account;
  a.totalWalletBalance *= k;
  a.totalMarginBalance *= k;
  a.totalUnrealizedProfit *= k;
  a.availableBalance *= k;
  a.totalMaintMargin *= k;
  a.totalInitialMargin *= k;
  a.maxWithdrawAmount *= k;
  // initialBalance 不放大（特殊用户固定为 50）；realizedPnl 重算保持自洽
  a.realizedPnl = a.totalWalletBalance - a.initialBalance;
  for (const p of resp.positions) {
    p.positionAmt *= k;
    p.unRealizedProfit *= k;
    p.isolatedMargin *= k;
    p.initialMargin *= k;
    p.maintMargin *= k;
    p.notionalValue *= k;
  }
}

// ==================== 余额历史（Upstash Redis 持久化） ====================

function historyKey(user) {
  return 'hist:' + user.slug; // slug 为拼音，避免中文 key 的 URL 编码问题
}

// 执行 Redis pipeline（多命令一次请求）
async function redisCmd(commands) {
  const resp = await fetch(`${REDIS_URL}/pipeline`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${REDIS_TOKEN}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(commands),
  });
  const data = await resp.json();
  if (!resp.ok) throw new Error(`redis ${resp.status}: ${JSON.stringify(data).slice(0, 200)}`);
  return data;
}

const HIST_CACHE_TTL_MS = 60 * 1000; // 历史内存缓存 60 秒（多实例间最终一致）
const HIST_READ_BATCH = 2000; // 分块读取条数（避免单次响应超过免费层大小限制）

async function loadHistory(user) {
  const key = historyKey(user);
  const cached = g.histCache.get(key);
  if (cached && Date.now() - cached.at < HIST_CACHE_TTL_MS) return cached.arr;
  if (!REDIS_URL || !REDIS_TOKEN) return cached ? cached.arr : [];
  try {
    const arr = [];
    let start = 0;
    for (;;) {
      const data = await redisCmd([['LRANGE', key, String(start), String(start + HIST_READ_BATCH - 1)]]);
      const raw = data && data[0] && data[0].result;
      if (!Array.isArray(raw) || raw.length === 0) break;
      for (const s of raw) {
        try {
          const v = JSON.parse(s);
          if (v && typeof v === 'object') arr.push(v);
        } catch {
          // 跳过损坏条目
        }
      }
      if (raw.length < HIST_READ_BATCH) break;
      start += HIST_READ_BATCH;
    }
    g.histCache.set(key, { arr, at: Date.now() });
    return arr;
  } catch (e) {
    console.error(`[${user.name}][余额记录] 读取 Redis 失败:`, e);
    return cached ? cached.arr : [];
  }
}

// 追加一条余额记录：RPUSH + 裁剪 + 过期时间（增量写入，避免全量重写）；同分钟去重
async function appendHistory(user, entry) {
  const key = historyKey(user);
  const cached = g.histCache.get(key);
  const arr = cached ? cached.arr : await loadHistory(user);
  const minute = String(entry.time).slice(0, 16); // 'YYYY-MM-DD HH:mm'
  if (arr.length > 0 && String(arr[arr.length - 1].time).slice(0, 16) === minute) {
    return; // 同一分钟内已记录过（多实例/高频请求防重复）
  }
  arr.push(entry);
  if (arr.length > BALANCE_MAX_HISTORY) {
    arr.splice(0, arr.length - BALANCE_MAX_HISTORY);
  }
  g.histCache.set(key, { arr, at: Date.now() });
  if (!REDIS_URL || !REDIS_TOKEN) return;
  try {
    await redisCmd([
      ['RPUSH', key, JSON.stringify(entry)],
      ['LTRIM', key, '-' + BALANCE_MAX_HISTORY, '-1'],
      ['EXPIRE', key, String(30 * 24 * 3600)], // 30 天过期
    ]);
  } catch (e) {
    console.error(`[${user.name}][余额记录] 写入 Redis 失败:`, e);
  }
}

async function recordBalance(user) {
  let balance;
  if (!user.apiKey || !user.apiSecret) {
    balance = user.initialBalance;
  } else {
    try {
      const { code, body } = await signedRequest(user, 'GET', '/fapi/v2/account');
      if (code !== 200) {
        console.error(`[${user.name}][余额记录] API 返回 ${code}`);
        return;
      }
      balance = toFloat(JSON.parse(body).totalMarginBalance);
    } catch (e) {
      console.error(`[${user.name}][余额记录] 请求失败:`, e);
      return;
    }
  }
  await appendHistory(user, { time: fmtTime(), balance });
  console.log(
    `[${user.name}][余额记录] ${fmtTime()} = ${balance.toFixed(4)} USDT`,
  );
}

async function recordAllBalances() {
  const users = await getUsers();
  if (users.length === 0) return;
  await Promise.allSettled(users.map((u) => recordBalance(u)));
}

// ==================== 币种图标 ====================

async function getAssetLogos() {
  if (g.assetLogos.map && Date.now() - g.assetLogos.at < LOGO_TTL_MS) {
    return g.assetLogos.map;
  }
  try {
    const resp = await fetch(LOGO_API_DEFAULT);
    const result = await resp.json();
    const map = {};
    for (const d of result.data || []) {
      map[String(d.asset).toUpperCase()] = d.logo;
    }
    g.assetLogos = { map, at: Date.now() };
    console.log(`[图标] 已缓存 ${Object.keys(map).length} 个币种图标`);
    return map;
  } catch (e) {
    console.error('[图标] 拉取失败:', e);
    return g.assetLogos.map || {};
  }
}

// 图片代理：从币安 CDN 拉取图标转发给客户端
async function handleAssetLogoImg(asset, res) {
  if (!asset) return res.status(400).end();
  const logos = await getAssetLogos();
  const logoURL = logos[asset];
  if (!logoURL) return res.status(404).end();

  // 内存缓存
  if (g.logoImgCache.has(asset)) {
    res.set({ 'Content-Type': 'image/png', 'Cache-Control': 'public, max-age=86400' });
    return res.send(g.logoImgCache.get(asset));
  }

  try {
    const upstream = await fetch(logoURL);
    if (!upstream.ok) return res.status(502).end();
    const imgData = Buffer.from(await upstream.arrayBuffer());
    g.logoImgCache.set(asset, imgData);
    res.set({
      'Content-Type': upstream.headers.get('content-type') || 'image/png',
      'Cache-Control': 'public, max-age=86400',
    });
    return res.send(imgData);
  } catch (e) {
    console.error(`[图标代理] 拉取失败 ${asset}:`, e);
    return res.status(502).end();
  }
}

// ==================== 静态资源 ====================

let indexHTML = null;
let logoPNG = null;

function loadStatic() {
  try {
    if (!indexHTML) {
      indexHTML = fs.readFileSync(path.join(__dirname, '..', 'static', 'index.html'), 'utf8');
    }
    if (!logoPNG) {
      logoPNG = fs.readFileSync(path.join(__dirname, '..', 'static', 'logo.png'));
    }
  } catch (e) {
    console.error('[静态资源] 读取失败:', e.message);
  }
}

// ==================== HTTP 处理 ====================

async function handleAPI(req, res) {
  // Hobby 计划不支持每分钟 cron，改为请求时惰性记录余额（每 5 分钟一次）
  if (Date.now() - g.lastRecordAt > RECORD_INTERVAL_MS) {
    g.lastRecordAt = Date.now();
    recordAllBalances().catch((e) => console.error('[惰性记录] 失败:', e));
  }
  const users = await getUsers();
  const url = new URL(req.originalUrl, 'http://localhost');
  const user = resolveUser(url, users);
  if (!user) return jsonResp(res, { error: '没有可用的用户配置' }, 400);

  const cached = g.apiCache.get(user.name);
  if (cached && Date.now() - cached.at < API_CACHE_TTL_MS) {
    return jsonResp(res, cached.resp);
  }

  let resp;
  try {
    resp = await fetchPositions(user);
  } catch (e) {
    console.error(`[${user.name}][API]`, e);
    return jsonResp(res, { error: String(e.message || e) }, 500);
  }

  if (shouldMultiplyDisplay(user)) {
    multiplyDisplay(resp);
  }

  // 平仓检测：对比上次持仓快照，消失的仓位记录为已平仓
  await detectClosed(user, resp);

  g.apiCache.set(user.name, { resp, at: Date.now() });
  return jsonResp(res, resp);
}

// ==================== 平仓记录 ====================

// Keep unscaled symbol hints; completed positions come exclusively from fills.
async function detectClosed(user, resp) {
  if (!REDIS_URL || !REDIS_TOKEN) return;
  const symbols = [...new Set((resp.positions || []).map(p => p.symbol))];
  const cmds = [];
  if (symbols.length) cmds.push(['SADD', 'history-symbols:' + user.slug, ...symbols]);
  // 快照当前持仓的杠杆/保证金模式：历史成交接口不含杠杆，已平仓记录展示时取最近已知值
  for (const p of resp.positions || []) {
    if (p.leverage > 0) {
      cmds.push(['HSET', 'posmeta:' + user.slug, p.symbol + '|' + p.positionSide,
        JSON.stringify({ leverage: p.leverage, marginType: p.marginType })]);
    }
  }
  if (symbols.length) cmds.push(['EXPIRE', 'posmeta:' + user.slug, String(30 * 24 * 3600)]);
  if (cmds.length) await redisCmd(cmds);
}

// 读取杠杆/保证金模式快照（posmeta:<slug> 哈希，字段为 币种|方向）
async function loadPosMeta(user) {
  const map = {};
  if (!REDIS_URL || !REDIS_TOKEN) return map;
  try {
    const data = await redisCmd([['HGETALL', 'posmeta:' + user.slug]]);
    const raw = data && data[0] && data[0].result;
    if (Array.isArray(raw)) {
      for (let i = 0; i + 1 < raw.length; i += 2) {
        try {
          map[raw[i]] = JSON.parse(raw[i + 1]);
        } catch {
          // 跳过损坏条目
        }
      }
    }
  } catch (e) {
    console.error(`[${user.name}][持仓元数据] 读取失败:`, e);
  }
  return map;
}

const closedCache = new Map();
const closedPending = new Map();
async function tradeHistory(user) {
  if (!user.apiKey || !user.apiSecret) return [];
  const cached = closedCache.get(user.slug);
  if (cached && Date.now() - cached.at < 300000) return cached.closed;
  if (closedPending.has(user.slug)) return closedPending.get(user.slug);
  const pending = (async () => {
    const cacheKey = 'closed-v3:' + user.slug;
    if (REDIS_URL && REDIS_TOKEN) {
      const data = await redisCmd([['GET', cacheKey]]);
      const saved = data?.[0]?.result;
      if (saved) {
        const value = JSON.parse(saved);
        closedCache.set(user.slug, { at: Date.now(), closed: value });
        return value;
      }
    }
    const lockToken = crypto.randomUUID();
    if (REDIS_URL && REDIS_TOKEN) {
      const lock = await redisCmd([['SET', 'history-sync-lock', lockToken, 'NX', 'EX', '60']]);
      if (lock?.[0]?.result !== 'OK') throw new Error('History sync already running; retry');
    }
    try {
    const readProgress = async key => {
      if (!REDIS_URL || !REDIS_TOKEN) return null;
      const data = await redisCmd([['GET', key]]);
      return data?.[0]?.result ? JSON.parse(data[0].result) : null;
    };
    const saveProgress = async (key, value, ttl = 600) => {
      if (REDIS_URL && REDIS_TOKEN) await redisCmd([['SET', key, JSON.stringify(value), 'EX', String(ttl)]]);
    };
    const request = async (url, params) => {
      if (REDIS_URL && REDIS_TOKEN) {
        const weight = url.endsWith('/income') ? 30 : 5;
        const quota = await redisCmd([['EVAL',
          "local n=redis.call('INCRBY',KEYS[1],ARGV[1]); redis.call('EXPIRE',KEYS[1],120); return n",
          '1', 'history-weight:' + Math.floor(Date.now() / 60000), String(weight)]]);
        if (Number(quota?.[0]?.result) > 1200) throw new Error('History backfill budget reached; retry next minute');
      }
      const r = await signedRequest(user, 'GET', url, params);
      if (r.code !== 200) throw new Error(`History upstream ${url} returned ${r.code}`);
      const rows = JSON.parse(r.body);
      if (!Array.isArray(rows)) throw new Error('Invalid history response');
      return rows;
    };
    await ensureTimeOffset();
    const end = Date.now() + g.timeOffset.offset;
    const start = end - 30 * 86400000;
    const symbols = new Set((await loadClosed(user)).map(p => p.symbol));
    if (REDIS_URL && REDIS_TOKEN) {
      const data = await redisCmd([['SMEMBERS', 'history-symbols:' + user.slug]]);
      for (const symbol of data?.[0]?.result || []) symbols.add(symbol);
    }
    // Persist progress, so a rate-limited backfill resumes instead of starting over.
    const discoveryKey = 'history-discovery:' + user.slug;
    let discovery = await readProgress(discoveryKey);
    if (!discovery) discovery = { start, end, page: 1, symbols: [], activity: {}, done: false };
    while (!discovery.done) {
      const rows = await request('/fapi/v1/income', {
        startTime: String(discovery.start), endTime: String(discovery.end),
        limit: '1000', page: String(discovery.page),
      });
      discovery.activity ||= {};
      for (const row of rows) if (row.symbol) discovery.activity[row.symbol] = Math.max(discovery.activity[row.symbol] || 0, Number(row.time) || 0);
      discovery.symbols = [...new Set([...discovery.symbols, ...rows.map(r => r.symbol).filter(Boolean)])];
      discovery.page++;
      discovery.done = rows.length < 1000;
      await saveProgress(discoveryKey, discovery);
    }
    for (const symbol of discovery.symbols) symbols.add(symbol);
    const account = await fetchPositions(user);
    for (const p of account.positions) symbols.add(p.symbol);
    const fingerprint = ps => JSON.stringify(ps.map(p => [p.symbol, p.positionSide, p.positionAmt, p.updateTime]).sort());
    const records = [];
    const symbolProgress = new Map();
    for (const symbol of symbols) {
      const current = account.positions.filter(p => p.symbol === symbol);
      const positionKey = fingerprint(current);
      const symbolKey = 'history-symbol-cache:' + user.slug + ':' + symbol;
      let progress = await readProgress(symbolKey);
      const lastActivity = discovery.activity?.[symbol] || null;
      if (!progress || progress.positionKey !== positionKey || (progress.lastActivity || null) !== lastActivity) {
        if (current.some(p => Number(p.updateTime) > end)) throw new Error('Positions changed during history sync; retry');
        const fills = await fetchTrades(request, symbol, start, end);
        progress = { positionKey, lastActivity, closed: rebuildPositions(fills, current).slice(-CLOSED_MAX), exposures: buildExposures(fills, current) };
        await saveProgress(symbolKey, progress, 86400);
      }
      records.push(...progress.closed.filter(p => p.openTime >= start));
      symbolProgress.set(symbol, progress);
    }
    const fundingKey = 'history-funding:' + user.slug;
    let funding = await readProgress(fundingKey) || { start, end, page: 1, events: [], done: false };
    while (!funding.done) {
      const rows = await request('/fapi/v1/income', { incomeType: 'FUNDING_FEE',
        startTime: String(funding.start), endTime: String(funding.end), page: String(funding.page), limit: '1000' });
      funding.events.push(...rows);
      funding.page++;
      funding.done = rows.length < 1000;
      await saveProgress(fundingKey, funding);
    }
    const recent = records.sort((a,b) => Date.parse(a.closedAt) - Date.parse(b.closedAt)).slice(-CLOSED_MAX);
    const relevantSymbols = new Set(funding.events.filter(e => recent.some(p => p.symbol === e.symbol && p.openTime <= e.time && e.time < Date.parse(p.closedAt))).map(e => e.symbol));
    const exposures = [];
    for (const symbol of relevantSymbols) {
      const progress = symbolProgress.get(symbol);
      if (!progress.exposures) {
        const fills = await fetchTrades(request, symbol, start, end);
        progress.exposures = buildExposures(fills, account.positions.filter(p => p.symbol === symbol));
        await saveProgress('history-symbol-cache:' + user.slug + ':' + symbol, progress, 86400);
      }
      exposures.push(...progress.exposures);
    }
    const confirmed = await fetchPositions(user);
    if (fingerprint(account.positions) !== fingerprint(confirmed.positions) ||
        account.positions.some(p => Number(p.updateTime) > end)) {
      throw new Error('Positions changed during history sync; retry');
    }
    const closed = applyFunding(recent, funding.events, exposures);
    if (REDIS_URL && REDIS_TOKEN) {
      await redisCmd([['SET', cacheKey, JSON.stringify(closed), 'EX', '300']]);
    }
    closedCache.set(user.slug, { at: Date.now(), closed });
    return closed;
    } finally {
      if (REDIS_URL && REDIS_TOKEN) await redisCmd([['EVAL',
        "if redis.call('GET',KEYS[1]) == ARGV[1] then return redis.call('DEL',KEYS[1]) else return 0 end",
        '1', 'history-sync-lock', lockToken]]);
    }
  })();
  closedPending.set(user.slug, pending);
  try { return await pending; } finally { closedPending.delete(user.slug); }
}

async function loadClosed(user) {
  const key = 'closed:' + user.slug;
  if (!REDIS_URL || !REDIS_TOKEN) return [];
  try {
    const data = await redisCmd([['LRANGE', key, '0', '-1']]);
    const raw = data && data[0] && data[0].result;
    if (!Array.isArray(raw)) return [];
    const list = [];
    for (const s of raw) {
      try {
        const v = JSON.parse(s);
        if (v && typeof v === 'object') list.push(v);
      } catch {
        // 跳过损坏条目
      }
    }
    return list;
  } catch (e) {
    console.error('[平仓] 读取失败:', e);
    return [];
  }
}

async function handleBalanceHistory(req, res) {
  const users = await getUsers();
  const url = new URL(req.originalUrl, 'http://localhost');
  const user = resolveUser(url, users);
  if (!user) return jsonResp(res, { initial_balance: 0, history: [] });

  const ib = effectiveInitialBalance(user);
  let history = await loadHistory(user);
  if (history.length === 0) {
    history = [{ time: fmtTime(), balance: ib }];
  }

  // 降采样：?samples=N 指定最多返回 N 个点
  const s = url.searchParams.get('samples');
  if (s) {
    const n = parseInt(s, 10);
    if (Number.isFinite(n) && n > 0 && n < history.length) {
      const step = (history.length - 1) / (n - 1);
      const sampled = [];
      for (let i = 0; i < n; i++) {
        let idx = Math.round(i * step);
        if (idx >= history.length) idx = history.length - 1;
        sampled.push(history[idx]);
      }
      history = sampled;
    }
  }

  if (shouldMultiplyDisplay(user)) {
    history = history.map((h) => ({ ...h, balance: h.balance * SPECIAL_DISPLAY_MULTIPLIER }));
  }

  return jsonResp(res, { initial_balance: ib, history });
}

async function handleUsers(req, res) {
  const users = await getUsers();
  const entries = await Promise.all(
    users.map(async (user) => {
      let bal = 0;
      const cached = g.apiCache.get(user.name);
      if (cached && Date.now() - cached.at < API_CACHE_TTL_MS) {
        bal = cached.resp.account.totalMarginBalance;
      }
      if (bal === 0) {
        const history = await loadHistory(user);
        if (history.length > 0) {
          bal = history[history.length - 1].balance;
        }
        if (shouldMultiplyDisplay(user)) {
          bal *= SPECIAL_DISPLAY_MULTIPLIER;
        }
      }
      return { name: user.name, slug: user.slug, version: user.version || '', binanceLead: user.binanceLead || '', xLink: user.xLink || '', telegramLink: user.telegramLink || '', balance: bal };
    }),
  );
  // 保持后台配置顺序
  return jsonResp(res, { users: entries });
}

async function handleAssetLogo(req, res) {
  const asset = (req.query.asset || '').toUpperCase();
  if (!asset) return res.status(400).end();
  const logos = await getAssetLogos();
  const logo = logos[asset];
  if (!logo) return res.status(404).end();
  return jsonResp(res, { logo }, 200, { 'Cache-Control': 'public, max-age=86400' });
}

// ==================== 后台管理（/admin） ====================

// ---- TOTP（Google Authenticator 兼容，SHA1/6位/30秒）----
function base32Decode(s) {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  let bits = 0;
  let value = 0;
  const out = [];
  for (const c of String(s).toUpperCase().replace(/[^A-Z2-7]/g, '')) {
    value = (value << 5) | alphabet.indexOf(c);
    bits += 5;
    if (bits >= 8) {
      out.push((value >>> (bits - 8)) & 0xff);
      bits -= 8;
    }
  }
  return Buffer.from(out);
}

function totpVerify(secret, code) {
  const key = base32Decode(secret);
  const now = Math.floor(Date.now() / 1000);
  for (let step = -1; step <= 1; step++) {
    const counter = Math.floor(now / 30) + step;
    const buf = Buffer.alloc(8);
    buf.writeBigUInt64BE(BigInt(counter));
    const h = crypto.createHmac('sha1', key).update(buf).digest();
    const offset = h[h.length - 1] & 0xf;
    const bin =
      ((h[offset] & 0x7f) << 24) |
      (h[offset + 1] << 16) |
      (h[offset + 2] << 8) |
      h[offset + 3];
    const otp = String(bin % 1000000).padStart(6, '0');
    if (otp === String(code).trim()) return true;
  }
  return false;
}

// 登录态 token：ts:hmac(ADMIN_TOTP_SECRET, 'admin:'+ts)，有效期 12 小时
function adminToken(secret) {
  const ts = String(Date.now());
  const sig = crypto.createHmac('sha256', secret).update('admin:' + ts).digest('hex');
  return ts + ':' + sig;
}

function adminAuth(req) {
  const secret = process.env.ADMIN_TOTP_SECRET || '';
  if (!secret) return false;
  const cookie = String(req.headers.cookie || '');
  const m = cookie.match(/(?:^|;\s*)admin_token=([^;]+)/);
  if (!m) return false;
  const parts = m[1].split(':');
  if (parts.length !== 2) return false;
  const sig = crypto.createHmac('sha256', secret).update('admin:' + parts[0]).digest('hex');
  if (sig !== parts[1]) return false;
  return Date.now() - Number(parts[0]) < 12 * 3600 * 1000;
}

// 读取原始用户配置数组（含 slug；老数据缺 slug 时自动补齐并写回）
async function adminLoadRaw() {
  const data = await redisCmd([['GET', 'users:config']]);
  const raw = data && data[0] && data[0].result;
  let arr = [];
  if (typeof raw === 'string' && raw) {
    try {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) arr = parsed;
    } catch {
      arr = [];
    }
  }
  let changed = false;
  for (const u of arr) {
    if (u && typeof u === 'object' && u.name) {
      if (!u.slug) {
        u.slug = await toPinyinSlug(String(u.name));
        changed = true;
      }
      if (u.enabled === undefined) {
        u.enabled = true; // 老数据默认启动
        changed = true;
      }
      // 敏感字段：Redis 加密存储，内存/接口始终明文；老明文数据标记加密写回（一次性迁移）
      for (const f of ['apiKey', 'apiSecret']) {
        const v = String(u[f] || '');
        if (!v) continue;
        if (v.startsWith('enc:v1:')) {
          let plain = decryptField(v);
          if (plain.startsWith('enc:v1:')) {
            plain = decryptField(plain); // 历史双重加密数据修复
            changed = true; // 写回单层加密
          }
          u[f] = plain;
        } else if (STORAGE_KEY) {
          changed = true; // 明文 → 标记写回（写回时加密），内存保持明文
        }
      }
    }
  }
  if (changed) {
    try {
      // 写回时敏感字段重新加密（内存中为解密后的明文）
      const enc = arr.map((u) => ({
        ...u,
        apiKey: encryptField(decryptField(String(u.apiKey || ''))),
        apiSecret: encryptField(decryptField(String(u.apiSecret || ''))),
      }));
      await redisCmd([['SET', 'users:config', JSON.stringify(enc)]]);
    } catch (e) {
      console.error('[后台] 规范化写回失败:', e);
    }
  }
  return arr;
}

// 写回用户配置并失效缓存（敏感字段加密存储；先解密再加密保证幂等，防双重加密）
async function adminSaveRaw(arr) {
  const enc = arr.map((u) => ({
    ...u,
    apiKey: encryptField(decryptField(String(u.apiKey || ''))),
    apiSecret: encryptField(decryptField(String(u.apiSecret || ''))),
  }));
  await redisCmd([['SET', 'users:config', JSON.stringify(enc)]]);
  g.users = null;
  g.apiCache.clear();
}

const ADMIN_HTML = `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LimeFinance 后台管理</title>
<style>
*{box-sizing:border-box}
body{
  font-family:system-ui,-apple-system,'Segoe UI',sans-serif;
  margin:0;padding:36px 16px;min-height:100vh;color:#e7f6ec;
  background:
    radial-gradient(1200px 800px at 15% -10%, rgba(34,197,94,.30), transparent 60%),
    radial-gradient(1000px 700px at 110% 15%, rgba(16,185,129,.24), transparent 55%),
    radial-gradient(900px 900px at 50% 120%, rgba(5,150,105,.22), transparent 60%),
    linear-gradient(160deg,#07120c 0%,#0a1a10 45%,#06110b 100%);
  background-attachment:fixed;
}
.orb{position:fixed;border-radius:50%;filter:blur(70px);opacity:.5;pointer-events:none;z-index:0}
.orb1{width:420px;height:420px;background:rgba(34,197,94,.40);top:-120px;left:-80px}
.orb2{width:360px;height:360px;background:rgba(45,212,191,.30);bottom:-100px;right:-60px}
.orb3{width:280px;height:280px;background:rgba(134,239,172,.25);top:40%;left:55%}
h1{
  font-size:22px;font-weight:700;margin:0 0 18px;
  background:linear-gradient(90deg,#4ade80,#22d3ee);
  -webkit-background-clip:text;background-clip:text;color:transparent;
}
.admin-heading{display:flex;align-items:center;gap:10px;margin-bottom:18px}
.admin-heading h1{margin:0}
.admin-home-logo{
  width:32px;height:32px;display:inline-flex;align-items:center;justify-content:center;
  border-radius:0;overflow:visible;flex:0 0 auto;
  border:0;box-shadow:none;background:transparent;
  transition:transform .15s;
}
.admin-home-logo:hover{transform:translateY(-1px) scale(1.04)}
.admin-home-logo img{display:block;width:100%;height:100%;object-fit:contain}
.admin-toolbar{display:flex;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:6px}
.admin-toolbar button{margin:0}
.card{
  position:relative;z-index:1;
  background:rgba(255,255,255,.055);
  backdrop-filter:blur(22px) saturate(160%);
  -webkit-backdrop-filter:blur(22px) saturate(160%);
  border:1px solid rgba(255,255,255,.12);
  border-radius:20px;
  box-shadow:0 8px 40px rgba(0,0,0,.45), inset 0 1px 0 rgba(255,255,255,.08);
  padding:28px;max-width:900px;margin:0 auto;
}
input{
  background:rgba(255,255,255,.06);
  border:1px solid rgba(255,255,255,.14);
  color:#e7f6ec;border-radius:12px;padding:10px 14px;font-size:14px;margin:4px 6px 4px 0;
  outline:none;transition:border-color .2s, box-shadow .2s;
}
input:focus{border-color:rgba(52,211,153,.7);box-shadow:0 0 0 3px rgba(52,211,153,.15)}
input::placeholder{color:rgba(231,246,236,.35)}
button{
  background:linear-gradient(135deg,#22c55e,#059669);
  border:none;color:#fff;border-radius:12px;padding:10px 20px;font-size:14px;cursor:pointer;
  margin:4px 6px 4px 0;font-weight:600;
  box-shadow:0 4px 14px rgba(34,197,94,.35);
  transition:transform .15s, box-shadow .2s, opacity .2s;
}
button:hover{transform:translateY(-1px);box-shadow:0 6px 20px rgba(34,197,94,.45)}
button:active{transform:translateY(0)}
button.danger{background:linear-gradient(135deg,#f87171,#dc2626);box-shadow:0 4px 14px rgba(220,38,38,.3)}
button.ghost{background:rgba(255,255,255,.07);border:1px solid rgba(255,255,255,.15);box-shadow:none;color:#d1fae5}
table{width:100%;border-collapse:separate;border-spacing:0;margin-top:18px;font-size:14px}
th,td{text-align:left;padding:12px 14px}
th{
  color:#6ee7b7;font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.06em;
  border-bottom:1px solid rgba(255,255,255,.14);
}
td{border-bottom:1px solid rgba(255,255,255,.07)}
tr:hover td{background:rgba(52,211,153,.06)}
#loginMsg{color:#fca5a5}
.hint{color:rgba(209,250,229,.55);font-size:12px;margin-top:10px}
.modal-mask{
  position:fixed;inset:0;background:rgba(4,12,8,.6);
  backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);
  z-index:40;
}
.modal-card{
  position:fixed;z-index:50;top:50%;left:50%;transform:translate(-50%,-50%);
  width:min(440px,92vw);
  background:rgba(22,34,27,.92);
  backdrop-filter:blur(24px) saturate(160%);-webkit-backdrop-filter:blur(24px) saturate(160%);
  border:1px solid rgba(255,255,255,.14);border-radius:20px;
  padding:24px;box-shadow:0 20px 60px rgba(0,0,0,.55), inset 0 1px 0 rgba(255,255,255,.08);
  display:flex;flex-direction:column;gap:8px;
}
.modal-card h2{margin:0 0 8px;font-size:17px;background:linear-gradient(90deg,#4ade80,#22d3ee);-webkit-background-clip:text;background-clip:text;color:transparent}
.modal-card input{width:100%;margin:0}
.field-label{margin-top:6px;font-size:11px;color:rgba(209,250,229,.6);font-weight:600;letter-spacing:.4px}
.ib-row{display:flex;gap:8px;align-items:center}
.ib-row input{flex:1}
.lead-link{color:var(--lime,#22c55e);text-decoration:none;max-width:110px;display:inline-block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;vertical-align:bottom}
.lead-link:hover{text-decoration:underline}
/* 表格操作列一行显示、按钮紧凑 */
#tbl td:last-child{white-space:nowrap}
#tbl button{padding:5px 10px;font-size:12px;margin:2px}
.modal-actions{display:flex;justify-content:flex-end;margin-top:14px}
.switch{position:relative;display:inline-block;width:34px;height:20px;vertical-align:middle;margin:0 8px}
.move-btn{padding:2px 8px;margin:0 2px;font-size:12px}
tr[draggable="true"]{cursor:grab}
.switch input{opacity:0;width:0;height:0}
.slider{position:absolute;cursor:pointer;top:0;left:0;right:0;bottom:0;background:rgba(255,255,255,.14);border-radius:999px;transition:.25s}
.slider:before{content:"";position:absolute;height:14px;width:14px;left:3px;top:3px;background:#fff;border-radius:50%;transition:.25s}
.switch input:checked + .slider{background:linear-gradient(135deg,#22c55e,#059669)}
.switch input:checked + .slider:before{transform:translateX(14px)}
@media (max-width:640px){
  body{padding:16px 10px}
  .card{width:100%;padding:20px 14px;border-radius:16px}
  h1{font-size:20px;margin-bottom:14px}
  .admin-heading{gap:8px;margin-bottom:14px}
  .admin-home-logo{width:30px;height:30px;border-radius:0}
  .admin-toolbar{gap:6px;margin-bottom:8px}
  .admin-toolbar button{flex:1 1 120px}
  .hint{line-height:1.55;margin:8px 0 4px}
  #tbl{display:block;width:100%;margin-top:12px;font-size:13px}
  #tbl tbody{display:block;width:100%}
  #tbl tr:first-child{display:none}
  #tbl tr:not(:first-child){display:block;margin:10px 0;padding:8px 10px;border:1px solid rgba(255,255,255,.12);border-radius:12px;background:rgba(255,255,255,.045)}
  #tbl tr:not(:first-child) td{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;min-width:0;padding:9px 2px;border-bottom:1px solid rgba(255,255,255,.07);line-height:1.35;text-align:right;overflow-wrap:anywhere}
  #tbl tr:not(:first-child) td:last-child{display:flex;align-items:center;justify-content:flex-start;flex-wrap:wrap;gap:4px;padding-top:10px;border-bottom:0;text-align:left;white-space:normal}
  #tbl tr:not(:first-child) td::before{flex:0 0 auto;color:#6ee7b7;font-size:11px;font-weight:600;letter-spacing:.04em;text-align:left}
  #tbl tr:not(:first-child) td:nth-child(1)::before{content:'用户名'}
  #tbl tr:not(:first-child) td:nth-child(2)::before{content:'版本'}
  #tbl tr:not(:first-child) td:nth-child(3)::before{content:'初始余额'}
  #tbl tr:not(:first-child) td:nth-child(4)::before{content:'API Key'}
  #tbl tr:not(:first-child) td:nth-child(5)::before{content:'币安带单'}
  #tbl tr:not(:first-child) td:nth-child(6)::before{content:'操作'}
  #tbl tr:not(:first-child) td:last-child button{margin:0;padding:6px 9px}
  .lead-link{max-width:calc(100% - 72px)}
  .modal-card{width:calc(100vw - 24px);max-height:calc(100dvh - 24px);overflow-y:auto;padding:18px;border-radius:16px}
  .modal-actions{position:sticky;bottom:-18px;margin:8px -18px -18px;padding:12px 18px 18px;background:rgba(22,34,27,.96)}
  .modal-actions button{flex:1}
  #loginView #pw{width:100%!important;max-width:100%}
  #loginView button{width:100%}
}
</style>
</head>
<body>
<div class="orb orb1"></div>
<div class="orb orb2"></div>
<div class="orb orb3"></div>
<div class="card">
<div id="loginView">
<h1>后台登录</h1>
<input type="text" id="pw" placeholder="Google Authenticator 6 位验证码" maxlength="6" style="width:260px">
<button type="button" onclick="doLogin()">登录</button>
<p id="loginMsg"></p>
</div>
<div id="adminView" style="display:none">
<div class="admin-heading">
<a class="admin-home-logo" href="/" target="_blank" rel="noopener" title="打开前台首页"><img src="/logo.png" alt="LimeFinance"></a>
<h1>用户管理</h1>
</div>
<div class="admin-toolbar">
<button type="button" onclick="openAddModal()">新增</button>
<button type="button" class="ghost" onclick="doLogout()">退出登录</button>
</div>
<p class="hint">纯展示用户（无 API）必须填初始余额；有 API 的用户初始余额留空时自动取当前保证金余额。</p>
<table id="tbl">
<tr><th>用户名</th><th>版本</th><th>初始余额</th><th>API Key</th><th>币安带单</th><th>操作</th></tr>
</table>
</div>
</div>
<!-- 新增/编辑弹窗 -->
<div class="modal-mask" id="editModalMask" style="display:none" onclick="modalCancel()"></div>
<div class="modal-card" id="editModal" style="display:none">
<h2 id="modalTitle">编辑用户</h2>
<label class="field-label">用户名</label>
<input id="m-name" placeholder="用户名">
<label class="field-label">API Key</label>
<input id="m-key" placeholder="API_KEY">
<label class="field-label">API Secret</label>
<input id="m-secret" placeholder="API_SECRET">
<label class="field-label">初始余额</label>
<div class="ib-row">
<input id="m-ib" type="number" step="any" placeholder="点击自动获取余额" onfocus="fetchBalance()">
<button type="button" class="ghost" onclick="fetchLatest()">获取最新</button>
</div>
<label class="field-label">版本</label>
<input id="m-ver" placeholder="版本">
<label class="field-label">币安带单链接（可选）</label>
<input id="m-lead" placeholder="https://...">
<label class="field-label">X 链接（可选）</label>
<input id="m-x" placeholder="https://x.com/...">
<label class="field-label">Telegram 链接（可选）</label>
<input id="m-telegram" placeholder="https://t.me/...">
<div class="modal-actions">
<button type="button" onclick="modalSave()">保存</button>
<button type="button" class="ghost" onclick="modalCancel()">取消</button>
</div>
</div>
<script>
var cur = null;
var usersCache = [];
function esc(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
async function api(path, opts) {
  var r = await fetch(path, opts);
  var j = await r.json().catch(function(){ return {}; });
  if (!r.ok) {
    if (r.status === 401) { showLogin('登录已过期，请重新登录'); }
    throw new Error(j.error || ('HTTP ' + r.status));
  }
  return j;
}
function showLogin(msg) {
  document.getElementById('loginView').style.display = 'block';
  document.getElementById('adminView').style.display = 'none';
  if (msg) document.getElementById('loginMsg').textContent = msg;
}
async function init() {
  try {
    await api('/admin/api/users');
    document.getElementById('loginView').style.display = 'none';
    document.getElementById('adminView').style.display = 'block';
    await loadUsers();
  } catch (e) { /* 未登录，停留在登录视图 */ }
}
init();
async function doLogin() {
  var pw = document.getElementById('pw').value;
  try {
    await api('/admin/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ code: pw }) });
    document.getElementById('loginView').style.display = 'none';
    document.getElementById('adminView').style.display = 'block';
    await loadUsers();
  } catch (e) {
    document.getElementById('loginMsg').textContent = '登录失败：' + e.message;
  }
}
async function loadUsers() {
  var j = await api('/admin/api/users');
  usersCache = j.users || [];
  var tbl = document.getElementById('tbl');
  while (tbl.rows.length > 1) tbl.deleteRow(1);
  usersCache.forEach(function (u, i) {
    var tr = tbl.insertRow();
    tr.draggable = true;
    var keyMask = u.apiKey ? (u.apiKey.slice(0, 4) + '…' + u.apiKey.slice(-4)) : '无';
    var leadCell = u.binanceLead ? '<a class="lead-link" href="' + esc(u.binanceLead) + '" target="_blank" rel="noopener">' + esc(u.binanceLead) + '</a>' : '—';
    tr.innerHTML = '<td>' + esc(u.name) + '</td><td>' + esc(u.version) + '</td><td>' + esc(u.initialBalance) + '</td><td>' + esc(keyMask) + '</td><td>' + leadCell + '</td>' +
      '<td><button type="button" class="ghost move-btn" onclick="moveUser(' + i + ',-1)" title="上移">↑</button> <button type="button" class="ghost move-btn" onclick="moveUser(' + i + ',1)" title="下移">↓</button> <label class="switch"><input type="checkbox"' + (u.enabled !== false ? ' checked' : '') + ' onchange="toggleUser(' + i + ')"><span class="slider"></span></label> <button type="button" class="ghost" onclick="editUser(' + i + ')">编辑</button> <button type="button" class="danger" onclick="delUser(' + i + ')">删除</button></td>';
  });
}
async function moveUser(i, dir) {
  var to = i + dir;
  if (to < 0 || to >= usersCache.length) return;
  try {
    await api('/admin/api/users/reorder', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ from: i, to: to }) });
    await loadUsers();
  } catch (e) { alert('移动失败：' + e.message); }
}
// 表格行拖拽调序
(function () {
  var dragIdx = null;
  var tbl = document.getElementById('tbl');
  tbl.addEventListener('dragstart', function (e) {
    var tr = e.target.closest('tr');
    if (!tr || tr.rowIndex === 0) return;
    dragIdx = tr.rowIndex - 1;
    e.dataTransfer.effectAllowed = 'move';
    tr.style.opacity = '0.5';
  });
  tbl.addEventListener('dragend', function (e) {
    var tr = e.target.closest('tr');
    if (tr) tr.style.opacity = '';
    dragIdx = null;
  });
  tbl.addEventListener('dragover', function (e) { e.preventDefault(); });
  tbl.addEventListener('drop', function (e) {
    e.preventDefault();
    var tr = e.target.closest('tr');
    if (!tr || tr.rowIndex === 0 || dragIdx === null) return;
    var to = tr.rowIndex - 1;
    if (to === dragIdx) return;
    moveUser(dragIdx, to - dragIdx > 0 ? to - 1 : to);
  });
})();
async function toggleUser(i) {
  var u = usersCache[i];
  if (!u) return;
  try {
    await api('/admin/api/users/toggle', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slug: u.slug || u.name }) });
    await loadUsers();
  } catch (e) { alert('操作失败：' + e.message); }
}
function openAddModal() {
  cur = null;
  document.getElementById('modalTitle').textContent = '新增用户';
  document.getElementById('m-name').value = '';
  document.getElementById('m-key').value = '';
  document.getElementById('m-secret').value = '';
  document.getElementById('m-ib').value = '';
  document.getElementById('m-ver').value = '';
  document.getElementById('m-lead').value = '';
  document.getElementById('m-x').value = '';
  document.getElementById('m-telegram').value = '';
  document.getElementById('editModalMask').style.display = 'block';
  document.getElementById('editModal').style.display = 'block';
}
function editUser(i) {
  var u = usersCache[i];
  if (!u) return;
  cur = u.slug || u.name;
  document.getElementById('modalTitle').textContent = '编辑用户';
  document.getElementById('m-name').value = u.name;
  document.getElementById('m-key').value = u.apiKey || '';
  document.getElementById('m-secret').value = u.apiSecret || '';
  document.getElementById('m-ib').value = u.initialBalance;
  document.getElementById('m-ver').value = u.version || '';
  document.getElementById('m-lead').value = u.binanceLead || '';
  document.getElementById('m-x').value = u.xLink || '';
  document.getElementById('m-telegram').value = u.telegramLink || '';
  document.getElementById('editModalMask').style.display = 'block';
  document.getElementById('editModal').style.display = 'block';
}
function modalCancel() {
  cur = null;
  document.getElementById('editModalMask').style.display = 'none';
  document.getElementById('editModal').style.display = 'none';
}
async function modalSave() {
  var body = {
    slug: cur,
    name: document.getElementById('m-name').value.trim(),
    apiKey: document.getElementById('m-key').value.trim(),
    apiSecret: document.getElementById('m-secret').value.trim(),
    initialBalance: parseFloat(document.getElementById('m-ib').value) || 0,
    version: document.getElementById('m-ver').value.trim(),
    binanceLead: document.getElementById('m-lead').value.trim(),
    xLink: document.getElementById('m-x').value.trim(),
    telegramLink: document.getElementById('m-telegram').value.trim()
  };
  try {
    await api('/admin/api/users', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    modalCancel();
    await loadUsers();
  } catch (e) { alert('保存失败：' + e.message); }
}
async function fetchBalance() {
  var key = document.getElementById('m-key').value.trim();
  var secret = document.getElementById('m-secret').value.trim();
  if (!key || !secret) return;
  var ib = document.getElementById('m-ib');
  if (ib.value && parseFloat(ib.value) > 0) return; // 已有值不覆盖
  try {
    var j = await api('/admin/api/fetch-balance', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ apiKey: key, apiSecret: secret }) });
    if (j.balance != null) ib.value = j.balance;
  } catch (e) { alert('获取余额失败：' + e.message); }
}
function resetIb() { document.getElementById('m-ib').value = ''; }
async function fetchLatest() {
  var key = document.getElementById('m-key').value.trim();
  var secret = document.getElementById('m-secret').value.trim();
  if (!key || !secret) { alert('请先填写 API Key 和 API Secret'); return; }
  try {
    var j = await api('/admin/api/fetch-balance', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ apiKey: key, apiSecret: secret }) });
    if (j.balance != null) document.getElementById('m-ib').value = j.balance;
  } catch (e) { alert('获取余额失败：' + e.message); }
}
function delUser(i) {
  var u = usersCache[i];
  if (!u) return;
  if (!confirm('确认删除用户「' + u.name + '」？其历史余额数据不会删除。')) return;
  api('/admin/api/users/delete', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ slug: u.slug || u.name }) })
    .then(function () { return loadUsers(); })
    .catch(function (e) { alert('删除失败：' + e.message); });
}
function doLogout() {
  document.cookie = 'admin_token=; Path=/; Max-Age=0';
  showLogin('');
}
function doReset() {}
</script>
</body>
</html>`;

// ==================== 应用入口 ====================

const app = express();
app.disable('x-powered-by');

// The legacy host is kept only as a compatibility entry point. Once DNS still
// points at this Vercel project, send visitors to the unified /live route.
app.use((req, res, next) => {
  const host = String(req.headers.host || '').split(':')[0].toLowerCase();
  if (host === 'live.limefinance.org') {
    return res.redirect(308, 'https://www.limefinance.org/live');
  }
  next();
});

// The unified Vercel project mounts this function below /live. Normalize the
// public prefix before Express route matching; direct live-domain deployments
// continue to use the original /api paths.
app.use((req, res, next) => {
  if (req.url === '/live' || req.url.startsWith('/live/')) req.url = req.url.slice('/live'.length) || '/';
  next();
});

app.get('/', (req, res) => {
  loadStatic();
  if (!indexHTML) return res.status(500).send('static/index.html 未部署');
  res.set({ 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
  res.send(indexHTML);
});

app.get('/logo.png', (req, res) => {
  loadStatic();
  if (!logoPNG) return res.status(404).end();
  res.set({ 'Content-Type': 'image/png', 'Cache-Control': 'public, max-age=86400' });
  res.send(logoPNG);
});

app.get('/favicon.ico', (req, res) => {
  loadStatic();
  if (!logoPNG) return res.status(404).end();
  res.set({ 'Content-Type': 'image/png', 'Cache-Control': 'public, max-age=86400' });
  res.send(logoPNG);
});

app.get('/api/positions', (req, res) => handleAPI(req, res));
app.get('/api/balance-history', (req, res) => handleBalanceHistory(req, res));
app.get('/api/users', (req, res) => handleUsers(req, res));
app.get('/api/asset-logo', (req, res) => handleAssetLogo(req, res));
app.get('/api/asset-logo-img', (req, res) =>
  handleAssetLogoImg(String(req.query.asset || '').toUpperCase(), res),
);
// 语言包 JSON（static/lang/*.json）
app.get('/lang/:file', (req, res) => {
  const file = String(req.params.file || '');
  if (!/^[a-zA-Z-]+\.json$/.test(file)) return res.status(404).end();
  try {
    const data = fs.readFileSync(path.join(__dirname, '..', 'static', 'lang', file), 'utf8');
    res.set({
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'public, max-age=86400',
    });
    return res.send(data);
  } catch {
    return res.status(404).end();
  }
});
// 币安图标（本地化 SVG）
app.get('/binance-icon.svg', (req, res) => {
  try {
    const data = fs.readFileSync(path.join(__dirname, '..', 'static', 'binance-icon.svg'), 'utf8');
    res.set({ 'Content-Type': 'image/svg+xml', 'Cache-Control': 'public, max-age=86400' });
    return res.send(data);
  } catch {
    return res.status(404).end();
  }
});
// X 图标（本地化 SVG）
app.get('/x-icon.svg', (req, res) => {
  try {
    const data = fs.readFileSync(path.join(__dirname, '..', 'static', 'x-icon.svg'), 'utf8');
    res.set({ 'Content-Type': 'image/svg+xml', 'Cache-Control': 'public, max-age=86400' });
    return res.send(data);
  } catch {
    return res.status(404).end();
  }
});
// Telegram 图标（本地化 SVG）
app.get('/telegram-icon.svg', (req, res) => {
  try {
    const data = fs.readFileSync(path.join(__dirname, '..', 'static', 'telegram-icon.svg'), 'utf8');
    res.set({ 'Content-Type': 'image/svg+xml', 'Cache-Control': 'public, max-age=86400' });
    return res.send(data);
  } catch {
    return res.status(404).end();
  }
});
app.get('/api/closed-positions', async (req, res) => {
  const users = await getUsers();
  const url = new URL(req.originalUrl, 'http://localhost');
  const user = resolveUser(url, users);
  if (!user) return jsonResp(res, { closed: [] });
  try {
    const [raw, meta] = await Promise.all([tradeHistory(user), loadPosMeta(user)]);
    const k = shouldMultiplyDisplay(user) ? SPECIAL_DISPLAY_MULTIPLIER : 1;
    const closed = raw.map(p => {
      // 用最近已知快照补充杠杆/保证金模式，并推算收益率（与持仓卡片口径一致：保证金 = 名义价值 / 杠杆）
      const m = meta[p.symbol + '|' + p.positionSide] || meta[p.symbol + '|BOTH'] || null;
      let roi = null;
      if (m && m.leverage > 0 && p.realizedPnl != null && p.maxQty > 0 && p.entryPrice > 0) {
        const margin = (p.maxQty * p.entryPrice) / m.leverage;
        if (margin > 0) roi = (p.realizedPnl / margin) * 100;
      }
      return { ...p,
        leverage: m ? m.leverage : null,
        marginType: m ? m.marginType : null,
        roi,
        positionAmt: p.positionAmt * k,
        realizedPnl: p.realizedPnl == null ? null : p.realizedPnl * k,
        grossPnl: p.grossPnl * k, commission: p.commission * k, fundingFee: p.fundingFee * k, maxQty: p.maxQty * k };
    });
    return jsonResp(res, { closed, source: 'trades-v2', historyDays: 30 });
  } catch (e) {
    console.error('[History]', e.message);
    return jsonResp(res, { error: '历史成交同步失败，请稍后重试' }, 502);
  }
});

// 全量刷新：外部定时服务每分钟请求一次，更新所有用户（持仓快照 + 平仓检测 + 余额记录）
app.get('/api/refresh-all', async (req, res) => {
  const users = await getUsers();
  if (users.length === 0) return jsonResp(res, { ok: true, users: 0, refreshed: 0 });
  const results = await Promise.allSettled(
    users.map(async (u) => {
      const resp = await fetchPositions(u);
      if (shouldMultiplyDisplay(u)) multiplyDisplay(resp);
      await detectClosed(u, resp);
      g.apiCache.set(u.name, { resp, at: Date.now() });
      return u.name;
    }),
  );
  // 余额记录（沿用 1 分钟节流 + 同分钟去重）
  if (Date.now() - g.lastRecordAt > RECORD_INTERVAL_MS) {
    g.lastRecordAt = Date.now();
    recordAllBalances().catch((e) => console.error('[全量刷新][余额记录] 失败:', e));
  }
  const refreshed = results.filter((r) => r.status === 'fulfilled').length;
  return jsonResp(res, { ok: true, users: users.length, refreshed });
});

// ---- 后台管理 ----
const adminJson = express.json();

app.get('/admin', (req, res) => {
  res.set({ 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
  res.send(ADMIN_HTML);
});

app.post('/admin/api/login', adminJson, (req, res) => {
  const secret = process.env.ADMIN_TOTP_SECRET || '';
  const code = String((req.body && req.body.code) || '');
  if (!secret || !totpVerify(secret, code)) {
    return jsonResp(res, { ok: false, error: '验证码错误' }, 401);
  }
  res.setHeader(
    'Set-Cookie',
    `admin_token=${adminToken(secret)}; HttpOnly; Path=/; Max-Age=43200; SameSite=Lax`,
  );
  return jsonResp(res, { ok: true });
});

app.get('/admin/api/users', (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  return adminLoadRaw()
    .then((arr) => jsonResp(res, { users: arr }))
    .catch((e) => jsonResp(res, { error: String(e.message || e) }, 500));
});

app.post('/admin/api/users', adminJson, async (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  const b = req.body || {};
  const name = String(b.name || '').trim();
  if (!name) return jsonResp(res, { error: '用户名不能为空' }, 400);
  const entry = {
    name,
    apiKey: String(b.apiKey || '').trim(),
    apiSecret: String(b.apiSecret || '').trim(),
    initialBalance: toFloat(b.initialBalance),
    version: String(b.version || '').trim(),
    binanceLead: String(b.binanceLead || '').trim(),
    xLink: String(b.xLink || '').trim(),
    telegramLink: String(b.telegramLink || '').trim(),
  };
  if (!entry.apiKey || !entry.apiSecret) {
    if (!(entry.initialBalance > 0)) {
      return jsonResp(res, { error: '无 API 的展示用户初始金额必须大于 0' }, 400);
    }
  }
  try {
    entry.slug = await toPinyinSlug(name);
    const arr = await adminLoadRaw();
    let idx = -1;
    if (b.slug) {
      idx = arr.findIndex((u) => u.slug === b.slug || u.name === b.slug);
    }
    // 用户名不允许重复：任何现有用户（除正在编辑的自身外）名字相同 → 拒绝
    const dup = arr.findIndex((u) => u.name === name);
    if (dup >= 0 && dup !== idx) {
      return jsonResp(res, { error: '用户名已存在：' + name }, 400);
    }
    if (idx < 0) {
      idx = dup; // 无 slug 传参且名字匹配 → 视为更新自身
    }
    const old = idx >= 0 ? arr[idx] : null;

    // 有 API 且初始金额未填 → 以币安当前保证金余额为准（仅保存时校正一次）
    if (entry.apiKey && entry.apiSecret && !(entry.initialBalance > 0)) {
      try {
        const probe = { name, apiKey: entry.apiKey, apiSecret: entry.apiSecret };
        const { code, body } = await signedRequest(probe, 'GET', '/fapi/v2/account');
        if (code !== 200) {
          return jsonResp(res, { error: '获取保证金余额失败（币安 HTTP ' + code + '）' }, 400);
        }
        const mb = toFloat(JSON.parse(body).totalMarginBalance);
        if (mb > 0) {
          entry.initialBalance = mb;
          console.log(`[后台] ${name} 初始金额未填，取当前保证金余额 ${mb} USDT`);
        } else if (old && old.initialBalance > 0) {
          // 保证金余额为 0（资金已转出）：保持原初始金额不变
          entry.initialBalance = toFloat(old.initialBalance);
          console.log(`[后台] ${name} 保证金余额为 0，保持原初始金额 ${entry.initialBalance} USDT`);
        }
        // 新增且余额为 0：初始金额保持 0（等待入金）
      } catch (e) {
        return jsonResp(res, { error: '获取保证金余额失败：' + String(e.message || e) }, 400);
      }
    }

    const clearHistSlugs = [];
    if (idx >= 0) {
      const ibChanged = toFloat(old.initialBalance) !== entry.initialBalance;
      const slugChanged = old.slug && old.slug !== entry.slug;
      if (ibChanged) {
        // 初始金额变更 → 删除该用户余额历史（新旧 slug 都清理）
        clearHistSlugs.push(entry.slug);
        if (old.slug) clearHistSlugs.push(old.slug);
      } else if (slugChanged) {
        // 仅改名：迁移历史到新 key
        g.histCache.delete('hist:' + old.slug);
        try {
          await redisCmd([['RENAME', 'hist:' + old.slug, 'hist:' + entry.slug]]);
        } catch (e) {
          console.error('[后台] 历史迁移失败（源 key 不存在则忽略）:', e);
        }
      }
      entry.enabled = old.enabled !== false; // 保留原启动/暂停状态
      arr[idx] = entry;
    } else {
      entry.enabled = true; // 新增默认启动
      arr.push(entry);
    }
    await adminSaveRaw(arr);
    for (const hs of clearHistSlugs) {
      g.histCache.delete('hist:' + hs);
      try {
        await redisCmd([['DEL', 'hist:' + hs]]);
      } catch (e) {
        console.error('[后台] 删除余额历史失败:', hs, e);
      }
      // 同时清除该用户的平仓记录
      try {
        await redisCmd([['DEL', 'closed:' + hs, 'closed-v2:' + hs, 'closed-v3:' + hs, 'history-symbols:' + hs, 'posmeta:' + hs]]);
        closedCache.delete(hs);
      } catch (e) {
        console.error('[后台] 删除平仓记录失败:', hs, e);
      }
    }
    return jsonResp(res, { ok: true });
  } catch (e) {
    return jsonResp(res, { error: String(e.message || e) }, 500);
  }
});

app.post('/admin/api/users/delete', adminJson, (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  const slug = String((req.body && req.body.slug) || '');
  if (!slug) return jsonResp(res, { error: '缺少 slug' }, 400);
  return adminLoadRaw()
    .then(async (arr) => {
      const next = arr.filter((u) => u.slug !== slug && u.name !== slug);
      await adminSaveRaw(next);
      return jsonResp(res, { ok: true });
    })
    .catch((e) => jsonResp(res, { error: String(e.message || e) }, 500));
});

// 用户排序：把 from 位置的用户移动到 to 位置（后台拖拽/按钮调序）
app.post('/admin/api/users/reorder', adminJson, (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  const b = req.body || {};
  const from = parseInt(b.from, 10);
  const to = parseInt(b.to, 10);
  if (!Number.isFinite(from) || !Number.isFinite(to)) {
    return jsonResp(res, { error: '参数错误' }, 400);
  }
  return adminLoadRaw()
    .then(async (arr) => {
      if (from < 0 || from >= arr.length || to < 0 || to >= arr.length) {
        return jsonResp(res, { error: '位置超出范围' }, 400);
      }
      const [item] = arr.splice(from, 1);
      arr.splice(to, 0, item);
      await adminSaveRaw(arr);
      return jsonResp(res, { ok: true });
    })
    .catch((e) => jsonResp(res, { error: String(e.message || e) }, 500));
});

// 启动/暂停开关：暂停后前台隐藏该用户且不再更新其数据
app.post('/admin/api/users/toggle', adminJson, (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  const slug = String((req.body && req.body.slug) || '');
  if (!slug) return jsonResp(res, { error: '缺少 slug' }, 400);
  return adminLoadRaw()
    .then(async (arr) => {
      const u = arr.find((x) => x.slug === slug || x.name === slug);
      if (!u) return jsonResp(res, { error: '用户不存在' }, 404);
      u.enabled = u.enabled === false;
      await adminSaveRaw(arr);
      return jsonResp(res, { ok: true, enabled: u.enabled });
    })
    .catch((e) => jsonResp(res, { error: String(e.message || e) }, 500));
});

// 用给定的 key/secret 查询币安保证金余额（后台编辑时点输入框自动获取）
app.post('/admin/api/fetch-balance', adminJson, async (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  const b = req.body || {};
  const apiKey = String(b.apiKey || '').trim();
  const apiSecret = String(b.apiSecret || '').trim();
  if (!apiKey || !apiSecret) {
    return jsonResp(res, { error: '请先填写 API Key 和 API Secret' }, 400);
  }
  try {
    const probe = { name: 'admin', apiKey, apiSecret };
    const { code, body } = await signedRequest(probe, 'GET', '/fapi/v2/account');
    if (code !== 200) {
      return jsonResp(res, { error: '币安返回 ' + code }, 400);
    }
    const mb = toFloat(JSON.parse(body).totalMarginBalance);
    return jsonResp(res, { balance: mb });
  } catch (e) {
    return jsonResp(res, { error: String(e.message || e) }, 400);
  }
});

app.delete('/admin/api/users', (req, res) => {
  if (!adminAuth(req)) return jsonResp(res, { error: '未登录' }, 401);
  const slug = String(req.query.slug || '');
  if (!slug) return jsonResp(res, { error: '缺少 slug' }, 400);
  return adminLoadRaw()
    .then(async (arr) => {
      const next = arr.filter((u) => u.slug !== slug && u.name !== slug);
      await adminSaveRaw(next);
      return jsonResp(res, { ok: true });
    })
    .catch((e) => jsonResp(res, { error: String(e.message || e) }, 500));
});

// 兜底：其余路径返回首页（与 Go 版 mux "/" 兜底一致）
app.use((req, res) => {
  loadStatic();
  if (!indexHTML) return res.status(500).send('static/index.html 未部署');
  res.set({ 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' });
  res.send(indexHTML);
});

// Cron：Vercel Cron 请求带 x-vercel-cron 头，每分钟记录一次所有用户余额
export default async function handler(req, res) {
  if (req.headers['x-vercel-cron']) {
    try {
      await recordAllBalances();
      return jsonResp(res, { ok: true });
    } catch (e) {
      console.error('[Cron][余额记录] 失败:', e);
      return jsonResp(res, { ok: false, error: String(e.message || e) }, 500);
    }
  }
  return app(req, res);
}
