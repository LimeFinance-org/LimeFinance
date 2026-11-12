"""把用户程序的“补仓 / 减仓”思路接到插针多单（方案 C：深度 = max(24σ, 5%)，止盈 0.8×深度，止损 1.0×深度，120 分钟）上，初筛。

- 补仓（ladder）：第 1 张买单挂在 L1 = 收盘 − 深度（只挂 1 分钟，同原方案）。L1 成交后，在 L2 = 收盘 − m×深度 挂第 2 张买单（数量 = a × 第 1 张），
  持续到平仓；止损价 = 收盘 − (m + 0.5)×深度（在 L2 下方再留半个深度）；止盈价不变（L1 + 0.8×深度），补仓后同一止盈价对应更大的利润。
- 减仓（partial）：L1 成交后，价格到 L1 + p×深度 先平掉 f 的仓位，剩余仓位止损移到开仓价，止盈提到 L1 + r2×深度。
- 风险统一：每笔按“最坏情况（全部成交后止损）亏 1R”定仓位，R = 净盈亏 ÷ 最坏亏损。
- 成交、费用：同插针研究（挂单需穿过 0.02%，maker 0.02%；止损 taker 0.05% + 滑点；分钟内先止损后止盈；成交分钟只检查止损）。
"""
from __future__ import annotations

import numpy as np
from numba import njit

MAKER, TAKER, STOP_SLIP, MKT_SLIP, THROUGH = 0.0002, 0.0005, 0.0005, 0.0002, 0.0002


@njit(cache=True)
def kernel(o, h, l, c, depth_pct, ok, nxt_ok, m, a, p, f, r2, r, s, horizon, cooldown):
    """返回每笔：开始分钟、结束分钟、是否补仓、R、净收益（相对第 1 张名义）、最小止盈净收益（第 1 张）"""
    n = len(o); cap = n // 4 + 2
    t0 = np.empty(cap, np.int64); t1 = np.empty(cap, np.int64); added = np.zeros(cap, np.int8); Rr = np.empty(cap); netp = np.empty(cap)
    k = 0; i = 1; cool = -1
    while i < n:
        if not (ok[i - 1] and nxt_ok[i - 1] and i - 1 >= cool):
            i += 1; continue
        ref = c[i - 1]; d = depth_pct[i - 1] * ref
        L1 = ref - d
        if not (l[i] <= L1 * (1 - THROUGH)):
            i += 1; continue
        e1 = min(L1, o[i]); q1 = 1.0
        ladder = m > 0
        L2 = ref - m * d if ladder else 0.0
        stop = (ref - (m + 0.5) * d) if ladder else (e1 - s * d)
        tgt = e1 + r * d
        stop0 = stop                       # 最初止损价，用于计算最坏亏损（减仓后止损会上移）
        q2 = 0.0; e2 = 0.0
        part_done = False; qrem = 1.0
        realized = 0.0; fees = MAKER * e1 * q1
        j = i; end = -1; px_exit = 0.0
        last = min(n - 1, i + horizon - 1)
        while j <= last:
            if j > i and not nxt_ok[j - 1]:
                px_exit = c[j - 1]; end = j - 1; fees += TAKER * px_exit * (qrem + q2); break
            # 补仓单成交（挂单需穿过）
            if ladder and q2 == 0.0 and l[j] <= L2 * (1 - THROUGH):
                e2 = min(L2, o[j]) if j > i else L2; q2 = a * q1; fees += MAKER * e2 * q2
            # 止损
            if (j > i and o[j] <= stop) or l[j] <= stop:
                px_exit = (o[j] if (j > i and o[j] <= stop) else stop) * (1 - STOP_SLIP); end = j
                fees += TAKER * px_exit * (qrem + q2); break
            if j > i:
                # 减仓
                if p > 0 and not part_done and h[j] >= (e1 + p * d) * (1 + THROUGH):
                    pp = e1 + p * d; realized += f * (pp - e1); fees += MAKER * pp * f
                    qrem = 1.0 - f; part_done = True; stop = max(stop, e1); tgt = e1 + r2 * d
                # 止盈（全部剩余）
                if h[j] >= tgt * (1 + THROUGH):
                    px_exit = tgt; end = j; fees += MAKER * px_exit * (qrem + q2); break
            j += 1
        if end < 0:
            if last + 1 < n:
                px_exit = o[last + 1] * (1 - MKT_SLIP); end = last + 1
            else:
                px_exit = c[last]; end = last
            fees += TAKER * px_exit * (qrem + q2)
        pnl = realized + qrem * (px_exit - e1) + (q2 * (px_exit - e2) if q2 > 0 else 0.0) - fees
        # 最坏情况亏损（全部成交后止损，按止损价）
        if ladder:
            worst = q1 * (e1 - stop0) + a * q1 * (L2 - stop0) + MAKER * (e1 + a * L2) + TAKER * stop0 * (1 + a)
        else:
            worst = q1 * (e1 - stop0) + MAKER * e1 + TAKER * stop0
        t0[k] = i; t1[k] = end; added[k] = 1 if q2 > 0 else 0; Rr[k] = pnl / worst; netp[k] = pnl / e1; k += 1
        cool = end + cooldown; i = end + 1
    return t0[:k], t1[:k], added[:k], Rr[:k], netp[:k]
