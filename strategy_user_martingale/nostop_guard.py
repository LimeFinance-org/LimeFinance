"""插针 + 补仓 + 减仓（无止损）在“集体大单边”下的防护对比（2025-01 → 2026-10，277 个币，均为已用过的数据，属初筛）。
防护只用当时已知信息：
- crash15：12 个主流币 15 分钟平均 z ≤ −6（挂单前一分钟收盘时已知）→ 不开新仓、不补仓；
- down1d：12 个主流币过去 24 小时平均涨跌 ≤ −5% → 不开新仓、不补仓；
- 补仓次数上限：名义（数量 × 均价，同 Java）< 300 才补 → 最多补 2 次；< 100 → 最多补 1 次（原 1000 → 最多 3 次，约 1100 USDT）。
没有数据的日子（如源数据缺失的 2026-10-28）沿用前一天的持仓与浮动盈亏。输出 artifacts/nostop_guard.json"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_portfolio"))
import mk_data as M  # noqa: E402
import nostop as N  # noqa: E402
import wick_config as WC  # noqa: E402
from nostop_run import END, ND, START, load, pierce_minutes  # noqa: E402
from run_all import universe  # noqa: E402

VARIANTS = {"B 原样（上限 1000）": ("none", 1000.0), "B + 急跌暂停": ("crash15", 1000.0), "B + 日跌 5% 暂停": ("down1d", 1000.0),
            "B + 急跌或日跌 5% 暂停": ("both", 1000.0), "B 最多补 2 次": ("none", 300.0), "B 最多补 1 次": ("none", 100.0),
            "B 最多补 2 次 + 日跌 5% 暂停": ("down1d", 300.0), "B 最多补 1 次 + 日跌 5% 暂停": ("down1d", 100.0)}


def market_flags():
    """返回按分钟（open_time // 60000）索引的两个布尔数组：crash15、down1d（都表示“该分钟开盘时已知的状态”，用前一分钟收盘）。"""
    pan = M.market_panel()[["open_time", "mkt_z15"]]
    closes = []
    for s in M.P.ORIG:
        df, _ = M.O.load(s, "orig12")
        closes.append(pd.Series(np.log(df.close.to_numpy()), index=df.open_time.to_numpy(), name=s))
    lc = pd.concat(closes, axis=1).sort_index()
    r1d = (lc - lc.shift(1440)).mean(axis=1)
    f = pd.DataFrame({"mkt_z15": pan.set_index("open_time").mkt_z15.reindex(lc.index), "r1d": r1d})
    f.index = f.index + 60_000                       # 用前一分钟收盘时的值
    return f


def main():
    U = universe()
    pm = np.sort(np.concatenate([pierce_minutes(*[load(s, u)[k] for k in (0, 1, 2, 3)]) for s, u in U]))
    mf = market_flags()
    days = pd.date_range(START, periods=ND, freq="D")
    agg = {k: {q: np.zeros(ND) for q in ("real", "ur", "notion")} for k in VARIANTS}
    eps = {k: [] for k in VARIANTS}
    for sym, uni in U:
        df, ok, nxt_ok, dep, t, day, a, z = load(sym, uni)
        o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
        mins = t // 60_000
        lo = np.searchsorted(pm, mins - 240, side="left"); hi = np.searchsorted(pm, mins, side="left")
        brk = (hi - lo) < 3
        g = mf.reindex(t)
        crash = (g.mkt_z15 <= -6).to_numpy(); down = (g.r1d <= np.log(0.95)).to_numpy()
        for k, (guard, cap) in VARIANTS.items():
            block = {"none": np.zeros(len(t), bool), "crash15": crash, "down1d": down, "both": crash | down}[guard]
            r = N.sim_wick_martingale(o, h, l, c, dep, ok, nxt_ok, a, z, day, ND, WC.COOLDOWN_BARS, brk & ~block, ~block, cap)
            ur = pd.Series(r[1]).ffill().fillna(0).to_numpy(); nn = pd.Series(r[3]).ffill().fillna(0).to_numpy()
            agg[k]["real"] += r[0]; agg[k]["ur"] += ur; agg[k]["notion"] += nn
            eps[k].append(pd.DataFrame({"symbol": sym, "adds": r[6], "pnl": r[7], "open_end": r[5] < 0}))
    out = {}
    for k in VARIANTS:
        gg = agg[k]; cum = np.cumsum(gg["real"]); eq = cum + gg["ur"]
        peak = np.maximum.accumulate(np.concatenate([[0], eq]))[1:]
        e = pd.concat(eps[k])
        m = pd.Series(eq, index=days).resample("ME").last(); mr = m.diff().fillna(m.iloc[0])
        out[k] = {"equity_end_usdt": round(float(eq[-1]), 0), "realized_usdt": round(float(cum[-1]), 0), "unrealized_end_usdt": round(float(gg["ur"][-1]), 0),
                  "max_drawdown_usdt": round(float(np.max(peak - eq)), 0), "min_equity_usdt": round(float(eq.min()), 0),
                  "peak_notional_usdt": round(float(gg["notion"].max()), 0), "episodes": int(len(e)), "max_adds": int(e.adds.max()),
                  "worst_episode_usdt": round(float(e.pnl.min()), 0), "open_at_end": int(e.open_end.sum()), "positive_months": f"{int((mr > 0).sum())}/{len(mr)}",
                  "equity_quarter_end": {str(q.date()): round(float(v), 0) for q, v in pd.Series(eq, index=days).resample("QE").last().items()}}
        print(k, json.dumps(out[k], ensure_ascii=False), flush=True)
    (ROOT / "artifacts" / "nostop_guard.json").write_text(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
