// SPDX-License-Identifier: AGPL-3.0-only
import { createChart, CandlestickSeries, LineSeries, HistogramSeries } from './vendor/lightweight-charts-5.2.1.mjs';
import { executePine } from './runtime.mjs?v=20260910-legacy-pine';
import { getCandles, intervals } from './market.mjs';
import { basicTypes, basicScript } from './basic.mjs';

const $ = id => document.getElementById(id);
const template = `//@version=6\nindicator("EMA 双均线", overlay=true)\nfast = input.int(9, "快线周期")\nslow = input.int(21, "慢线周期")\nplot(ta.ema(close, fast), "快线", color.lime, linewidth=2)\nplot(ta.ema(close, slow), "慢线", color.orange, linewidth=2)\n`;
const RANK_QUICK_INTERVALS = ['1', '3', '5', '15', 'D'];
const state = { active: true, context: { symbol: 'BTCUSDT', intervals: ['1', '5', '15', '60', '240', 'D'] }, cards: [], source: '[]', stack: [], applied: [], library: [], current: null, controller: null, running: false };
const ranking = state.ranking = { active: true, context: { side: 'gainers', rankings: { gainers: [], losers: [] } }, cards: new Map(), controller: null, running: false, source: '[]', scripts: [], name: '币安 K 线' };
let editorId = crypto.randomUUID();
window.LimePine = state;
const message = text => { $('pine-status').textContent = text; };
const guestKey = 'lime-pine-guest-library:v1';
const api = (...args) => window.LimeAccount.request(...args);
let refreshTimer;

async function computeStack(scripts, data, symbol, interval, signal) {
  const combined = { plots: [], warnings: [] };
  let pane = 0;
  for (const [index, script] of scripts.entries()) {
    if (signal.aborted) throw new DOMException('已取消', 'AbortError');
    let output;
    try { output = await executePine(script.source, data, symbol, interval, signal); }
    catch (error) { throw new Error(`${script.name}：${error.message}`); }
    if (output.plots.some(plot => !plot.overlay)) pane++;
    for (const plot of output.plots) combined.plots.push({ ...plot, name: `${script.name} / ${plot.name}`, legendName: script.name, legendPlotName: plot.name, pane });
    combined.warnings.push(...output.warnings.map(warning => `${script.name}: ${warning}`));
  }
  return combined;
}
function drawStack() {
  $('pine-stack').replaceChildren();
  if (!state.stack.length) { $('pine-stack').textContent = '叠加列表为空'; return; }
  for (const item of state.stack) {
    const chip = document.createElement('span'); chip.className = 'pine-stack-chip'; chip.append(document.createTextNode(item.name));
    const edit = document.createElement('button'); edit.type = 'button'; edit.textContent = '设置'; edit.setAttribute('aria-label', `设置 ${item.name}`);
    edit.onclick = () => {
      if (item.basic) { basicEditingId = item.id; showBasic(item.basic); $('pine-basic-editor').open = true; }
      else { editorId = item.id; $('pine-source').value = item.source; $('pine-name').value = item.name; $('pine-code-editor').open = true; }
    };
    const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '×'; remove.setAttribute('aria-label', `移除叠加 ${item.name}`);
    remove.onclick = () => { state.stack = state.stack.filter(old => old.id !== item.id); drawStack(); persistConfig(); message('列表已修改，点击“应用到所有图表”。'); };
    chip.append(edit, remove); $('pine-stack').append(chip);
  }
}
function addStack() {
  const source = $('pine-source').value, name = $('pine-name').value.trim() || '自定义指标';
  if (!source.trim() || new TextEncoder().encode(source).length > 65536) { message('请填写源码（最多 64KB）'); return false; }
  const existing = state.stack.find(item => item.id === editorId || item.source === source);
  if (!existing && state.stack.length >= 5) { message('最多叠加 5 份代码，请先移除一个指标'); return false; }
  if (existing) Object.assign(existing, { name, source });
  else state.stack.push({ id: editorId, name, source });
  drawStack(); persistConfig(); message('已加入叠加列表，点击“应用到所有图表”。'); return true;
}
function selectedStack() {
  if (!state.stack.length && $('pine-code-editor').open && !addStack()) return null;
  return state.stack.map(item => ({ ...item }));
}

