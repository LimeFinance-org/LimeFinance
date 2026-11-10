"""组合模拟：按风险比例下单 + 复利；全市场熔断；比重与仓位扫描。

- 下单：每笔名义 = 该策略风险比例 f × 进场时的权益 ÷ 止损距离；单笔名义 ≤ MAX_NOTIONAL 倍权益，
  同时持仓总名义 ≤ MAX_GROSS 倍权益（超出则这笔不开）；
  平仓时把 名义 × 净收益率 计入权益（复利）。权益曲线按平仓时刻计算（未逐分钟盯市，持仓中的浮亏不计入回撤）。
- 全市场熔断（只作用于插针策略）：若某笔成交之前 W 分钟内（严格早于本分钟），所有币合计已有 ≥ K 笔插针成交，
  则这笔不做。只用当时已发生的成交，按时间顺序执行。
"""
from __future__ import annotations

import numpy as np
import pandas as pd

MAX_NOTIONAL = 1.0      # 单笔名义上限（倍权益）
MAX_GROSS = 3.0         # 同时持仓总名义上限（倍权益），超出则这笔不开


def breaker(tr: pd.DataFrame, K: int, W: int) -> pd.DataFrame:
    """对插针交易应用熔断，返回保留的交易。"""
    w = tr[tr.strategy == "WICK"].sort_values("entry_time")
    t = w.entry_time.to_numpy().astype("datetime64[m]")
    keep = np.ones(len(w), bool)
    j = 0
    for i in range(len(w)):
        while t[j] < t[i] - np.timedelta64(W, "m"):
            j += 1
        prior = np.count_nonzero(t[j:i] < t[i])            # 严格早于本分钟的成交（不论是否被熔断，挂单都已成交过）
        keep[i] = prior < K
    return pd.concat([tr[tr.strategy != "WICK"], w[keep]]).sort_values("entry_time")


def simulate(tr: pd.DataFrame, risk: dict, start=None, end=None, equity0=1.0) -> dict:
    tr = tr.copy()
    if start is not None:
        tr = tr[(tr.entry_time >= start) & (tr.entry_time <= end)]
    tr = tr[tr.strategy.isin([k for k, v in risk.items() if v > 0])]
    if not len(tr):
        return {"trades": 0}
    ev = pd.concat([pd.DataFrame({"t": tr.entry_time, "k": 1, "i": np.arange(len(tr))}),
                    pd.DataFrame({"t": tr.exit_time, "k": 0, "i": np.arange(len(tr))})]).sort_values(["t", "k"])
    net = tr.net.to_numpy(); sp = tr.stop_pct.to_numpy(); f = tr.strategy.map(risk).to_numpy()
    E = equity0; notion = np.zeros(len(tr)); open_n = 0.0; max_lev = 0.0; skipped = 0
    curve_t, curve_e = [], []
    for t, k, i in ev.itertuples(index=False):
        if k == 1:
            n_i = min(f[i] * E / sp[i], MAX_NOTIONAL * E)
            if open_n + n_i > MAX_GROSS * E:
                skipped += 1
                continue
            notion[i] = n_i
            open_n += notion[i]; max_lev = max(max_lev, open_n / E)
        else:
            E += notion[i] * net[i]; open_n -= notion[i]
            curve_t.append(t); curve_e.append(E)
            if E <= 0:
                break
    eq = pd.Series(curve_e, index=pd.to_datetime(curve_t)).groupby(level=0).last()
    peak = np.maximum.accumulate(np.concatenate([[equity0], eq.to_numpy()]))
    dd = float(np.max(1 - np.concatenate([[equity0], eq.to_numpy()]) / peak))
    t0 = pd.Timestamp(start) if start is not None else tr.entry_time.min()
    t1 = pd.Timestamp(end) if end is not None else tr.exit_time.max()
    years = (t1 - t0).days / 365.25
    final = float(eq.iloc[-1])
    cagr = final ** (1 / years) - 1 if final > 0 else -1.0
    m = eq.resample("ME").last().ffill()
    mret = m.pct_change().fillna(m.iloc[0] / equity0 - 1)
    return {"trades": int(len(tr)), "final_multiple": round(final, 3), "total_return_pct": round((final - 1) * 100, 1),
            "cagr_pct": round(cagr * 100, 1), "max_dd_pct": round(dd * 100, 1),
            "calmar": round(cagr / dd, 2) if dd > 0 else None,
            "sharpe_monthly": round(float(mret.mean() / mret.std() * np.sqrt(12)), 2) if mret.std() > 0 else None,
            "worst_month_pct": round(float(mret.min() * 100), 1), "positive_months": round(float((mret > 0).mean()), 2),
            "max_leverage": round(max_lev, 2), "skipped_by_gross_cap": skipped}


def scale_for_dd(tr, ratio: dict, target_dd: float, start=None, end=None) -> tuple[float, dict]:
    """在给定策略比重下，二分查找总风险，使最大回撤 ≈ target_dd。"""
    lo, hi = 0.0001, 0.05
    best = None
    for _ in range(25):
        mid = (lo + hi) / 2
        r = simulate(tr, {k: v * mid for k, v in ratio.items()}, start, end)
        if r.get("max_dd_pct", 100) > target_dd * 100:
            hi = mid
        else:
            lo, best = mid, r
    return lo, best
