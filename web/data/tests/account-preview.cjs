// Explicit opt-in smoke test: never creates accounts on the production domain.
const assert = require('node:assert/strict');
const { randomBytes } = require('node:crypto');
async function main() {
  const origin = process.env.LIME_ACCOUNT_PREVIEW;
  if (!origin || !/^https:\/\/[a-z0-9-]+\.limefinance\.pages\.dev$/.test(origin)) throw new Error('Set LIME_ACCOUNT_PREVIEW to the preview deployment origin');
  const username = `qa_${randomBytes(8).toString('hex')}`;
  const password = randomBytes(24).toString('hex');
  let cookie = '';
  let user;
  async function api(path, method = 'GET', body) {
    const response = await fetch(`${origin}/api/account/${path}`, { method, redirect: 'error',
      headers: { origin, 'Content-Type': 'application/json', cookie, 'x-account-id': user?.id || '' },
      ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(30000) });
    const data = await response.json();
    assert.equal(response.status, 200, `${path}: ${JSON.stringify(data)}`);
    if (response.headers.get('set-cookie')) cookie = response.headers.get('set-cookie').split(';')[0];
    return data;
  }
  assert.equal((await api('me')).user, null);
  user = (await api('register', 'POST', { username, password })).user;
  assert.equal((await api('me')).user.id, user.id);
  await api('preferences', 'PUT', { revision: 0, preferences: { multiIndicators: 'rsi' } });
  assert.equal((await api('me')).preferences.multiIndicators, 'rsi');
  await api('logout', 'POST', {});
  assert.equal((await api('me')).user, null);
  await api('login', 'POST', { username, password });
  assert.equal((await api('me')).preferences.multiIndicators, 'rsi');
  await api('logout', 'POST', {});
  console.log(JSON.stringify({ passed: true, previewTestUsername: username, previewTestUserId: user.id }));
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });
