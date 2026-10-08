/* Experimental only: causal top/bottom + EMA direction signal.
 *
 * Binance raw kline indexes used here:
 *   [0] open time, [2] high, [3] low, [4] close, [6] close time
 * The caller must pass nowMs and must not call this with an unfinished last
 * candle.  This helper is not approved for live orders; the Python OOS report
 * still shows unstable tail risk.
 */

function ema(values, span) {
  var alpha = 2 / (span + 1);
  var out = [];
  for (var i = 0; i < values.length; i++) {
    out.push(i === 0 ? values[i] : alpha * values[i] + (1 - alpha) * out[i - 1]);
  }
  return out;
}

function extremeMean(values, upper) {
  var sorted = values.slice().sort(function (a, b) { return a - b; });
  var n = Math.max(1, Math.floor(sorted.length * 0.1));
  var start = upper ? sorted.length - n : 0;
  var sum = 0;
  for (var i = start; i < start + n; i++) sum += sorted[i];
  return sum / n;
}

function calc(data, options) {
  options = options || {};
  var lookback = Math.max(60, options.lookback || 240);
  var nowMs = Number(options.nowMs);
  if (!Array.isArray(data) || !Number.isFinite(nowMs)) {
    return JSON.stringify({ signal: "NONE", reason: "nowMs_required" });
  }

  // Only completed candles are allowed.  If the exchange sends the current
  // unfinished candle, it is deliberately removed before any calculation.
  var closed = data.filter(function (row) {
    return Array.isArray(row) && row.length > 6 && Number(row[6]) < nowMs;
  });
  if (closed.length < Math.max(lookback + 2, 250)) {
    return JSON.stringify({ signal: "NONE", reason: "warmup" });
  }

  var signalBar = closed[closed.length - 1];
  var previousWindow = closed.slice(closed.length - lookback - 1, closed.length - 1);
  var previousBar = closed[closed.length - 2];
  var highs = previousWindow.map(function (row) { return Number(row[2]); });
  var lows = previousWindow.map(function (row) { return Number(row[3]); });
  var closes = closed.map(function (row) { return Number(row[4]); });
  if (highs.some(function (x) { return !Number.isFinite(x); }) || lows.some(function (x) { return !Number.isFinite(x); })) {
    return JSON.stringify({ signal: "NONE", reason: "bad_price" });
  }

  var top = extremeMean(highs, true);
  var bottom = extremeMean(lows, false);
  var mid = (top + bottom) / 2;
  var e34 = ema(closes, 34);
  var e60 = ema(closes, 60);
  var e80 = ema(closes, 80);
  var e200 = ema(closes, 200);
  var close = closes[closes.length - 1];
  var previousClose = Number(previousBar[4]);
  var bullish = close > Number(signalBar[1]);
  var bearish = close < Number(signalBar[1]);
  var longTrend = close > e34[e34.length - 1] && e34[e34.length - 1] > e60[e60.length - 1] && e60[e60.length - 1] > e80[e80.length - 1] && e80[e80.length - 1] > e200[e200.length - 1];
  var shortTrend = close < e34[e34.length - 1] && e34[e34.length - 1] < e60[e60.length - 1] && e60[e60.length - 1] < e80[e80.length - 1] && e80[e80.length - 1] < e200[e200.length - 1];
  var longReclaim = previousClose <= bottom && close > bottom && bullish;
  var shortReclaim = previousClose >= top && close < top && bearish;
  var useEma = options.useEma !== false;
  var longSignal = longReclaim && (!useEma || longTrend);
  var shortSignal = shortReclaim && (!useEma || shortTrend);

  return JSON.stringify({
    signal: longSignal && !shortSignal ? "LONG" : shortSignal && !longSignal ? "SHORT" : "NONE",
    top: top, bottom: bottom, mid: mid, close: close,
    ema34: e34[e34.length - 1], ema60: e60[e60.length - 1],
    ema80: e80[e80.length - 1], ema200: e200[e200.length - 1],
    longTrend: longTrend, shortTrend: shortTrend,
    lookback: lookback, confirmedCloseTime: Number(signalBar[6])
  });
}

module.exports = { calc: calc };
