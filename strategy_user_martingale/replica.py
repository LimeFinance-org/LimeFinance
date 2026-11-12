"""复现用户 Java 程序（Tasks.java + ScheduledTasks.java，2025-03-21 版本）的开仓 / 补仓 / 平仓逻辑，在历史 1m 数据上回测。

信号（每 5 分钟运行，取最近 100 根 15m K 线，含正在形成的一根；判断用倒数第 2 根 = 最近一根已收盘）
- 窗口内计算：MA14（收盘简单平均）、MACD 柱 = 2×(DIF−DEA)（EMA 以窗口第一根为种子）、
  “增强 RSI”（涨跌幅的 EMA，种子为第一个值；写入位置 n+i 而对应的是第 i+1 根的变化 → 实际滞后 13 根，按原样复现）；
- 趋势：前 30 根为 0；MACD 柱>0 且 最低价>MA14 且 RSI>50 → +1；MACD 柱<0 且 最高价<MA14 且 RSI<50 → −1；否则沿用上一根；
- 倒数第 2 根为 +1、倒数第 3 根为 −1 → 多头信号；反之空头信号。同一根 K 线收盘后的 3 次运行（+0/+5/+10 分钟）都会看到同一信号。
多头信号时（双向持仓，空头对称）：
1. 若有空单且 未实现盈亏 ≥ 0.2% × 空单名义 → 市价平空；平空后若有多单且多单名义 < 1000 USDT → 市价加多 2 × 当前多单数量（补仓，持仓变 3 倍）；
2. 若没有多单 → 市价开多 50 USDT。
平仓任务（每 3 秒，这里按每分钟）：任一方向持仓
- 名义 > 100 USDT（补过仓）且 未实现盈亏 ≥ 0.2% × 名义 → 全部平仓；
- 未实现盈亏 < −20 USDT → 全部平仓（止损）。
成交假设：市价单按下一分钟开盘价成交，taker 0.05% + 滑点 0.02%；止盈止损按触发价成交（止损额外滑点 0.05%）；
分钟内先查止损（偏保守）。资金费计入。币种：在交易、名称不含 USDC/SOL/BTC。
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from numba import njit

TAKER, SLIP, STOP_SLIP = 0.0005, 0.0002, 0.0005
INIT_USDT, MAX_USDT, STOP_USDT, TP_RATE = 50.0, 1000.0, -20.0, 0.002
WIN = 99            # 100 根中去掉正在形成的一根


@njit(cache=True)
def _ema(x, n, out):
    a = 2.0 / (n + 1); out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1 - a) * out[i - 1]


@njit(cache=True)
def trend_signals(c, h, l):
    """对每根 15m K 线 t，用窗口 [t−98, t] 复现 Java 的趋势计算，返回窗口末两根的趋势 (trend[t], trend[t−1])。"""
    n = len(c); cur = np.zeros(n, np.int8); prev = np.zeros(n, np.int8)
    e12 = np.empty(WIN); e26 = np.empty(WIN); dif = np.empty(WIN); dea = np.empty(WIN)
    g = np.empty(WIN - 1); lo = np.empty(WIN - 1); ag = np.empty(WIN - 1); al = np.empty(WIN - 1)
    for t in range(WIN - 1, n):
        w = c[t - WIN + 1:t + 1]; wh = h[t - WIN + 1:t + 1]; wl = l[t - WIN + 1:t + 1]
        _ema(w, 12, e12); _ema(w, 26, e26)
        for i in range(WIN):
            dif[i] = e12[i] - e26[i]
        _ema(dif, 9, dea)
        for i in range(1, WIN):
            d = w[i] - w[i - 1]; g[i - 1] = d if d > 0 else 0.0; lo[i - 1] = -d if d < 0 else 0.0
        _ema(g, 14, ag); _ema(lo, 14, al)
        tr_prev = 0
        for i in range(WIN):
            if i < 30:
                tr = 0
            else:
                ma = 0.0
                for j in range(14):
                    ma += w[i - j]
                ma /= 14
                k = i - 14                                     # RSI 写入位置 n+k 对应 avgGains[k]
                if k >= 0 and k < WIN - 1:
                    rsi = 100.0 if al[k] == 0 else 100.0 - 100.0 / (1 + ag[k] / al[k])
                else:
                    rsi = np.nan
                macd = 2 * (dif[i] - dea[i])
                if macd > 0 and wl[i] > ma and rsi > 50:
                    tr = 1
                elif macd < 0 and wh[i] < ma and rsi < 50:
                    tr = -1
                else:
                    tr = tr_prev
            if i == WIN - 2:
                prev[t] = tr
            if i == WIN - 1:
                cur[t] = tr
            tr_prev = tr
    return cur, prev


@njit(cache=True)
def simulate(o, h, l, c, sig_at, sig_dir, end_i):
    """o/h/l/c：1m；sig_at[i]≠0 表示第 i 分钟开盘时有一次信号检查（方向 sig_dir[i]）。
    返回逐笔“腿”记录：方向、开仓分钟、平仓分钟、平均价、最大名义、补仓次数、平仓价、原因（0 止损 1 止盈(补仓后) 2 信号平仓 3 区间结束）、毛盈亏 USDT、手续费 USDT。"""
    cap = 200000
    rec_side = np.zeros(cap, np.int8); rec_t0 = np.zeros(cap, np.int64); rec_t1 = np.zeros(cap, np.int64)
    rec_avg = np.zeros(cap); rec_notional = np.zeros(cap); rec_adds = np.zeros(cap, np.int64)
    rec_px = np.zeros(cap); rec_reason = np.zeros(cap, np.int8); rec_pnl = np.zeros(cap); rec_fee = np.zeros(cap)
    m = 0
    qty = np.zeros(2); avg = np.zeros(2); t0 = np.zeros(2, np.int64); adds = np.zeros(2, np.int64); fee = np.zeros(2); mx = np.zeros(2)
    sd = np.array([1.0, -1.0])            # 0 = 多腿, 1 = 空腿
    for i in range(1, end_i + 1):
        # 1) 信号检查（按本分钟开盘价）
        if sig_at[i] != 0:
            p = o[i]; s = sig_dir[i]
            mine = 0 if s == 1 else 1; opp = 1 - mine
            if qty[opp] > 0:
                up = sd[opp] * (p - avg[opp]) * qty[opp]
                if up >= TP_RATE * qty[opp] * avg[opp]:
                    px = p * (1 - sd[opp] * SLIP); f = fee[opp] + TAKER * qty[opp] * px
                    rec_side[m] = sd[opp]; rec_t0[m] = t0[opp]; rec_t1[m] = i; rec_avg[m] = avg[opp]; rec_notional[m] = mx[opp]
                    rec_adds[m] = adds[opp]; rec_px[m] = px; rec_reason[m] = 2; rec_pnl[m] = sd[opp] * (px - avg[opp]) * qty[opp]; rec_fee[m] = f; m += 1
                    qty[opp] = 0.0
                    if qty[mine] > 0 and qty[mine] * avg[mine] < MAX_USDT:
                        add = 2 * qty[mine]; px2 = p * (1 + sd[mine] * SLIP)
                        avg[mine] = (avg[mine] * qty[mine] + px2 * add) / (qty[mine] + add); qty[mine] += add
                        fee[mine] += TAKER * add * px2; adds[mine] += 1; mx[mine] = max(mx[mine], qty[mine] * avg[mine])
            if qty[mine] == 0:
                px = p * (1 + sd[mine] * SLIP); qty[mine] = INIT_USDT / p; avg[mine] = px; t0[mine] = i; adds[mine] = 0
                fee[mine] = TAKER * qty[mine] * px; mx[mine] = qty[mine] * px
        # 2) 每分钟止损 / 止盈检查（用本分钟最差 / 最好价）
        for k in range(2):
            if qty[k] == 0:
                continue
            worst = l[i] if k == 0 else h[i]; best = h[i] if k == 0 else l[i]
            notional = qty[k] * avg[k]
            stop_px = avg[k] + sd[k] * STOP_USDT / qty[k]
            hit_stop = sd[k] * (worst - avg[k]) * qty[k] < STOP_USDT
            tp_px = avg[k] * (1 + sd[k] * TP_RATE)
            hit_tp = notional > 100.0 and sd[k] * (best - avg[k]) * qty[k] >= TP_RATE * notional
            if hit_stop or hit_tp:
                if hit_stop:
                    px = (o[i] if sd[k] * (o[i] - stop_px) < 0 else stop_px) * (1 - sd[k] * STOP_SLIP); rs = 0
                else:
                    px = tp_px * (1 - sd[k] * SLIP); rs = 1
                f = fee[k] + TAKER * qty[k] * px
                rec_side[m] = sd[k]; rec_t0[m] = t0[k]; rec_t1[m] = i; rec_avg[m] = avg[k]; rec_notional[m] = mx[k]
                rec_adds[m] = adds[k]; rec_px[m] = px; rec_reason[m] = rs; rec_pnl[m] = sd[k] * (px - avg[k]) * qty[k]; rec_fee[m] = f; m += 1
                qty[k] = 0.0
    for k in range(2):
        if qty[k] > 0:
            px = c[end_i]; f = fee[k] + TAKER * qty[k] * px
            rec_side[m] = sd[k]; rec_t0[m] = t0[k]; rec_t1[m] = end_i; rec_avg[m] = avg[k]; rec_notional[m] = mx[k]
            rec_adds[m] = adds[k]; rec_px[m] = px; rec_reason[m] = 3; rec_pnl[m] = sd[k] * (px - avg[k]) * qty[k]; rec_fee[m] = f; m += 1
    return (rec_side[:m], rec_t0[:m], rec_t1[:m], rec_avg[:m], rec_notional[:m], rec_adds[:m], rec_px[:m], rec_reason[:m],
            rec_pnl[:m], rec_fee[:m])


REASONS = np.array(["止损", "补仓后止盈", "信号平仓", "区间结束"])


def run_symbol(df: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    """df：1m（open_time, open, high, low, close, contig）。15m 信号在 K 线收盘后的第 0/5/10 分钟开盘时检查。"""
    t = df.open_time.to_numpy()
    b = df.set_index(pd.to_datetime(t, unit="ms"))[["open", "high", "low", "close"]].resample("15min", label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    cur, prev = trend_signals(b.close.to_numpy(), b.high.to_numpy(), b.low.to_numpy())
    flip = np.where((cur == 1) & (prev == -1), 1, np.where((cur == -1) & (prev == 1), -1, 0))
    close_ms = b.index.as_unit("ns").asi8 // 1_000_000 + 15 * 60_000           # 毫秒；显式转 ns 避免单位歧义
    sig_at = np.zeros(len(df), np.int8); sig_dir = np.zeros(len(df), np.int8)
    for off in (0, 5, 10):
        idx = np.searchsorted(t, close_ms[flip != 0] + off * 60_000)
        ok = (idx < len(t)) & (t[np.minimum(idx, len(t) - 1)] == close_ms[flip != 0] + off * 60_000)
        sig_at[idx[ok]] = 1; sig_dir[idx[ok]] = flip[flip != 0][ok]
    a = int(np.searchsorted(t, pd.Timestamp(start).value // 1_000_000)); z = int(np.searchsorted(t, pd.Timestamp(end).value // 1_000_000, side="right") - 1)
    sig_at[:a] = 0
    r = simulate(df.open.to_numpy(), df.high.to_numpy(), df.low.to_numpy(), df.close.to_numpy(), sig_at, sig_dir, z)
    tr = pd.DataFrame({"side": r[0], "open_time": pd.to_datetime(t[r[1]], unit="ms"), "close_time": pd.to_datetime(t[r[2]], unit="ms"),
                       "avg_price": r[3], "max_notional": r[4], "adds": r[5], "exit_price": r[6], "reason": REASONS[r[7]],
                       "gross_usdt": r[8], "fee_usdt": r[9]})
    tr["net_usdt"] = tr.gross_usdt - tr.fee_usdt
    return tr
