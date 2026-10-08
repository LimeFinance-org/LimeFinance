// Usage: node tests/ui-startup.cjs [path-to-agent-browser] [browser-executable]
// Loads the real embedded HTML with a mock WebView bridge. Never runs a trading strategy.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const cli = process.argv[2] || 'agent-browser';
const session = `lime-ui-startup-${process.pid}`;
const source = path.resolve(__dirname, '..');
const pageUrl = pathToFileURL(path.join(source, 'ui.html')).href;
const launch = ['--allow-file-access', '--headed', 'false', '--init-script', path.join(__dirname, 'ui-webview-mock.js')];
if (process.argv[3]) launch.push('--executable-path', process.argv[3]);
function command(...args) {
  return new Promise((resolve, reject) => {
    const child = spawn(cli, ['--session', session, '--json', ...args], {
      windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'],
    });
    let output = '', stderr = '';
    const timer = setTimeout(() => { child.kill(); reject(new Error(`Browser command timed out: ${args.join(' ')}\n${stderr}`)); }, 20000);
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.on('error', error => { clearTimeout(timer); reject(error); });
    child.stdout.on('data', chunk => {
      output += chunk;
      if (!output.includes('\n')) return;
      clearTimeout(timer);
      // Windows browser daemons can inherit pipes; the complete JSON reply is the command result.
      child.stdout.destroy(); child.stderr.destroy(); child.unref();
      try {
        const result = JSON.parse(output);
        assert.ok(result.success, result.error || output);
        resolve(result.data);
      } catch (error) { reject(error); }
    });
  });
}
async function evaluate(script) { return (await command('eval', script)).result; }
async function snapshot() {
  return evaluate(`(() => ({
    errors: window.__uiTest.errors,
    ready: !!window.formReady,
    calls: window.__uiTest.stateCalls,
    grid: document.getElementById('protectionGrid').checked,
    fields: ['activation', 'callback', 'tsStopLoss', 'autoReentry', 'manualGridRange', 'manualGridLevels', 'manualGridReplenishMode', 'manualGridReplenish', 'poll']
      .filter(id => getComputedStyle(document.getElementById(id).closest('.field')).display !== 'none'),
    replenish: document.querySelector('input[name="manualGridReplenishModeRadio"]:checked')?.value,
    profitExpandVisible: getComputedStyle(document.getElementById('manualGridProfitExpand').closest('.field')).display !== 'none',
    profitExpandChecked: document.getElementById('manualGridProfitExpand').checked,
    stopLoss: document.getElementById('tsStopLoss').value,
    startDisabled: document.querySelector('#tab-rt [data-action="startRT"]').disabled,
  }))()`);
}
function verifyFields(actual, grid) {
  assert.deepEqual(actual.errors, [], 'startup JavaScript errors');
  assert.equal(actual.grid, grid);
  assert.deepEqual(actual.fields, grid
    ? ['manualGridRange', 'manualGridLevels', 'manualGridReplenishMode']
    : ['activation', 'callback', 'tsStopLoss', 'autoReentry']);
}
async function main() {
try {
  await command(...launch, 'open', `${pageUrl}?defer=1`);
  let state = await snapshot();
  verifyFields(state, true);
  assert.equal(state.ready, false, 'default fields must be correct even before getState resolves');
  assert.equal(state.startDisabled, true, 'startup must wait until the saved settings have loaded');
  assert.ok(state.calls > 0, 'startup must begin refreshing state');
  assert.equal(state.replenish, 'none');
  assert.equal(state.profitExpandVisible, false, 'profit expansion must only appear for dual hedge mode');
  console.log('PASS: grid-only first screen before config arrives, without any clicks');

  for (const mode of ['grid', 'trailing']) {
    for (const replenish of ['none', 'same', 'step', 'hedge']) {
      await command('open', `${pageUrl}?mode=${mode}&replenish=${replenish}`);
      await evaluate(`new Promise(resolve => {
        const start = Date.now();
        const check = () => window.formReady || window.__uiTest.errors.length || Date.now() - start > 3000
          ? resolve(true) : setTimeout(check, 20);
        check();
      })`);
      state = await snapshot();
      verifyFields(state, mode === 'grid');
      assert.equal(state.ready, true, 'saved config must load at startup');
      assert.equal(state.replenish, replenish);
      if (mode === 'grid' && ['step', 'hedge'].includes(replenish)) {
        const note = await evaluate('document.querySelector("#tab-rt .config-note").textContent');
        assert.ok(note.includes('101减仓→99回补→100减仓→98回补'), 'both dynamic modes must explain the moving long cycle');
        assert.ok(note.includes('99减仓→101回补→100减仓→102回补'), 'both dynamic modes must explain the moving short cycle');
      }
      assert.equal(state.stopLoss, '0', 'zero stop loss must remain valid');
      console.log(`PASS: ${mode}/${replenish} loaded without any clicks`);
    }
  }

  await command('check', '#protectionGrid');
  verifyFields(await snapshot(), true);
  await command('check', '#manualGridReplenishSame');
  assert.equal((await snapshot()).replenish, 'same');
  assert.equal((await snapshot()).profitExpandVisible, false);
  await command('check', '#manualGridReplenishHedge');
  state = await snapshot();
  assert.equal(state.replenish, 'hedge');
  assert.equal(state.profitExpandVisible, true);
  assert.equal(state.profitExpandChecked, false, 'profit expansion must default off');
  await command('check', '#manualGridProfitExpand');
  await command('click', '#tab-rt .save-config');
  const saved = await evaluate('window.__uiTest.saved.at(-1)');
  assert.equal(saved.protectionMode, 'grid');
  assert.equal(saved.manualGridReplenishMode, 'hedge');
  assert.equal(saved.manualGridReplenish, true);
  assert.equal(saved.manualGridProfitExpand, true);
  assert.equal(saved.pollMs, 200);
  await command('check', '#protectionTrailing');
  verifyFields(await snapshot(), false);
  await command('check', '#protectionGrid');
  verifyFields(await snapshot(), true);
  console.log('PASS: mode switching, replenishment selection and save payload');

  for (const oldMode of ['step', 'same', 'hedge']) {
    await command('open', `${pageUrl}?mode=grid&replenish=${oldMode}`);
    await evaluate('new Promise(resolve => { const check = () => window.formReady ? resolve(true) : setTimeout(check, 20); check(); })');
    await command('check', '#manualGridReplenishNone');
    // A stale hidden legacy select must never override the visible radio choice.
    await evaluate('document.getElementById("manualGridReplenishMode").value = "step"');
    await command('fill', '#manualGridRange', '8');
    await command('fill', '#manualGridLevels', '20');
    await command('click', '#tab-rt [data-action="startRT"]');
    const started = await evaluate('window.__uiTest');
    assert.equal(started.starts.length, 1, 'start must run exactly once');
    assert.equal(started.starts[0].manualGridReplenishMode, 'none', 'start must use the visible none selection, not the previously saved mode');
    assert.equal(started.starts[0].manualGridReplenish, false);
    assert.equal(started.starts[0].manualGridRangePercent, 8);
    assert.equal(started.starts[0].manualGridLevels, 20);
    assert.deepEqual(started.events, ['save', 'start'], 'the selected settings must be saved before starting');
    console.log(`PASS: ${oldMode} -> none starts with current 8%/20 settings without a separate save click`);
  }

  await command('click', '#tab-rt [data-action="stopRT"]');
  await command('check', '#manualGridReplenishStep');
  await evaluate('window.__uiTest.failSave = true; window.__uiTest.events = [];');
  await command('click', '#tab-rt [data-action="startRT"]');
  const failed = await evaluate('window.__uiTest');
  assert.equal(failed.starts.length, 1, 'failed saving must prevent another start');
  assert.deepEqual(failed.events, ['save']);
  assert.match(failed.lastAlert, /保存失败/);
  console.log('PASS: saving failure blocks startup instead of using stale configuration');

  await evaluate('window.__uiTest.failSave = false; window.__uiTest.ignoreModeSave = true; window.__uiTest.events = [];');
  await command('click', '#tab-rt [data-action="startRT"]');
  const mismatch = await evaluate('window.__uiTest');
  assert.equal(mismatch.starts.length, 1, 'a mismatched backend mode must prevent startup');
  assert.deepEqual(mismatch.events, ['save']);
  assert.match(mismatch.lastAlert, /模式.*不一致/);
  console.log('PASS: backend mode readback mismatch blocks startup');
} finally {
  await command('close');
}
}
main().catch(error => { console.error(error); process.exitCode = 1; });