function drawLibrary() {
  $('pine-library').replaceChildren(new Option('新建指标', ''));
  for (const item of state.library) $('pine-library').add(new Option(item.name, item.id));
  $('pine-library').value = state.current?.id || '';
}
async function loadLibrary() {
  try {
    await window.LimeAccount?.ready;
    state.library = window.LimeAccount?.user ? (await api('indicators')).indicators : JSON.parse(localStorage.getItem(guestKey) || '[]');
    if (!Array.isArray(state.library)) state.library = [];
    drawLibrary();
  } catch (error) { message(`读取指标失败：${error.message}`); }
}
function cleanCharts() {
  for (const card of state.cards) disposeCard(card);
  state.cards = [];
  $('pine-grid').replaceChildren();
}
function anchor(card) {
  const last = card.data.length - 1;
  card.chart.timeScale().setVisibleLogicalRange({ from: 0, to: Math.max(10, last / .8) });
}
function updateCardHeading(card) {
  card.title.textContent = card.kind === 'ranking'
    ? (card.titlePrefix || card.symbol)
    : `${card.titlePrefix || card.symbol} · ${intervals[card.interval]}`;
  for (const button of card.periods || []) {
    const active = button.dataset.pineInterval === card.interval;
    button.classList.toggle('is-active', active);
    button.setAttribute('aria-pressed', String(active));
  }
}
function clearCardStudies(card) {
  for (const series of card.studies) card.chart.removeSeries(series);
  card.studies = [];
  card.legendEntries = [];
  card.legends = [];
  if (card.legend) { card.legend.replaceChildren(); card.legend.hidden = true; }
  card.paneLayoutInitialized = false;
}
function applyCardInterval(card, interval) {
  if (!RANK_QUICK_INTERVALS.includes(interval) || card.interval === interval) return;
  if (card.container === $('pine-grid')) { state.controller?.abort(); state.running = false; }
  else if (card.kind === 'ranking') { ranking.controller?.abort(); ranking.running = false; }
  else if (card.kind === 'watch') { watch.controller?.abort(); watch.running = false; }
  card.interval = interval;
  card.data = [];
  card.hasOlder = true;
  card.loadingOlder = false;
  card.allowAutoHistory = false;
  card.source = '';
  card.lastCalc = 0;
  clearCardStudies(card);
  card.series.setData([]);
  card.root.dataset.pineState = 'loading';
  updateCardHeading(card);
  if (card.reload) void card.reload();
}
function requestOlder(card) {
  if (!card.data.length || !card.hasOlder || card.loadingOlder || state.running || ranking.running || watch.running) return;
  card.loadingOlder = true;
  if (card.container === $('pine-grid')) void runAll(card);
  else if (card.kind === 'ranking') void runRanking(false, card);
  else if (card.kind === 'watch') void runWatch(card);
}
function disposeCard(card) {
  card.resizeObserver?.disconnect();
  card.chart.remove();
  card.root.remove();
}
function makeCard(interval, symbol = state.context.symbol, container = $('pine-grid')) {
  const root = document.createElement('article'); root.className = 'pine-card';
  const header = document.createElement('header');
  const title = document.createElement('strong');
  const periods = [];
  const isRanking = container.id === 'pine-ranking-gainers' || container.id === 'pine-ranking-losers';
  if (isRanking) {
    const periodGroup = document.createElement('div'); periodGroup.className = 'pine-card-periods';
    periodGroup.setAttribute('role', 'group'); periodGroup.setAttribute('aria-label', `${symbol} 快速切换周期`);
    for (const value of RANK_QUICK_INTERVALS) {
      const button = document.createElement('button'); button.type = 'button'; button.dataset.role = 'rank-interval';
      button.dataset.rankInterval = value; button.dataset.pineInterval = value; button.textContent = intervals[value];
      button.title = `切换到 ${intervals[value]}`; button.setAttribute('aria-pressed', 'false');
      periodGroup.append(button); periods.push(button);
    }
    const multiButton = document.createElement('button'); multiButton.type = 'button'; multiButton.dataset.role = 'rank-multi';
    multiButton.textContent = '多周期'; multiButton.title = `在单币多周期视图打开 ${symbol}`; multiButton.setAttribute('aria-label', `打开 ${symbol} 的单币多周期`);
    multiButton.onclick = event => {
      event.stopPropagation();
      window.dispatchEvent(new CustomEvent('lime-ranking-multi-change', { detail: { symbol } }));
    };
    periodGroup.append(multiButton);
    header.append(title, periodGroup);
  } else header.append(title);
  const caption = document.createElement('p'); caption.className = 'pine-caption'; caption.textContent = '等待运行';
  const shell = document.createElement('div'); shell.className = 'pine-chart-shell';
  const host = document.createElement('div'); host.className = 'pine-chart';
  const legend = document.createElement('div'); legend.className = 'pine-chart-legends'; legend.hidden = true;
  legend.setAttribute('aria-label', '指标图例');
  shell.append(host, legend);
  root.append(header, shell, caption); container.append(root);
  const chart = createChart(host, { autoSize: true, height: 300,
    layout: { background: { color: '#0b1411' }, textColor: '#a9beb3', attributionLogo: true,
      panes: { separatorColor: 'rgba(169, 190, 179, 0.2)', separatorHoverColor: 'rgba(221, 251, 130, 0.48)', enableResize: true } },
    grid: { vertLines: { color: '#1a2922' }, horzLines: { color: '#1a2922' } },
    rightPriceScale: { borderColor: 'rgba(169, 190, 179, 0.18)', alignLabels: true },
    timeScale: { timeVisible: true, minBarSpacing: .1, rightOffset: 10 },
    localization: { locale: 'zh-CN' },
  });
  const series = chart.addSeries(CandlestickSeries, { upColor: '#22bd95', downColor: '#ee6371', borderVisible: false,
    wickUpColor: '#22bd95', wickDownColor: '#ee6371', priceFormat: { type: 'price', precision: 6, minMove: .000001 } });
  const card = { root, chart, series, symbol, title, titlePrefix: symbol, periods, interval, caption, container, host, legend,
    kind: isRanking ? 'ranking' : container === $('watch-grid') ? 'watch' : 'multi', data: [], studies: [], legendEntries: [], legends: [],
    source: '', lastCalc: 0, hasOlder: true, loadingOlder: false, allowAutoHistory: false, paneLayoutInitialized: false };
  card.reload = () => container === $('pine-grid') ? runAll(card) : card.kind === 'ranking' ? runRanking(false, card) : runWatch(card);
  updateCardHeading(card);
  for (const button of periods) button.onclick = event => {
    event.stopPropagation();
    if (card.kind === 'ranking') window.dispatchEvent(new CustomEvent('lime-ranking-interval-change', { detail: { symbol: card.symbol, interval: button.dataset.pineInterval } }));
    else applyCardInterval(card, button.dataset.pineInterval);
  };
  const markHistoryGesture = () => { card.allowAutoHistory = true; };
  host.addEventListener('pointerdown', markHistoryGesture, { passive: true });
  host.addEventListener('touchstart', markHistoryGesture, { passive: true });
  host.addEventListener('wheel', markHistoryGesture, { passive: true });
  host.addEventListener('pointerup', () => queueLegendLayout(card), { passive: true });
  chart.timeScale().subscribeVisibleLogicalRangeChange(range => {
    if (card.allowAutoHistory && range && range.from <= 30) requestOlder(card);
  });
  chart.subscribeCrosshairMove(param => updateLegend(card, param));
  if (typeof ResizeObserver === 'function') {
    card.resizeObserver = new ResizeObserver(() => queueLegendLayout(card));
    card.resizeObserver.observe(host);
  }
  return card;
}
function validColor(value) { return typeof value === 'string' && CSS.supports('color', value) ? value : '#b2ed42'; }
function formatLegendValue(value) {
  if (!Number.isFinite(value)) return '—';
  const normalized = Math.abs(value) < 0.00005 ? 0 : value;
  if (Math.abs(normalized) >= 1e9) return normalized.toExponential(3);
  return normalized.toFixed(4);
}
function legendPaneIndex(plot) { return plot.overlay ? 0 : plot.pane || 1; }
function queueLegendLayout(card) {
  if (!card.legend || !card.legends.length) return;
  cancelAnimationFrame(card.legendFrame);
  card.legendFrame = requestAnimationFrame(() => positionLegends(card));
}
function positionLegends(card) {
  if (!card.legend || !card.legends.length) return;
  const panes = typeof card.chart.panes === 'function' ? card.chart.panes() : [];
  for (const item of card.legends) {
    let top = 6;
    for (let index = 0; index < item.pane; index++) top += Number(panes[index]?.getHeight?.() || 0);
    item.element.style.top = `${Math.max(6, top + 4)}px`;
  }
}
function sizeIndicatorPanes(card) {
  if (card.paneLayoutInitialized || typeof card.chart.panes !== 'function') return;
  const panes = card.chart.panes();
  if (panes.length < 2) return;
  const total = card.host.clientHeight || 300;
  const indicatorBudget = Math.max(88, Math.min(Math.round(total * 0.34), 190));
  const paneHeight = Math.max(44, Math.round(indicatorBudget / (panes.length - 1)));
  for (const pane of panes.slice(1)) pane.setHeight(paneHeight);
  card.paneLayoutInitialized = true;
}
function updateLegend(card, param = null) {
  for (const entry of card.legendEntries || []) {
    const point = param?.seriesData?.get(entry.series);
    const value = typeof point?.value === 'number' && Number.isFinite(point.value) ? point.value : entry.lastValue;
    entry.value.textContent = formatLegendValue(value);
  }
}
function renderLegend(card, entries) {
  card.legend.replaceChildren();
  card.legendEntries = entries;
  card.legends = [];
  const panes = new Map();
  for (const entry of entries) {
    const pane = legendPaneIndex(entry.plot);
    if (!panes.has(pane)) panes.set(pane, new Map());
    const groups = panes.get(pane);
    const name = String(entry.plot.legendName || entry.plot.name || '指标').slice(0, 80);
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(entry);
  }
  for (const [pane, groups] of panes) {
    const element = document.createElement('div'); element.className = 'pine-pane-legend';
    element.dataset.pane = String(pane);
    for (const [name, group] of groups) {
      const groupElement = document.createElement('span'); groupElement.className = 'pine-legend-group';
      const title = document.createElement('span'); title.className = 'pine-legend-name'; title.textContent = name;
      groupElement.append(title);
      for (const entry of group) {
        const value = document.createElement('span'); value.className = 'pine-legend-value';
        const plotName = String(entry.plot.legendPlotName || entry.plot.name || '').slice(0, 40);
        if (plotName && plotName !== name) {
          const label = document.createElement('span'); label.className = 'pine-legend-plot'; label.textContent = plotName;
          value.append(label);
        }
        const number = document.createElement('b'); number.className = 'pine-legend-number'; number.style.color = validColor(entry.plot.color); number.textContent = formatLegendValue(entry.lastValue);
        value.append(number); entry.value = number; groupElement.append(value);
      }
      element.append(groupElement);
    }
    card.legend.append(element); card.legends.push({ element, pane });
  }
  card.legend.hidden = !entries.length;
  sizeIndicatorPanes(card);
  updateLegend(card);
  queueLegendLayout(card);
}
function renderPlots(card, output) {
  if (!output || !Array.isArray(output.plots) || output.plots.length > 80) throw new Error('指标输出无效');
  clearCardStudies(card);
  const times = new Set(card.data.map(bar => bar.openTime / 1000));
  const legendEntries = [];
  for (const plot of output.plots) {
    if (!Array.isArray(plot.data) || plot.data.length > 5000) throw new Error('指标输出超过限制');
    const histogram = /histogram|columns/.test(plot.style);
    const series = card.chart.addSeries(histogram ? HistogramSeries : LineSeries, {
      title: String(plot.name).slice(0, 100), color: validColor(plot.color), lineWidth: [1, 2, 3, 4].includes(plot.width) ? plot.width : 1,
      priceLineVisible: false, lastValueVisible: false,
    }, plot.overlay ? 0 : plot.pane || 1);
    const points = [...new Map(plot.data.filter(point => Number.isFinite(point.time) && times.has(point.time)).map(point => [point.time,
      typeof point.value === 'number' && Number.isFinite(point.value) ? { time: point.time, value: point.value, color: validColor(point.color) } : { time: point.time }])).values()].sort((a, b) => a.time - b.time);
    series.setData(points); card.studies.push(series);
    const last = [...points].reverse().find(point => typeof point.value === 'number' && Number.isFinite(point.value));
    legendEntries.push({ plot, series, lastValue: last?.value });
  }
  renderLegend(card, legendEntries);
  return (output.warnings || []).slice(0, 5).map(String).join('；');
}
async function runAll(olderCard = null, refresh = false) {
  if (!state.active || !$('multi-view').classList.contains('is-active') || document.hidden || (refresh && (state.running || state.paused))) return;
  const scripts = state.applied;
  const source = JSON.stringify(scripts);
  if (!refresh) state.paused = false;
  state.controller?.abort();
  const controller = new AbortController(); state.controller = controller;
  state.source = source; state.running = true;
  $('pine-run').disabled = true;
  message('正在获取币安 K 线并运行指标…');
  let failures = 0;
  try {
    // Sequential computations bound memory use; cancellation kills the current Worker.
    for (const card of olderCard ? [olderCard] : state.cards) {
      if (controller.signal.aborted) return;
      try {
        card.caption.textContent = '正在计算…';
        const loaded = await getCandles(card.symbol, card.interval, controller.signal, olderCard ? card.data[0]?.openTime : undefined);
        if (controller.signal.aborted) return;
        const oldRange = card.chart.timeScale().getVisibleLogicalRange();
        const oldFirst = card.data[0]?.openTime;
        const firstRun = !card.data.length;
        card.data = loaded.data;
        card.series.setData(card.data.map(bar => ({ time: bar.openTime / 1000, open: bar.open, high: bar.high, low: bar.low, close: bar.close })));
        const output = await computeStack(scripts, card.data, card.symbol, card.interval, controller.signal);
        if (controller.signal.aborted) return;
        const warning = renderPlots(card, output);
        if (firstRun) anchor(card);
        else if (oldRange && olderCard) {
          const added = card.data.findIndex(bar => bar.openTime === oldFirst);
          if (added >= 0) card.chart.timeScale().setVisibleLogicalRange({ from: oldRange.from + added, to: oldRange.to + added });
        }
        card.source = source;
        card.hasOlder = loaded.hasOlder;
        card.caption.textContent = `${card.data.length} 根 · ${loaded.stale ? '离线缓存，行情可能过期' : '币安行情 · 15 秒更新'}${warning ? ` · ${warning}` : ''}`;
        card.root.dataset.pineState = 'ready';
      } catch (error) {
        if (controller.signal.aborted) return;
        failures++;
        // Never show an old indicator as if a newly edited script succeeded.
        clearCardStudies(card);
        card.caption.textContent = `运行失败：${error.message}`; card.root.dataset.pineState = 'error';
      }
    }
    if (failures) state.paused = true;
    message(failures ? `${failures} 个周期运行失败，详见图表下方。已暂停自动计算，请修改后重新应用。` : '指标已应用到所有图表。修改 input 参数后重新应用；显示结果不保证与 TradingView 完全一致。');
  } finally {
    if (olderCard) olderCard.loadingOlder = false;
    if (state.controller === controller) { state.running = false; $('pine-run').disabled = false; }
  }
}
function setContext(context) {
  if (JSON.stringify(context) === JSON.stringify(state.context) && state.cards.length) return;
  state.controller?.abort(); state.context = context;
  if (!state.active) return;
  cleanCharts(); state.cards = context.intervals.map(interval => makeCard(interval));
  void runAll();
}
function toggle() {
  const editor = $('pine-code-editor'); editor.open = !editor.open;
  $('pine-toggle').setAttribute('aria-pressed', String(editor.open));
  if (editor.open) void loadLibrary();
}
async function save() {
  $('pine-save').disabled = true;
  try {
    const item = { id: state.current?.id || crypto.randomUUID(), revision: state.current?.revision || 0,
      name: $('pine-name').value.trim(), source: $('pine-source').value };
    if (!item.name || item.name.length > 80 || !item.source.trim() || new TextEncoder().encode(item.source).length > 65536) throw new Error('请填写名称和源码（最多 64KB）');
    if (window.LimeAccount?.user) {
      const result = await api('indicators', 'PUT', item); item.revision = result.revision;
    } else {
      if (!state.current && state.library.length >= 20) throw new Error('最多保存 20 个指标');
      item.revision++;
    }
    state.library = [item, ...state.library.filter(old => old.id !== item.id)];
    if (!window.LimeAccount?.user) localStorage.setItem(guestKey, JSON.stringify(state.library));
    state.current = item; drawLibrary();
    message(window.LimeAccount?.user ? '已保存到你的账号，仅本人可读取。' : '已保存到本机；登录后可使用云端指标库。');
  } catch (error) { message(`保存失败：${error.message}`); }
  finally { $('pine-save').disabled = false; }
}
$('pine-source').value = template;
$('pine-toggle').onclick = toggle;
function applyStackToAll() {
  const scripts = selectedStack();
  if (!scripts) return false;
  state.controller?.abort(); ranking.controller?.abort(); ranking.running = false; watch.controller?.abort(); watch.running = false;
  state.applied = scripts;
  ranking.scripts = scripts.map(item => ({ ...item }));
  ranking.source = JSON.stringify(ranking.scripts);
  ranking.name = ranking.scripts.map(item => item.name).join(' + ') || '币安 K 线';
  ranking.paused = false;
  persistConfig();
  for (const card of ranking.cards.values()) card.lastCalc = 0;
  syncRanking(window.LimeRankingContext || ranking.context);
  void runAll();
  message('指标已应用到所有图表。修改 input 参数后重新应用。');
  return true;
}
$('pine-run').onclick = () => { applyStackToAll(); };
$('pine-stack-add').onclick = addStack;
$('pine-stack-clear').onclick = () => {
  state.controller?.abort(); ranking.controller?.abort(); ranking.running = false;
  state.stack = []; state.applied = []; ranking.scripts = []; ranking.source = '[]'; ranking.name = '币安 K 线'; ranking.paused = false;
  drawStack(); void runAll(); for (const card of ranking.cards.values()) card.lastCalc = 0;
  syncRanking(); persistConfig(); message('已清空指标叠加，保留原始 K 线。');
};
$('pine-stop').onclick = () => { state.paused = true; state.controller?.abort(); ranking.controller?.abort(); ranking.running = false; watch.controller?.abort(); watch.running = false; message('已停止运行和自动更新，图中可能保留上次结果；点击“应用到所有图表”恢复'); };
$('pine-save').onclick = () => void save();
$('pine-library').onchange = () => {
  state.current = state.library.find(item => item.id === $('pine-library').value) || null;
  editorId = state.current?.id || crypto.randomUUID();
  $('pine-name').value = state.current?.name || 'EMA 双均线';
  $('pine-source').value = state.current?.source || template;
  message('已载入源码，点击运行应用到图表。');
};
$('pine-delete').onclick = async () => {
  if (!state.current || !confirm(`删除指标“${state.current.name}”？此操作不可恢复。`)) return;
  try {
    if (window.LimeAccount?.user) await api('indicators', 'DELETE', { id: state.current.id, revision: state.current.revision });
    state.library = state.library.filter(item => item.id !== state.current.id);
    if (!window.LimeAccount?.user) localStorage.setItem(guestKey, JSON.stringify(state.library));
    state.current = null; drawLibrary(); message('指标已删除；编辑框中的源码仍保留，可重新保存。');
  } catch (error) { message(error.message); }
};
window.addEventListener('lime-multi-context', event => setContext(event.detail));
if (window.LimeMultiContext) setContext(window.LimeMultiContext);

