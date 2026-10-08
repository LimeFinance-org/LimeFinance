// Browser-only WebView bridge for startup checks. Uses the example config and no API keys.
(() => {
  const params = new URLSearchParams(location.search);
  const test = window.__uiTest = { errors: [], stateCalls: 0, saved: [], starts: [], events: [], running: false, failSave: false };
  let config;
  window.addEventListener('error', event => test.errors.push(event.message));
  window.addEventListener('unhandledrejection', event => test.errors.push(String(event.reason)));
  window.getState = async () => {
    test.stateCalls++;
    if (params.has('defer')) {
      await new Promise(resolve => { test.releaseState = resolve; });
    }
    if (!config) {
      config = await fetch(new URL('config.example.json', location.href)).then(response => response.json());
      config.protectionMode = params.get('mode') || 'grid';
      config.manualGridReplenishMode = params.get('replenish') || 'none';
      config.manualGridReplenish = config.manualGridReplenishMode !== 'none';
      config.tsStopLossPercent = 0;
    }
    return {
      cfg: { ...config }, testnet: true, keySet: false, tgSet: false,
      rt: { running: test.running, rows: [] },
      nd: { running: false, rows: [] },
      grid: { running: false, rows: [], backtest: null },
      logs: [],
    };
  };
  window.saveConfig = async payload => {
    test.events.push('save');
    if (test.failSave) throw new Error('模拟配置保存失败');
    test.saved.push({ ...payload });
    const oldMode = config.manualGridReplenishMode;
    config = { ...config, ...payload };
    if (test.ignoreModeSave) config.manualGridReplenishMode = oldMode;
  };
  window.startRT = async () => {
    test.events.push('start');
    test.starts.push({ ...config });
    test.running = true;
  };
  window.stopRT = async () => { test.running = false; };
  window.alert = message => { test.lastAlert = String(message); };
})();
