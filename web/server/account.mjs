import { scrypt, timingSafeEqual, randomBytes, createHash } from 'node:crypto';
import { Buffer } from 'node:buffer';

const COOKIE = '__Host-lime_session';
const AGE = 7 * 24 * 60 * 60;
const HASH_PREFIX = 'scrypt$16384$8$5$';
const hash = (value) => createHash('sha256').update(value).digest('hex');
const fail = (status, message) => { throw Object.assign(new Error(message), { status }); };
const json = (body, status = 200, headers = {}) => Response.json(body, {
  status, headers: { 'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', ...headers },
});
const cookie = (token, age = AGE) => `${COOKIE}=${token}; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=${age}`;
export const derive = (password, salt) => new Promise((resolve, reject) => {
  scrypt(password, salt, 32, { N: 16384, r: 8, p: 5, maxmem: 32 * 1024 * 1024 },
    (error, key) => error ? reject(error) : resolve(key));
});

async function readBody(request, maxBytes) {
  if (!request.headers.get('content-type')?.startsWith('application/json')) fail(415, '请使用 JSON 请求');
  const reader = request.body?.getReader();
  if (!reader) fail(400, '缺少请求内容');
  let size = 0;
  const chunks = [];
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > maxBytes) { await reader.cancel(); fail(413, '内容过大'); }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
  let result;
  try { result = JSON.parse(new TextDecoder().decode(bytes)); } catch { fail(400, 'JSON 格式错误'); }
  if (!result || typeof result !== 'object' || Array.isArray(result)) fail(400, '内容格式错误');
  return result;
}

async function limit(db, key, maximum, seconds, now) {
  const bucket = hash(`${key}:${Math.floor(now / seconds)}`);
  const row = await db.prepare(`INSERT INTO auth_limits(bucket, attempts, expires_at) VALUES (?,1,?)
    ON CONFLICT(bucket) DO UPDATE SET attempts=attempts+1 RETURNING attempts`)
    .bind(bucket, now + seconds).first();
  if (row.attempts > maximum) fail(429, '尝试次数过多，请稍后再试');
}

async function session(request, db, now) {
  const token = request.headers.get('cookie')?.split(';').map(v => v.trim()).find(v => v.startsWith(`${COOKIE}=`))?.slice(COOKIE.length + 1);
  if (!token || !/^[a-f0-9]{64}$/.test(token)) return null;
  return db.prepare(`SELECT users.id, users.username FROM sessions JOIN users ON users.id=sessions.user_id
    WHERE token_hash=? AND expires_at>?`).bind(hash(token), now).first();
}

async function startSession(db, user, now) {
  const token = randomBytes(32).toString('hex');
  await db.prepare('INSERT INTO sessions(token_hash,user_id,expires_at) VALUES (?,?,?)')
    .bind(hash(token), user.id, now + AGE).run();
  return json({ user: { id: user.id, username: user.username } }, 200, { 'Set-Cookie': cookie(token) });
}