const rankMessage = text => { $('pine-ranking-status').textContent = text; };
const rankingVisible = () => ranking.active && $('overview-view').classList.contains('is-active') && !document.hidden;
const rankKey = (side, item) => `${side}|${item.symbol}|${item.interval}`;
function syncRanking(context = ranking.context) {
  const current = context.rankings[context.side];
  const signature = context.side + current.map(item => rankKey(context.side, item)).sort().join(',');
  if (signature !== ranking.signature) ranking.controller?.abort();
  ranking.signature = signature;
  ranking.context = context;
  $('pine-ranking-workspace').hidden = !ranking.active;
  $('overview-view').querySelector('.overview-layout').hidden = ranking.active;
  $('pine-ranking-off').hidden = !ranking.scripts.length;
  if (!ranking.active) return;
  const allowed = new Set(Object.entries(context.rankings).flatMap(([side, items]) => items.map(item => rankKey(side, item))));
  for (const [key, card] of ranking.cards) {
    if (!allowed.has(key)) { disposeCard(card); ranking.cards.delete(key); }
  }
  for (const side of ['gainers', 'losers']) $('pine-ranking-' + side).hidden = side !== context.side;
  current.forEach((item, index) => {
    const key = rankKey(context.side, item);
    let card = ranking.cards.get(key);
    if (!card) {
      card = makeCard(item.interval, item.symbol, $('pine-ranking-' + context.side));
      ranking.cards.set(key, card);
    }
    card.root.style.order = index;
    card.titlePrefix = `${String(index + 1).padStart(2, '0')} ${item.symbol}`;
    updateCardHeading(card);
  });
  if (!current.length) rankMessage('当前榜单暂无合约，等待行情更新。');
  // A changed side/set cancels stale work; the same ranking does not interrupt a batch.
  if (ranking.controller?.signal.aborted) ranking.running = false;
  if (rankingVisible()) void runRanking(true);
}
async function runRanking(refresh = false, olderCard = null) {
  if (!rankingVisible() || (refresh && (ranking.running || ranking.paused))) return;
  const cards = olderCard ? [olderCard] : ranking.context.rankings[ranking.context.side].map(item => ranking.cards.get(rankKey(ranking.context.side, item))).filter(Boolean);
  const pending = cards.filter(card => olderCard || !refresh || card.source !== ranking.source || Date.now() - card.lastCalc >= 15000);
  if (!pending.length) return;
  ranking.controller?.abort();
  const controller = ranking.controller = new AbortController();
  ranking.running = true;
  const source = ranking.source;
  const scripts = ranking.scripts;
  let failures = 0, completed = 0;
  try {
    for (const card of pending) {
      if (controller.signal.aborted || !rankingVisible()) return;
      rankMessage(`${ranking.name} · Top20${ranking.context.side === 'gainers' ? '↑' : '↓'} · 计算 ${completed + 1}/${pending.length}`);
      try {
        card.caption.textContent = '正在计算…';
        const loaded = await getCandles(card.symbol, card.interval, controller.signal, olderCard ? card.data[0]?.openTime : undefined);
        if (controller.signal.aborted) return;
        const range = card.chart.timeScale().getVisibleLogicalRange();
        const first = card.data[0]?.openTime;
        card.data = loaded.data;
        card.series.setData(card.data.map(bar => ({ time: bar.openTime / 1000, open: bar.open, high: bar.high, low: bar.low, close: bar.close })));
        const output = await computeStack(scripts, card.data, card.symbol, card.interval, controller.signal);
        if (controller.signal.aborted) return;
        const warning = renderPlots(card, output);
        if (!first) anchor(card);
        else if (olderCard && range) {
          const added = card.data.findIndex(bar => bar.openTime === first);
          if (added >= 0) card.chart.timeScale().setVisibleLogicalRange({ from: range.from + added, to: range.to + added });
        }
        card.source = source; card.lastCalc = Date.now();
        card.hasOlder = loaded.hasOlder;
        card.caption.textContent = `${card.data.length} 根 · ${loaded.stale ? '缓存行情，可能过期' : '币安行情'}${warning ? ' · ' + warning : ''}`;
        card.root.dataset.pineState = 'ready';
      } catch (error) {
        if (controller.signal.aborted) return;
        failures++;
        clearCardStudies(card); card.root.dataset.pineState = 'error'; card.caption.textContent = `运行失败：${error.message}`;
      }
      completed++;
    }
    if (failures) ranking.paused = true;
    rankMessage(failures ? `${failures} 张图失败，已暂停自动计算；编辑指标后重新应用。` : `${ranking.name} · 已应用到所有图表 · 当前 ${cards.length} 张图`);
  } finally {
    if (olderCard) olderCard.loadingOlder = false;
    if (ranking.controller === controller) ranking.running = false;
  }
}
$('pine-ranking-edit').onclick = () => {
  document.querySelector('[data-view="multi"]').click();
  void loadLibrary();
  $('pine-code-editor').open = true;
  $('pine-source').focus();
};
$('pine-ranking-off').onclick = () => {
  ranking.controller?.abort(); ranking.running = false; ranking.scripts = []; ranking.source = '[]'; ranking.name = '币安 K 线'; ranking.paused = false;
  persistConfig();
  syncRanking();
};
window.addEventListener('lime-ranking-context', event => syncRanking(event.detail));
if (window.LimeRankingContext) syncRanking(window.LimeRankingContext);
window.addEventListener('lime-active-view', event => {
  if (event.detail !== 'multi') state.controller?.abort();
  else { if (!state.cards.length) state.cards = state.context.intervals.map(interval => makeCard(interval)); void runAll(null, true); }
  if (event.detail !== 'overview') ranking.controller?.abort();
  else if (ranking.active) syncRanking();
});
const rankTimer = setInterval(() => { if (rankingVisible()) void runRanking(true); }, 15000);
$('pine-workspace').hidden = false; $('multi-grid').hidden = true; $('multi-indicators').hidden = true;
drawStack();
void loadLibrary();
refreshTimer = setInterval(() => void runAll(null, true), 15000);

