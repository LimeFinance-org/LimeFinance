"""生成组合分析用的逐笔交易（每笔：策略、币、进出场时间、名义收益率 net、止损距离 stop_pct）。

- EMA：均线带固定配置（4h / 排列成形市价 / 3×ATR 止损 / 3:1 止盈 / 最长 200 根，不调参），
  原 12 个币 2020-07 → 2026-10；14 个新币 2025-01 → 2026-10。
- WICK：挂限价单接下插针（只做多，24σ，止盈 0.8×针深，止损 1.0×针深，最长 120 分钟；冻结配置），
  原 12 个币 2022-01 → 2026-10；14 个新币 2025-01 → 2026-10（该策略从未在这些币上运行过）。
所有信号只用已收盘数据；进出场、成本、资金费规则同各自研究线。
输出 data/trades.parquet
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
LF = ROOT.parent
sys.path[:0] = [str(LF / "strategy_ema_ribbon"), str(LF / "strategy_wick_reversal"), str(LF / "strategy_fast_move_ml")]
import ema2_data as D2  # noqa: E402
import ema_data as D  # noqa: E402
import wick_config as WC  # noqa: E402
import wick_data as WD  # noqa: E402
from ema2_backtest import run as ema_run  # noqa: E402
from labeling import sigma_pct  # noqa: E402
from wick_backtest import run_limit  # noqa: E402

ORIG = WC.SYMBOLS
NEW = sorted(json.loads((LF / "strategy_ema_ribbon" / "data" / "holdout_manifest.json").read_text())["hold_coin"])
WICK = {"k": 24.0, "r": 0.8, "s": 1.0, "H": 120}
COLS = ["strategy", "universe", "symbol", "side", "entry_time", "exit_time", "net", "stop_pct", "reason"]


def ema_trades(sym, group, start, end, universe):
    m1 = D2.load_1m(sym, group); fund = D2.funding(sym, group)
    b = D.indicators(D.resample(m1, 240)); side = D2.entries(b)["M_align"][0]
    dist, sabs = D2.stops(b, side, b["close"].to_numpy(), "atr3")
    tr = ema_run(sym, m1, b, side, np.full(len(b), np.nan), dist, sabs, start, end, 240, 0.0, fund)
    return tr.assign(strategy="EMA", universe=universe)[COLS] if len(tr) else pd.DataFrame(columns=COLS)


def wick_bars_new(sym):
    df = pd.read_parquet(LF / "strategy_ema_ribbon" / "data" / "hold_coin" / f"{sym}_1m.parquet",
                         columns=["open_time", "open", "high", "low", "close"])
    df["time"] = pd.to_datetime(df.open_time, unit="ms"); df["symbol"] = sym
    df["contig"] = df.open_time.diff().fillna(60_000).eq(60_000)
    df["sigma_pct"] = sigma_pct(df).astype(np.float32)
    df["valid_feat"] = np.arange(len(df)) >= 10080
    return df


def wick_trades(sym, bars, fund, start, end, universe):
    tr = run_limit(bars, WICK["k"], WICK["r"], WICK["s"], WICK["H"], start, end, fund)
    tr = tr[tr.side == 1].copy()
    if not len(tr):
        return pd.DataFrame(columns=COLS)
    idx = np.searchsorted(bars.time.to_numpy(), tr.entry_time.to_numpy())
    depth = WICK["k"] * bars.sigma_pct.to_numpy()[idx - 1] * bars.close.to_numpy()[idx - 1]
    tr["stop_pct"] = WICK["s"] * depth / tr.entry_price.to_numpy()
    return tr.assign(strategy="WICK", universe=universe)[COLS]


def main():
    (ROOT / "data").mkdir(exist_ok=True)
    out = []
    for s in ORIG:
        out.append(ema_trades(s, None, "2020-07-01", "2026-10-31 23:59", "orig12"))
        b = pd.read_parquet(WC.DATA_DIR / f"bars_{s}.parquet")
        out.append(wick_trades(s, b, WD.funding(s), "2022-01-08", "2026-10-31 23:59", "orig12"))
        print(s, flush=True)
    for s in NEW:
        out.append(ema_trades(s, "hold_coin", "2025-01-01", "2026-10-31 23:59", "new14"))
        out.append(wick_trades(s, wick_bars_new(s), D2.funding(s, "hold_coin"), "2025-01-01", "2026-10-31 23:59", "new14"))
        print(s, flush=True)
    tr = pd.concat([x for x in out if len(x)], ignore_index=True)
    tr.to_parquet(ROOT / "data" / "trades.parquet", index=False)
    g = tr.groupby(["strategy", "universe"])
    print(pd.DataFrame({"trades": g.size(), "avg_net_pct": g.net.mean() * 100, "avg_R": g.apply(lambda x: (x.net / x.stop_pct).mean()),
                        "median_stop_pct": g.stop_pct.median() * 100, "first": g.entry_time.min(), "last": g.entry_time.max()}).round(3))


if __name__ == "__main__":
    main()
