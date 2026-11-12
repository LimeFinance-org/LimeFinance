"""不设止损的补仓 / 减仓：两个版本，逐日盯市（未平仓浮亏计入权益）。

A. 用户程序去掉止损（其余同 replica.py：15m 趋势翻转开 50 USDT；反向信号时若反向单浮盈 ≥0.2% 则平掉并给本方向补 2 倍；
   补过仓（名义 >100）且浮盈 ≥0.2% 名义 → 全平）。
B. 插针开仓 + 补仓 + 减仓（只做多）：深度 = max(24σ, 5%)，在 收盘 − 深度 挂 1 分钟买单，开 50 USDT；
   补仓：价格 ≤ 均价 − 深度（深度在开仓时固定）且 名义 < 1000 → 买入 2 × 当前数量（挂单，需穿过 0.02%）；
   减仓：数量 > 初始数量 且 价格 ≥ 均价 × 1.002 → 卖出多出部分，只留初始数量（均价不变，同交易所）；
   止盈：价格 ≥ 均价 + 0.8 × 深度 → 全部平仓；无止损、无持仓时间上限。新开仓受熔断（3 笔 / 240 分钟）限制（在合并后按开仓时间执行）。
费用：市价 taker 0.05% + 滑点 0.02%，挂单 maker 0.02%。
每日输出：已实现盈亏、收盘时浮动盈亏、当日最差浮动盈亏（各币当日最差相加，偏保守）、持仓名义。
"""
from __future__ import annotations

import numpy as np
from numba import njit

TAKER, SLIP, MAKER, THROUGH = 0.0005, 0.0002, 0.0002, 0.0002
INIT_USDT, MAX_USDT, TP_RATE = 50.0, 1000.0, 0.002


@njit(cache=True)
def sim_replica_nostop(o, h, l, c, sig_at, sig_dir, start_i, end_i, day, n_days):
    real = np.zeros(n_days); ur_close = np.zeros(n_days); ur_worst = np.zeros(n_days); notion = np.zeros(n_days)
    legs = 0; adds_hist = np.zeros(8, np.int64)
    qty = np.zeros(2); avg = np.zeros(2); adds = np.zeros(2, np.int64); sd = np.array([1.0, -1.0])
    for i in range(max(1, start_i), end_i + 1):
        d = day[i]
        if sig_at[i] != 0:
            p = o[i]; s = sig_dir[i]; mine = 0 if s == 1 else 1; opp = 1 - mine
            if qty[opp] > 0 and sd[opp] * (p - avg[opp]) * qty[opp] >= TP_RATE * qty[opp] * avg[opp]:
                px = p * (1 - sd[opp] * SLIP)
                real[d] += sd[opp] * (px - avg[opp]) * qty[opp] - TAKER * qty[opp] * px
                legs += 1; adds_hist[min(adds[opp], 7)] += 1; qty[opp] = 0.0
                if qty[mine] > 0 and qty[mine] * avg[mine] < MAX_USDT:
                    add = 2 * qty[mine]; px2 = p * (1 + sd[mine] * SLIP)
                    avg[mine] = (avg[mine] * qty[mine] + px2 * add) / (qty[mine] + add); qty[mine] += add
                    real[d] -= TAKER * add * px2; adds[mine] += 1
            if qty[mine] == 0:
                px = p * (1 + sd[mine] * SLIP); qty[mine] = INIT_USDT / p; avg[mine] = px; adds[mine] = 0
                real[d] -= TAKER * qty[mine] * px
        for k in range(2):
            if qty[k] == 0:
                continue
            best = h[i] if k == 0 else l[i]
            if qty[k] * avg[k] > 100.0 and sd[k] * (best - avg[k]) >= TP_RATE * avg[k]:
                px = avg[k] * (1 + sd[k] * TP_RATE) * (1 - sd[k] * SLIP)
                real[d] += sd[k] * (px - avg[k]) * qty[k] - TAKER * qty[k] * px
                legs += 1; adds_hist[min(adds[k], 7)] += 1; qty[k] = 0.0
        w = 0.0
        for k in range(2):
            if qty[k] > 0:
                worst = l[i] if k == 0 else h[i]
                w += sd[k] * (worst - avg[k]) * qty[k]
        if w < ur_worst[d]:
            ur_worst[d] = w
        if i == end_i or day[i + 1] != d:
            u = 0.0; nn = 0.0
            for k in range(2):
                if qty[k] > 0:
                    u += sd[k] * (c[i] - avg[k]) * qty[k]; nn += qty[k] * c[i]
            ur_close[d] = u; notion[d] = nn
    return real, ur_close, ur_worst, notion, legs, adds_hist