let basicEditingId = null;
function showBasic(config) {
  const type = config?.type || $('pine-basic-type').value;
  $('pine-basic-type').value = type;
  const kind = basicTypes[type];
  for (let i = 0; i < 3; i++) {
    $('pine-period-label-' + i).hidden = i >= kind.periods.length;
    $('pine-period-' + i).value = config?.periods[i] || kind.periods[i] || 9;
    $('pine-color-label-' + i).hidden = i >= kind.colors;
    $('pine-color-' + i).value = config?.colors[i] || ['#b2ed42', '#ffab52', '#62b6ff'][i];
  }
  $('pine-period-label-0').querySelector('span').textContent = type === 'macd' ? '快线周期' : '周期';
  $('pine-multiplier-label').hidden = type !== 'boll';
  $('pine-multiplier').value = config?.multiplier || 2;
  $('pine-basic-add').textContent = basicEditingId ? '更新叠加设置' : '添加到叠加';
}
$('pine-basic-toggle').onclick = () => { $('pine-basic-editor').open = !$('pine-basic-editor').open; };
$('pine-basic-type').onchange = () => { basicEditingId = null; showBasic(); };
$('pine-basic-add').onclick = () => {
  try {
    if (!basicEditingId && state.stack.length >= 5) throw new Error('最多叠加 5 个指标，请先移除一个');
    const config = { type: $('pine-basic-type').value, periods: [0,1,2].map(i => Number($('pine-period-' + i).value)), colors: [0,1,2].map(i => $('pine-color-' + i).value), multiplier: Number($('pine-multiplier').value) };
    const item = { id: basicEditingId || crypto.randomUUID(), ...basicScript(config), basic: config };
    const index = state.stack.findIndex(old => old.id === item.id);
    if (index >= 0) state.stack[index] = item; else state.stack.push(item);
    basicEditingId = null; showBasic(config); drawStack(); persistConfig(); message('参数和颜色已加入列表，点击“应用到所有图表”。');
  } catch (error) { message(error.message); }
};
showBasic();