export async function account(request, env) {
  try {
    const url = new URL(request.url);
    if (!env.DB) fail(503, '账号服务尚未绑定数据库，当前仅支持本地配置');
    if (request.method !== 'GET') {
      if (request.headers.get('origin') !== url.origin || request.headers.get('sec-fetch-site') === 'cross-site') {
        fail(403, '请求来源不允许');
      }
    }
    const db = env.DB;
    const now = Math.floor(Date.now() / 1000);
    const action = url.pathname.replace(/^\/api\/account\/?/, '');
    if (['login', 'register'].includes(action) && request.method === 'POST') {
      const ip = request.headers.get('cf-connecting-ip') || 'local';
      await limit(db, `auth:${ip}`, 20, 900, now);
      const body = await readBody(request, 2048);
      const username = typeof body.username === 'string' ? body.username.trim().toLowerCase() : '';
      if (!/^[a-z0-9_]{3,32}$/.test(username)) fail(400, '账号使用 3–32 位英文字母、数字或下划线');
      if (typeof body.password !== 'string' || body.password.length < 15 || body.password.length > 128) {
        fail(400, '密码长度需要为 15–128 位，可使用空格和中文');
      }
      await limit(db, `user:${username}`, 10, 900, now);
      if (action === 'register') await limit(db, `register:${ip}`, 5, 3600, now);
      await db.batch([
        db.prepare('DELETE FROM auth_limits WHERE expires_at<=?').bind(now),
        db.prepare('DELETE FROM sessions WHERE expires_at<=?').bind(now),
      ]);
      const existing = await db.prepare('SELECT * FROM users WHERE username=?').bind(username).first();
      if (action === 'register') {
        if (existing) fail(409, '该账号不可用，请换一个账号');
        const id = crypto.randomUUID();
        const salt = randomBytes(16).toString('hex');
        const passwordHash = HASH_PREFIX + (await derive(body.password, salt)).toString('hex');
        try {
          await db.batch([
            db.prepare('INSERT INTO users(id,username,password_hash,salt,created_at) VALUES (?,?,?,?,?)')
              .bind(id, username, passwordHash, salt, now),
            db.prepare('INSERT INTO preferences(user_id) VALUES (?)').bind(id),
          ]);
        } catch (error) {
          if (String(error.message).includes('UNIQUE')) fail(409, '该账号不可用，请换一个账号');
          throw error;
        }
        return await startSession(db, { id, username }, now);
      }
      // Equal hashing work for unknown users; never store passwords or raw session tokens.
      const candidate = await derive(body.password, existing?.salt || '00000000000000000000000000000000');
      const expected = Buffer.from(existing ? existing.password_hash.slice(HASH_PREFIX.length) : '0'.repeat(64), 'hex');
      if (!timingSafeEqual(candidate, expected) || !existing) fail(401, '账号或密码错误');
      return await startSession(db, existing, now);
    }
    const user = await session(request, db, now);
    if (action === 'me' && request.method === 'GET') {
      if (!user) return json({ user: null });
      const saved = await db.prepare('SELECT value,revision FROM preferences WHERE user_id=?').bind(user.id).first();
      return json({ user, preferences: JSON.parse(saved?.value || '{}'), revision: saved?.revision || 0 });
    }
    if (!user) fail(401, '请先登录');
    if (action === 'indicators') {
      if (request.method === 'GET') {
        const result = await db.prepare('SELECT id,name,source,revision,updated_at FROM indicators WHERE user_id=? ORDER BY updated_at DESC LIMIT 20').bind(user.id).all();
        return json({ indicators: result.results });
      }
      if (!['PUT', 'DELETE'].includes(request.method)) fail(405, '不支持此操作');
      if (request.headers.get('x-account-id') !== user.id) fail(409, '账号已切换，请刷新页面');
      await limit(db, `indicator:${user.id}`, 30, 60, now);
      const body = await readBody(request, 100000);
      if (typeof body.id !== 'string' || !/^[a-zA-Z0-9-]{1,64}$/.test(body.id) ||
          !Number.isSafeInteger(body.revision) || body.revision < 0) fail(400, '指标标识或版本无效');
      if (request.method === 'DELETE') {
        const removed = await db.prepare('DELETE FROM indicators WHERE user_id=? AND id=? AND revision=? RETURNING id')
          .bind(user.id, body.id, body.revision).first();
        if (!removed) fail(409, '指标已更改，请重新加载列表');
        return json({ ok: true });
      }
      if (typeof body.name !== 'string' || !body.name.trim() || body.name.length > 80 ||
          typeof body.source !== 'string' || !body.source.trim() || new TextEncoder().encode(body.source).length > 65536) {
        fail(400, '名称最多 80 字，指标源码最多 64KB');
      }
      let result;
      if (body.revision === 0) {
        result = await db.prepare(`INSERT INTO indicators(user_id,id,name,source,updated_at)
          SELECT ?,?,?,?,? WHERE (SELECT COUNT(*) FROM indicators WHERE user_id=?)<20
          ON CONFLICT(user_id,id) DO NOTHING RETURNING revision`)
          .bind(user.id, body.id, body.name.trim(), body.source, now, user.id).first();
      } else {
        result = await db.prepare(`UPDATE indicators SET name=?,source=?,updated_at=?,revision=revision+1
          WHERE user_id=? AND id=? AND revision=? RETURNING revision`)
          .bind(body.name.trim(), body.source, now, user.id, body.id, body.revision).first();
      }
      if (!result) fail(409, '指标版本冲突或已达到 20 个指标上限，请重新加载列表');
      return json({ id: body.id, revision: result.revision });
    }
    if (action === 'logout' && request.method === 'POST') {
      // Revoke all sessions on this logout so previously copied cookies cannot be reused.
      await db.prepare('DELETE FROM sessions WHERE user_id=?').bind(user.id).run();
      return json({ ok: true }, 200, { 'Set-Cookie': cookie('', 0) });
    }
    if (action === 'preferences' && request.method === 'PUT') {
      // Avoid account-switch races between tabs: identity is still derived ONLY from the cookie.
      if (request.headers.get('x-account-id') !== user.id) fail(409, '账号已切换，请刷新页面');
      await limit(db, `save:${user.id}`, 60, 60, now);
      // Bounded configuration only: sources/parameters, never computed chart series.
      const body = await readBody(request, 1048576);
      if (!Number.isSafeInteger(body.revision) || body.revision < 0 || !body.preferences ||
          typeof body.preferences !== 'object' || Array.isArray(body.preferences)) fail(400, '配置格式错误');
      const result = await db.prepare(`UPDATE preferences SET value=?,revision=revision+1
        WHERE user_id=? AND revision=? RETURNING revision`)
        .bind(JSON.stringify(body.preferences), user.id, body.revision).first();
      if (!result) fail(409, '其他页面已更新配置，请重新载入云端配置');
      return json(result);
    }
    return json({ error: '接口不存在' }, 404);
  } catch (error) {
    if (!error.status) console.error(JSON.stringify({ event: 'account_error', name: error.name,
      code: error.code, message: error.message }));
    return json({ error: error.status ? error.message : '账号服务暂时不可用，请稍后重试' }, error.status || 500);
  }
}
