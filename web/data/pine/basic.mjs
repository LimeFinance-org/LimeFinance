// SPDX-License-Identifier: AGPL-3.0-only
export const basicTypes = {
  ema: { name: 'EMA 指数均线', periods: [9], colors: 1 },
  sma: { name: 'SMA 简单均线', periods: [20], colors: 1 },
  boll: { name: 'BOLL 布林带', periods: [20], colors: 3 },
  rsi: { name: 'RSI', periods: [14], colors: 1 },
  macd: { name: 'MACD', periods: [12, 26, 9], colors: 3 },
  atr: { name: 'ATR', periods: [14], colors: 1 },
  volume: { name: '成交量', periods: [], colors: 1 },
};
export function basicScript(config) {
  const kind = basicTypes[config.type];
  if (!kind) throw new Error('未知基础指标');
  const periods = kind.periods.map((_, index) => Number(config.periods[index]));
  if (periods.some(n => !Number.isInteger(n) || n < 1 || n > 500)) throw new Error('周期须为 1–500 的整数');
  const colors = config.colors.slice(0, kind.colors);
  if (colors.length !== kind.colors || colors.some(color => !/^#[0-9a-f]{6}$/i.test(color))) throw new Error('颜色无效');
  const [a,b,c] = periods;
  if (config.type === 'macd' && a >= b) throw new Error('MACD 快线周期应小于慢线周期');
  const multiplier = Number(config.multiplier);
  if (config.type === 'boll' && (!Number.isFinite(multiplier) || multiplier <= 0 || multiplier > 10)) throw new Error('布林带倍数须大于 0 且不超过 10');
  const overlay = ['ema','sma','boll'].includes(config.type);
  let body;
  if (['ema','sma','rsi','atr'].includes(config.type)) {
    body = `plot(ta.${config.type}(${config.type === 'atr' ? a : `close, ${a}`}), "${config.type.toUpperCase()}", ${colors[0]}, linewidth=2)`;
  } else if (config.type === 'boll') {
    body = `mid = ta.sma(close, ${a})\ndev = ta.stdev(close, ${a}) * ${multiplier}\nplot(mid, "中轨", ${colors[0]}, linewidth=2)\nplot(mid + dev, "上轨", ${colors[1]}, linewidth=2)\nplot(mid - dev, "下轨", ${colors[2]}, linewidth=2)`;
  } else if (config.type === 'macd') {
    body = `[m, s, h] = ta.macd(close, ${a}, ${b}, ${c})\nplot(m, "MACD", ${colors[0]}, linewidth=2)\nplot(s, "Signal", ${colors[1]}, linewidth=2)\nplot(h, "Hist", ${colors[2]}, style=plot.style_histogram)`;
  } else body = `plot(volume, "成交量", ${colors[0]}, style=plot.style_histogram)`;
  const name = `${kind.name}${periods.length ? ` (${periods.join('/')})` : ''}`;
  return { name, source: `//@version=6\nindicator("${name}", overlay=${overlay})\n${body}\n` };
}