const watch = state.watch = { cards: new Map(), controller: null, running: false, context: { items: [], symbols: [] } };
const watchVisible = () => $('watch-view').classList.contains('is-active') && !document.hidden;
async function runWatch(olderCard = null) {
  if (!watchVisible() || watch.running) return;
  const controller = watch.controller = new AbortController(); watch.running = true;
  const scripts = state.applied;
  const source = JSON.stringify(scripts);
  try {
    for (const card of olderCard ? [olderCard] : watch.cards.values()) {
      if (controller.signal.aborted) return;
      try {
        const range = card.chart.timeScale().getVisibleLogicalRange();
        const first = !card.data.length;
        const oldFirst = card.data[0]?.openTime;
        const loaded = await getCandles(card.symbol, card.interval, controller.signal, olderCard ? card.data[0]?.openTime : undefined);
        if (controller.signal.aborted) return;
        card.data = loaded.data;
        card.series.setData(card.data.map(bar => ({ time: bar.openTime / 1000, open: bar.open, high: bar.high, low: bar.low, close: bar.close })));
        const output = await computeStack(scripts, card.data, card.symbol, card.interval, controller.signal);
        if (controller.signal.aborted) return;
        const warning = renderPlots(card, output);
        if (first) anchor(card);
        else if (olderCard && range) {
          const added = card.data.findIndex(bar => bar.openTime === oldFirst);
          if (added >= 0) card.chart.timeScale().setVisibleLogicalRange({ from: range.from + added, to: range.to + added });
        }
        card.source = source;
        card.hasOlder = loaded.hasOlder; card.root.dataset.pineState = 'ready';
        card.caption.textContent = `${card.data.length} 根 · ${loaded.stale ? '缓存行情，可能过期' : '币安行情'}${warning ? ' · ' + warning : ''}`;
      } catch (error) { if (!controller.signal.aborted) { clearCardStudies(card); card.caption.textContent = error.message; card.root.dataset.pineState = 'error'; } }
    }
  } finally { if (olderCard) olderCard.loadingOlder = false; if (watch.controller === controller) watch.running = false; }
}
function syncWatch(context) {
  const signature = JSON.stringify(context.items);
  if (signature !== watch.signature) { watch.controller?.abort(); watch.running = false; }
  watch.signature = signature; watch.context = context;
  const allowed = new Set(context.items.map(item => `${item.id}|${item.symbol}|${item.interval}`));
  for (const [key, card] of watch.cards) if (!allowed.has(key)) { disposeCard(card); watch.cards.delete(key); }
  $('watch-grid').querySelector('.grid-empty-state')?.remove();
  for (const [index, item] of context.items.entries()) {
    const key = `${item.id}|${item.symbol}|${item.interval}`;
    let card = watch.cards.get(key);
    if (!card) {
      card = makeCard(item.interval, item.symbol, $('watch-grid'));
      const controls = document.createElement('div'); controls.className = 'pine-watch-controls';
      const symbol = document.createElement('select'); symbol.setAttribute('aria-label', '自选合约');
      for (const value of context.symbols) symbol.add(new Option(value, value)); symbol.value = item.symbol;
      const interval = document.createElement('select'); interval.setAttribute('aria-label', '自选周期');
      for (const [value, label] of Object.entries(intervals)) interval.add(new Option(label, value)); interval.value = item.interval;
      const edit = remove => window.dispatchEvent(new CustomEvent('lime-watch-edit', { detail: { id: item.id, symbol: symbol.value, interval: interval.value, remove } }));
      symbol.onchange = () => edit(false); interval.onchange = () => edit(false);
      const remove = document.createElement('button'); remove.type = 'button'; remove.textContent = '移除'; remove.onclick = () => edit(true);
      controls.append(symbol, interval, remove); card.root.insertBefore(controls, card.root.children[1]);
      watch.cards.set(key, card);
    }
    card.root.style.order = index;
  }
  if (!context.items.length) { const empty = document.createElement('p'); empty.className = 'grid-empty-state'; empty.textContent = '暂无自选合约，点击添加观察格。'; $('watch-grid').append(empty); }
  void runWatch();
}
window.addEventListener('lime-watch-context', event => syncWatch(event.detail));
window.addEventListener('lime-active-view', event => {
  if (event.detail === 'watch') { if (watch.controller?.signal.aborted) watch.running = false; void runWatch(); }
  else watch.controller?.abort();
});
if (window.LimeWatchContext) syncWatch(window.LimeWatchContext);
const watchTimer = setInterval(() => void runWatch(), 15000);
window.addEventListener('pagehide', () => { watch.controller?.abort(); clearInterval(watchTimer); });

