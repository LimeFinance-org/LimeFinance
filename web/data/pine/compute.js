// SPDX-License-Identifier: AGPL-3.0-only
// Appended after the pinned PineTS browser bundle inside a sandboxed dedicated Worker.
const LEGACY_TA_FUNCTIONS = [
  'ema', 'sma', 'rma', 'wma', 'vwma', 'rsi', 'atr', 'stdev', 'highest', 'lowest',
  'change', 'mom', 'roc', 'cross', 'crossover', 'crossunder', 'barssince', 'valuewhen', 'cum',
];
const LEGACY_MATH_FUNCTIONS = ['abs', 'sqrt', 'pow', 'max', 'min', 'log', 'log10', 'exp', 'round', 'floor', 'ceil', 'sign'];
function normalizeSource(source) {
  let normalized = source.replace(/^\uFEFF/, '');
  const version = normalized.match(/^\s*\/\/@version\s*=\s*([4-6])\b/m);
  const legacy = version?.[1] === '4' || (!version && /(?<![\w.])study\s*\(/.test(normalized));
  if (!legacy) return normalized;
  if (version) normalized = normalized.replace(version[0], '//@version=5');
  else normalized = `//@version=5\n${normalized}`;
  normalized = normalized.replace(/(?<![\w.])study\s*\(/, 'indicator(');
  for (const name of LEGACY_TA_FUNCTIONS) normalized = normalized.replace(new RegExp(`(?<![\\w.])${name}\\s*\\(`, 'g'), `ta.${name}(`);
  for (const name of LEGACY_MATH_FUNCTIONS) normalized = normalized.replace(new RegExp(`(?<![\\w.])${name}\\s*\\(`, 'g'), `math.${name}(`);
  return normalized;
}
self.onmessage = async ({ data }) => {
  try {
    const { source, candles, symbol, interval } = data;
    const normalized = typeof source === 'string' ? normalizeSource(source) : '';
    if (typeof source !== 'string' || !/^\s*\/\/@version\s*=\s*[56]\b/m.test(normalized) || /\/\/@PineTS/.test(normalized)) {
      throw new Error('请使用 Pine v5/v6 指标源码；旧版 study 指标可直接兼容');
    }
    if (normalized.length > 65536 || !Array.isArray(candles) || candles.length > 5000) throw new Error('超过源码或 K 线数量限制');
    const executable = normalized.replace(/\/\/[^\n]*/g, '');
    if (/\bstrategy\s*\(/.test(executable)) throw new Error('此版本仅支持 indicator() 指标，不支持 strategy() 回测');
    if (/\brequest\s*\.|^\s*import\s/m.test(executable)) throw new Error('此版本暂不支持 request.* 跨周期/跨品种请求或外部 Pine 库');
    if (!/\bindicator\s*\(/.test(executable)) throw new Error('缺少 indicator() 声明');
    const engine = new PineTSLib.PineTS(candles, symbol, interval);
    engine.setMaxLoops(10000);
    const context = await engine.run(normalized);
    const plots = [];
    const warnings = [];
    for (const [name, plot] of Object.entries(context.plots || {})) {
      const options = plot.options || {};
      if (name.startsWith('__') || ['shape', 'label', 'table', 'drawing_line', 'drawing_box', 'linefill', 'drawing_polyline'].includes(options.style)) {
        if (plot.data.some(point => Array.isArray(point.value) ? point.value.length : point.value != null && point.value !== false && !Number.isNaN(point.value))) warnings.push(`${name}: 暂未显示此绘图类型`);
        continue;
      }
      if (plots.length >= 16) throw new Error('最多支持 16 条绘图序列');
      plots.push({ name: name.slice(0, 100), overlay: options.overlay !== false,
        style: String(options.style || 'line'), width: Math.max(1, Math.min(4, Number(options.linewidth) || 1)),
        color: String(options.color || '#b2ed42'),
        data: plot.data.slice(-5000).map(point => ({ time: point.time / 1000,
          value: typeof point.value === 'number' && Number.isFinite(point.value) ? point.value : null,
          color: String(point.options?.color || options.color || '#b2ed42') })) });
    }
    if (!plots.length) throw new Error('脚本没有可显示的 plot 曲线或柱状图');
    self.postMessage({ plots, warnings });
  } catch (error) { self.postMessage({ error: String(error.message || error).slice(0, 1200) }); }
};