@njit(cache=True)
def sim_wick_martingale(o, h, l, c, depth_pct, ok, nxt_ok, start_i, end_i, day, n_days, cooldown, allowed_entry, allowed_add, max_usdt):
    """allowed_entry[i]=False 表示该分钟的新开仓被熔断（由外部按全市场计算）。返回每日序列与逐笔开仓分钟（供熔断）。"""
    real = np.zeros(n_days); ur_close = np.full(n_days, np.nan); ur_worst = np.zeros(n_days); notion = np.full(n_days, np.nan)
    cap = (end_i - start_i) // 4 + 2
    ent = np.full(cap, -1, np.int64); ext = np.full(cap, -1, np.int64); ep_adds = np.zeros(cap, np.int64); ep_pnl = np.zeros(cap); m = 0
    qty = 0.0; avg = 0.0; q0 = 0.0; dep = 0.0; adds = 0; cool = -1; ep_real = 0.0
    for i in range(max(1, start_i), end_i + 1):
        d = day[i]
        if qty == 0.0:
            if ok[i - 1] and nxt_ok[i - 1] and i - 1 >= cool and allowed_entry[i]:
                dep = depth_pct[i - 1] * c[i - 1]; L1 = c[i - 1] - dep
                if l[i] <= L1 * (1 - THROUGH):
                    e = min(L1, o[i]); q0 = INIT_USDT / e; qty = q0; avg = e; adds = 0
                    ep_real = -MAKER * q0 * e; real[d] -= MAKER * q0 * e; ent[m] = i
        else:
            # 补仓（挂在 均价 − 深度）
            Ladd = avg - dep
            if qty * avg < max_usdt * 0.999 and allowed_add[i] and l[i] <= Ladd * (1 - THROUGH):
                px = min(Ladd, o[i]); add = 2 * qty
                avg = (avg * qty + px * add) / (qty + add); qty += add; adds += 1
                fee = MAKER * add * px; real[d] -= fee; ep_real -= fee
            # 止盈（全部）
            tgt = avg + 0.8 * dep
            if h[i] >= tgt * (1 + THROUGH):
                g = (tgt - avg) * qty - MAKER * qty * tgt; real[d] += g; ep_real += g
                ext[m] = i; ep_adds[m] = adds; ep_pnl[m] = ep_real; m += 1
                qty = 0.0; cool = i + cooldown
            elif qty > q0 * 1.0000001 and h[i] >= avg * (1 + TP_RATE) * (1 + THROUGH):
                # 减仓：卖出多出部分，留初始数量
                px = avg * (1 + TP_RATE); ex = qty - q0
                g = (px - avg) * ex - MAKER * ex * px; real[d] += g; ep_real += g; qty = q0
        if qty > 0:
            w = (l[i] - avg) * qty
            if w < ur_worst[d]:
                ur_worst[d] = w
        if i == end_i or day[i + 1] != d:
            ur_close[d] = (c[i] - avg) * qty if qty > 0 else 0.0
            notion[d] = qty * c[i]
    if qty > 0:
        ext[m] = -1; ep_adds[m] = adds; ep_pnl[m] = ep_real + (c[end_i] - avg) * qty; m += 1
    return real, ur_close, ur_worst, notion, ent[:m], ext[:m], ep_adds[:m], ep_pnl[:m]