function persistConfig() {
  if (!state.hydrated) return;
  const config = { version: 1, stack: state.stack, multi: state.applied, ranking: ranking.scripts };
  // No candles, plotted values, runtime objects or passwords cross this boundary.
  if (new TextEncoder().encode(JSON.stringify(config)).length > 1000000) {
    $('pine-sync-status').textContent = '指标配置超过 1MB，尚未保存，请减少源码长度。'; return;
  }
  window.dispatchEvent(new CustomEvent('lime-pine-preferences-save', { detail: JSON.parse(JSON.stringify(config)) }));
  $('pine-sync-status').textContent = window.LimeAccount?.user ? '指标配置等待云端同步…' : '指标配置已保存在本浏览器；登录后可跨浏览器同步。';
}
window.addEventListener('lime-account-sync-status', event => { $('pine-sync-status').textContent = event.detail; });
function readScripts(items) {
  if (!Array.isArray(items)) return [];
  return items.slice(0,5).filter(item => item && typeof item.id === 'string' && typeof item.source === 'string' && new TextEncoder().encode(item.source).length <= 65536)
    .map(item => {
      let basic;
      try { if (item.basic) { basicScript(item.basic); basic = item.basic; } } catch { /* Keep usable source even if settings are malformed. */ }
      return { id: item.id.slice(0,64), name: String(item.name || '自定义指标').slice(0,80), source: item.source, ...(basic ? { basic } : {}) };
    });
}
void (async () => {
  await window.LimeAccount?.ready;
  try {
    const saved = JSON.parse(localStorage.getItem(window.LimeAccount?.storageKey || 'lime-contract-radar:v1') || '{}').pinePreferences;
    if (saved?.version === 1) {
      const savedStack = saved.stack?.length ? saved.stack : (saved.multi?.length ? saved.multi : saved.ranking);
      state.stack = readScripts(savedStack); state.applied = readScripts(state.stack); ranking.scripts = readScripts(state.stack);
      ranking.source = JSON.stringify(ranking.scripts); ranking.name = ranking.scripts.map(item => item.name).join(' + ') || '币安 K 线';
      drawStack(); ranking.controller?.abort(); ranking.running = false; syncRanking(); void runAll();
    }
    $('pine-sync-status').textContent = window.LimeAccount?.user ? '个人指标配置已从账号恢复。' : '未登录：配置仅保存在本浏览器。';
  } catch { $('pine-sync-status').textContent = '个人指标配置读取失败，请重新登录或重试。'; }
  state.hydrated = true;
})();
window.addEventListener('pagehide', () => { state.controller?.abort(); ranking.controller?.abort(); clearInterval(refreshTimer); clearInterval(rankTimer); });
