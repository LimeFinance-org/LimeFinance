"""插针多单（方案 C：深度 = max(24σ, 5%)，止盈 0.8×深度，止损 1.0×深度，120 分钟，只挂买单）的逐笔成交 + 指标。

两类指标（都只用当时已知的数据）：
- 挂单时（成交前一分钟收盘）已知 → 可用于开仓过滤：
  ret60 / ret1440（对数收益）、dd1440（收盘 / 24h 最高 − 1）、qv_rel（近 60 分钟平均成交额 ÷ 近 24h 平均）、sigma_pct、
  floor_bind（深度是否由 5% 下限决定）、funding（最近一次已结算资金费率）、mkt_z15 / btc_z60 / breadth5（12 个主流币大盘状态）、hour；
  持仓量类（币安 5 分钟 metrics，取 create_time ≤ 挂单时刻 − 5 分钟的最近一条）：oi_chg_1h / oi_chg_24h、top_ls（大户持仓多空比）、
  glob_ls（全市场账户多空比）、taker_ratio（主动买 / 主动卖）。
- 成交那一分钟收盘后已知 → 可用于补仓 / 减仓：
  close_loc =（收盘 − 最低）/（最高 − 最低）、bounce =（收盘 − 成交价）/ 深度、vol_fill = 该分钟成交额 ÷ 前 60 分钟平均。
结果字段：R（原方案）、R_exit_next（成交分钟收盘后在下一分钟开盘全部市价平仓的 R）、R_add（下一分钟开盘再买 1 份同样数量、
与原单同止损止盈同时平仓，这一份的盈亏折算为原单 R）。成交当分钟就止损的单没有下一分钟，这两项为 NaN。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
PF = ROOT.parent / "strategy_portfolio"
sys.path.insert(0, str(PF))
import ls_core as L  # noqa: E402
import mk_data as M  # noqa: E402
import wick_config as WC  # noqa: E402
from wick_backtest import run_limit  # noqa: E402

V = (0.050, 0.8, 1.0, 120)
K = 24.0
ENTRY_MKT = WC.TAKER_FEE + 0.0002            # 市价加仓 / 市价减仓的单边成本（taker + 滑点）


def universes():
    """已用过的数据（dev）：2022–24 的 100 个币（t22）+ 原 12 币；2025–26 全部 286 个币。"""
    u = [(s, "t22", "2022-01-08", "2024-12-31 23:59") for s in json.loads((PF / "t22" / "selected.json").read_text())["selected"]]
    u += [(s, "orig12", "2022-03-13", "2024-12-31 23:59") for s in L.P.ORIG]
    seen = set()
    for s, uni, _ in L.dev_sets() + [(x, "holdout5", None) for x in json.loads((PF / "holdout5" / "selected.json").read_text())["selected"]]:
        if uni != "time2021" and (s, uni) not in seen:
            seen.add((s, uni)); u.append((s, uni, "2025-01-01", "2026-10-31 23:59"))
    return u


def load(sym, uni):
    if uni in ("t22", "t24"):
        d = PF / uni / "data"
        return M._prep(sym, d / f"{sym}_1m.parquet", d / f"{sym}_funding.csv")
    return L.load_any(sym, uni)


def fills(df, fund, start, end, through=None):
    import wick_config as W
    floor, r, s, H = V
    sig0, th0 = df["sigma_pct"].to_numpy().copy(), W.TRADE_THROUGH
    df["sigma_pct"] = np.maximum(sig0, floor / K)
    if through is not None:
        W.TRADE_THROUGH = through
    try:
        tr = run_limit(df, K, r, s, H, start, end, fund)
    finally:
        df["sigma_pct"] = sig0; W.TRADE_THROUGH = th0
    tr = tr[tr.side == 1].copy()
    if not len(tr):
        return tr
    t = df.time.to_numpy(); i = np.searchsorted(t, tr.entry_time.to_numpy())          # 成交分钟
    c, h, l, o = (df[x].to_numpy() for x in ("close", "high", "low", "open"))
    qv = df.quote_volume.to_numpy().astype(float); qv60 = df.qv60.to_numpy()
    sig = sig0[i - 1]; depth = np.maximum(K * sig, floor) * c[i - 1]
    e = tr.entry_price.to_numpy(); x = tr.exit_price.to_numpy()
    stop_pct = s * depth / e
    tr["stop_pct"] = stop_pct; tr["R"] = tr.net / stop_pct; tr["strategy"] = "WICK"; tr["i_fill"] = i
    # 挂单时已知（i−1 收盘）
    lc = np.log(df.close.to_numpy())
    tr["ret60"] = lc[i - 1] - lc[np.maximum(i - 61, 0)]
    tr["ret1440"] = lc[i - 1] - lc[np.maximum(i - 1441, 0)]
    hi24 = df.high.rolling(1440, min_periods=60).max().to_numpy()
    tr["dd1440"] = c[i - 1] / hi24[i - 1] - 1
    qv1440 = pd.Series(qv).rolling(1440, min_periods=60).mean().to_numpy()
    tr["qv_rel"] = qv60[i - 1] / qv1440[i - 1]
    tr["sigma_pct"] = sig; tr["floor_bind"] = (K * sig < floor).astype(int)
    tr["hour"] = pd.DatetimeIndex(tr.entry_time).hour
    if fund is not None and len(fund):
        fi = np.searchsorted(fund.time.to_numpy(), df.open_time.to_numpy()[i - 1] + 60_000, side="right") - 1
        tr["funding"] = np.where(fi >= 0, fund.rate.to_numpy()[np.maximum(fi, 0)], np.nan)
    else:
        tr["funding"] = np.nan
    # 成交分钟收盘后已知
    rng = h[i] - l[i]
    tr["close_loc"] = np.where(rng > 0, (c[i] - l[i]) / np.where(rng > 0, rng, 1), np.nan)
    tr["bounce"] = (c[i] - e) / depth
    tr["vol_fill"] = qv[i] / qv60[i - 1]
    # 补仓 / 减仓的结果（成交当分钟已平仓的单 → NaN）
    xi = np.searchsorted(t, tr.exit_time.to_numpy())                                    # 平仓所在分钟（或其后）
    alive = (tr.reason != "stop_fillbar").to_numpy() & (xi > i) & (i + 1 < len(o))
    o_next = o[np.minimum(i + 1, len(o) - 1)]
    entry_cost = WC.MAKER_FEE
    orig_exit_cost = tr.cost.to_numpy() - entry_cost                                    # 原单的出场成本
    net_next = (o_next / e - 1) - entry_cost - ENTRY_MKT
    tr["R_exit_next"] = np.where(alive, net_next / stop_pct, np.nan)
    net_add = (x / o_next - 1) - ENTRY_MKT - orig_exit_cost
    tr["R_add"] = np.where(alive, net_add * (o_next / e) / stop_pct, np.nan)           # 同样数量 → 名义按 o_next/e 折算
    return tr


def build(unis=None, out="dev_fills.parquet"):
    unis = unis or universes()
    pan = M.market_panel()[["open_time", "mkt_z15", "btc_z60", "breadth5"]].set_index("open_time")
    parts = []
    for sym, uni, a, z in unis:
        df, fund = load(sym, uni)
        tr = fills(df, fund, a, z)
        if len(tr):
            key = df.open_time.to_numpy()[tr.i_fill.to_numpy() - 1]
            mm = pan.reindex(key)
            for col in mm.columns:
                tr[col] = mm[col].to_numpy()
            parts.append(tr.assign(universe=uni, period="2022-24" if a < "2025" else "2025-26"))
    t = pd.concat(parts, ignore_index=True)
    t.to_parquet(ROOT / "data" / out, index=False)
    return t


if __name__ == "__main__":
    (ROOT / "data").mkdir(exist_ok=True)
    t = build()
    print(len(t), t.groupby("period").R.agg(["size", "mean"]).round(3).to_dict("index"))
