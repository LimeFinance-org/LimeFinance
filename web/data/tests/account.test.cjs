const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const tools = createRequire(path.join(process.env.LIME_AUTH_TOOLS || path.join(require('node:os').tmpdir(), 'lime-auth-tools'), 'package.json'));
const { Miniflare } = tools('miniflare');
const root = path.resolve(__dirname, '../..');

test('real Workers runtime and D1: registration, login, isolated preferences and session security', async t => {
  const mf = new Miniflare({
    modules: true, scriptPath: path.join(root, '_worker.js'),
    // Miniflare 4's pinned runtime supports dates up to 2026-08-06.
    compatibilityDate: '2026-08-06', compatibilityFlags: ['nodejs_compat'],
    d1Databases: ['DB'],
  });
  t.after(() => mf.dispose());
  const db = await mf.getD1Database('DB');
  await db.exec(readFileSync(path.join(root, 'migrations/0001_accounts.sql'), 'utf8').replace(/\r?\n/g, ' '));
  await db.exec(readFileSync(path.join(root, 'migrations/0002_indicators.sql'), 'utf8').replace(/\r?\n/g, ' '));
  let ip = 1;
  const request = (action, method = 'GET', body, cookie = '', extra = {}) => mf.dispatchFetch(`https://lime.test/api/account/${action}`, {
    method, headers: { origin: 'https://lime.test', 'content-type': 'application/json',
      'cf-connecting-ip': `192.0.2.${ip}`, cookie, ...extra },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  const password = 'test-only-passphrase-2026';
  let alice, bob, cookieA, cookieB;
  await t.test('rejects untrusted origins, short passwords and anonymous saves', async () => {
    assert.equal((await request('register', 'POST', { username: 'alice', password }, '', { origin: 'https://evil.test' })).status, 403);
    assert.equal((await request('register', 'POST', { username: 'alice', password: 'short' })).status, 400);
    assert.equal((await request('preferences', 'PUT', { revision: 0, preferences: {} })).status, 401);
  });
  await t.test('registers two users with salted hashes and secure cookies', async () => {
    const a = await request('register', 'POST', { username: 'alice', password });
    assert.equal(a.status, 200, await a.clone().text());
    alice = (await a.json()).user;
    cookieA = a.headers.get('set-cookie').split(';')[0];
    assert.match(a.headers.get('set-cookie'), /HttpOnly; Secure; SameSite=Strict/);
    const b = await request('register', 'POST', { username: 'bob', password });
    assert.equal(b.status, 200);
    bob = (await b.json()).user;
    cookieB = b.headers.get('set-cookie').split(';')[0];
    const rows = (await db.prepare('SELECT * FROM users ORDER BY username').all()).results;
    assert.notEqual(rows[0].password_hash, rows[1].password_hash);
    assert.equal(JSON.stringify(rows).includes(password), false);
    const sessions = (await db.prepare('SELECT token_hash FROM sessions').all()).results;
    assert.equal(JSON.stringify(sessions).includes(cookieA.split('=')[1]), false);
  });
  await t.test('restores sessions and restricts saves to the cookie owner', async () => {
    const saved = { watchlist: [{ symbol: 'BTCUSDT', interval: '15' }], multiIndicators: 'rsi' };
    const response = await request('preferences', 'PUT', { revision: 0, preferences: saved }, cookieA, { 'x-account-id': alice.id });
    assert.equal(response.status, 200);
    assert.equal((await response.json()).revision, 1);
    assert.deepEqual((await (await request('me', 'GET', null, cookieA)).json()).preferences, saved);
    assert.deepEqual((await (await request('me', 'GET', null, cookieB)).json()).preferences, {});
    assert.equal((await request('preferences', 'PUT', { revision: 0, preferences: saved }, cookieB, { 'x-account-id': alice.id })).status, 409);
    assert.equal((await request('preferences', 'PUT', { revision: 0, preferences: {} }, cookieA, { 'x-account-id': alice.id })).status, 409);
  });
  await t.test('correct login succeeds, wrong credentials and duplicate registration fail', async () => {
    assert.equal((await request('login', 'POST', { username: 'alice', password: 'not-the-right-password' })).status, 401);
    assert.equal((await request('login', 'POST', { username: 'alice', password })).status, 200);
    assert.equal((await request('register', 'POST', { username: 'ALICE', password })).status, 409);
  });
  await t.test('oversized configurations are rejected without modifying stored values', async () => {
    assert.equal((await request('preferences', 'PUT', { revision: 1, preferences: { large: 'a'.repeat(1100000) } }, cookieA, { 'x-account-id': alice.id })).status, 413);
  });
  await t.test('logout invalidates all sessions for only this user', async () => {
    const indicator = { id: 'private-pine', revision: 0, name: 'My private Pine', source: '//@version=6\nindicator("private")\nplot(close)' };
    assert.equal((await request('indicators', 'PUT', indicator, cookieA, { 'x-account-id': alice.id })).status, 200);
    assert.equal((await (await request('indicators', 'GET', null, cookieA)).json()).indicators[0].source, indicator.source);
    assert.deepEqual((await (await request('indicators', 'GET', null, cookieB)).json()).indicators, []);
    assert.equal((await request('indicators', 'PUT', indicator, cookieA, { 'x-account-id': alice.id })).status, 409);
    assert.equal((await request('indicators', 'DELETE', { id: indicator.id, revision: 1 }, cookieB, { 'x-account-id': bob.id })).status, 409);
    assert.equal((await request('indicators', 'DELETE', { id: indicator.id, revision: 1 }, cookieA, { 'x-account-id': alice.id })).status, 200);
    assert.equal((await request('logout', 'POST', {}, cookieA)).status, 200);
    assert.equal((await (await request('me', 'GET', null, cookieA)).json()).user, null);
    assert.equal((await (await request('me', 'GET', null, cookieB)).json()).user.id, bob.id);
    await db.prepare('UPDATE sessions SET expires_at=0 WHERE user_id=?').bind(bob.id).run();
    assert.equal((await (await request('me', 'GET', null, cookieB)).json()).user, null);
  });
  await t.test('rate limits credential attempts', async () => {
    ip = 2;
    for (let index = 0; index < 20; index++) await request('login', 'POST', { username: 'bad!', password });
    assert.equal((await request('login', 'POST', { username: 'bad!', password })).status, 429);
  });
});
