(() => {
  'use strict';
  const baseKey = 'lime-contract-radar:v1';
  const account = { user: null, storageKey: baseKey, ready: null };
  window.LimeAccount = account;
  let revision = 0;
  let lastSaved = '';
  let pending = null;
  let saving = false;
  let blocked = false;
  let timer;
  const $ = id => document.getElementById(id);
  const status = text => {
    $('account-status').textContent = text;
    window.dispatchEvent(new CustomEvent('lime-account-sync-status', { detail: text }));
  };
  async function api(path, method = 'GET', body) {
    const response = await fetch(`/api/account/${path}`, {
      method, credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(12000),
      headers: { 'Content-Type': 'application/json', 'X-Account-Id': account.user?.id || '' },
      ...(body ? { body: JSON.stringify(body) } : {}),
    });
    if (!response.headers.get('content-type')?.includes('application/json')) {
      throw new Error('账号后端尚未部署，当前配置仅保存在本机');
    }
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || '请求失败'), { status: response.status });
    return data;
  }
  account.request = api;
  function render() {
    $('account-open').textContent = account.user?.username || '登录';
    $('account-form').hidden = !!account.user;
    $('account-session').hidden = !account.user;
    $('account-title').textContent = account.user ? `账号 · ${account.user.username}` : '登录 / 注册';
  }
  function announceChange() {
    localStorage.setItem('lime-account-change', crypto.randomUUID());
  }
  async function flush() {
    if (!account.user || saving || blocked || !pending || pending === lastSaved) return;
    const value = pending;
    saving = true;
    status('正在同步配置…');
    try {
      const result = await api('preferences', 'PUT', { revision, preferences: JSON.parse(value) });
      revision = result.revision;
      lastSaved = value;
      if (pending === value) pending = null;
      status('配置已同步到云端');
    } catch (error) {
      blocked = error.status === 409 || error.status === 401;
      status(`${error.message}。本机副本已保留，可重试或重新载入云端配置。`);
    } finally {
      saving = false;
    }
    if (pending && pending !== value && !blocked) void flush();
  }
  window.addEventListener('lime-preferences-saved', event => {
    if (!account.user || event.detail.key !== account.storageKey) return;
    pending = event.detail.value;
    if (pending !== lastSaved && !blocked) status('配置等待云端同步…');
    clearTimeout(timer);
    timer = setTimeout(() => void flush(), 1200);
  });
  window.addEventListener('online', () => void flush());
  window.addEventListener('storage', event => {
    if (event.key === 'lime-account-change') {
      blocked = true;
      location.reload();
    }
  });
  $('account-open').addEventListener('click', () => $('account-dialog').showModal());
  $('account-close').addEventListener('click', () => $('account-dialog').close());
  $('account-retry').addEventListener('click', () => void flush());
  $('account-reload').addEventListener('click', () => location.reload());
  $('account-form').addEventListener('submit', async event => {
    event.preventDefault();
    const action = event.submitter?.value || 'login';
    const form = event.currentTarget;
    const buttons = [...form.querySelectorAll('button')];
    buttons.forEach(button => { button.disabled = true; });
    status(action === 'register' ? '正在创建账号…' : '正在登录…');
    try {
      await api(action, 'POST', { username: $('account-username').value, password: $('account-password').value });
      $('account-password').value = '';
      announceChange();
      location.reload();
    } catch (error) { status(error.message); }
    finally { buttons.forEach(button => { button.disabled = false; }); }
  });
  $('account-logout').addEventListener('click', async () => {
    $('account-logout').disabled = true;
    try {
      await flush();
      if (pending && pending !== lastSaved) {
        status('还有配置未同步，请先重试同步，或重新载入云端配置后再退出。');
        return;
      }
      blocked = true;
      await api('logout', 'POST', {});
      announceChange();
      location.reload();
    } catch (error) { blocked = false; status(error.message); }
    finally { $('account-logout').disabled = false; }
  });
  account.ready = (async () => {
    try {
      const result = await api('me');
      account.user = result.user;
      if (result.user) {
        account.storageKey = `${baseKey}:account:${result.user.id}`;
        revision = result.revision;
        const remote = JSON.stringify(result.preferences);
        const previous = localStorage.getItem(account.storageKey);
        // Never silently destroy a locally unsynced copy on a cloud reload.
        if (previous && previous !== remote) localStorage.setItem(`${account.storageKey}:backup`, previous);
        localStorage.setItem(account.storageKey, remote);
        lastSaved = remote;
        status('已登录，云端配置已载入');
      } else status('未登录时配置仅保存在本机。首次登录使用独立的个人配置。');
    } catch (error) {
      // Do not sync under an unverified identity, including when the network is down.
      status(error.message);
    }
    render();
  })();
})();
