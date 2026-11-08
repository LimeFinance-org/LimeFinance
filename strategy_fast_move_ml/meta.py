"""v2 辅助：三重障碍结果（二次确认模型的目标）与“按方向对齐”的特征。"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config_v2 as C
from labeling import njit


@njit(cache=True)
def triple_barrier(o, h, l, sig, contig, tp, sl, horizon):
    """返回 (long, short)：1 = 先到达止盈，0 = 先止损或超时，-1 = 数据不足/遇缺口（不可用）。"""
    n = len(o)
    out_l = np.full(n, -1, np.int8); out_s = np.full(n, -1, np.int8)
    for i in range(n - 1):
        if not contig[i + 1] or not (sig[i] > 0):
            continue
        e = o[i + 1]
        up_l = e * (1 + tp * sig[i]); dn_l = e * (1 - sl * sig[i])
        dn_s = e * (1 - tp * sig[i]); up_s = e * (1 + sl * sig[i])
        rl = -2; rs = -2
        end = min(n, i + 1 + horizon)
        gap = False
        for j in range(i + 1, end):
            if j > i + 1 and not contig[j]:
                gap = True
                break
            if rl == -2:
                if l[j] <= dn_l:
                    rl = 0
                elif h[j] >= up_l:
                    rl = 1
            if rs == -2:
                if h[j] >= up_s:
                    rs = 0
                elif l[j] <= dn_s:
                    rs = 1
            if rl != -2 and rs != -2:
                break
        complete = (end == i + 1 + horizon) and not gap
        out_l[i] = rl if rl != -2 else (0 if complete else -1)
        out_s[i] = rs if rs != -2 else (0 if complete else -1)
    return out_l, out_s


# 方向性特征：做空时取相反数
SIGNED = ([f"ret_{k}" for k in (1, 3, 5, 15, 30, 60, 240, 1440, 10080)]
          + [f"taker_{k}" for k in (1, 5, 15, 60)] + [f"ema{n}_dist" for n in (15, 60, 240, 1440)]
          + ["body", "btc_ret_1", "btc_ret_5", "btc_ret_15", "btc_ret_60", "btc_taker_5",
             "rel_ret_15", "rel_ret_60", "fund_last", "fund_mean3"])
# 成对特征：做空时互换并取相反数（高点 ↔ 低点）
PAIRS = ([(f"brk_hi_{n}", f"brk_lo_{n}") for n in (60, 240, 1440)]
         + [(f"dist_hi_{n}", f"dist_lo_{n}") for n in (60, 240, 1440)]
         + [("btc_brk_hi_240", "btc_brk_lo_240")])
SWAP = [("upper_wick", "lower_wick")]          # 做空时互换，不变号
FLIP01 = [f"rng_pos_{n}" for n in (60, 240, 1440)]  # 做空时 1 - x


def aligned(X: pd.DataFrame, side: int, p_side, p_other) -> pd.DataFrame:
    A = X.copy()
    if side == -1:
        for c in SIGNED:
            if c in A:
                A[c] = -A[c]
        for a, b in PAIRS:
            if a in A and b in A:
                A[a], A[b] = -X[b], -X[a]
        for a, b in SWAP:
            if a in A and b in A:
                A[a], A[b] = X[b], X[a]
        for c in FLIP01:
            if c in A:
                A[c] = 1 - X[c]
    A["p_side"] = np.asarray(p_side, np.float32)
    A["p_other"] = np.asarray(p_other, np.float32)
    A["side"] = np.int8(side)
    return A


def rule_ok(df: pd.DataFrame, side: int) -> np.ndarray:
    s = side
    ok = (df["vol_surge_5"].to_numpy() >= C.RULE_VOL_SURGE_5) & (s * df["taker_5"].to_numpy() >= C.RULE_TAKER_5)
    btc = (df["symbol"].to_numpy() == "BTCUSDT") | (s * df["btc_ret_15"].to_numpy() >= C.RULE_BTC_RET_15)
    return ok & btc
