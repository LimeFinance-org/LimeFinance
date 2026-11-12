"""运行 nostop.py 的两个版本（2025-01 → 2026-10，277 个币），并与插针方案 C（有止损，同样每笔 50 USDT）对比。
输出 artifacts/nostop_summary.json、artifacts/nostop_daily.parquet"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "strategy_portfolio"))
import ls_core as L  # noqa: E402
import nostop as N  # noqa: E402
import replica as R  # noqa: E402
import wick_config as WC  # noqa: E402
from run_all import universe  # noqa: E402
from wick_backtest import _masks  # noqa: E402

START, END = "2025-01-01", "2026-10-31 23:59"
D0 = pd.Timestamp(START).value // 86_400_000_000_000
ND = (pd.Timestamp(END).normalize() - pd.Timestamp(START)).days + 1
T0 = pd.Timestamp(START).value // 1_000_000


def load(sym, uni):
    df, _ = L.load_any(sym, uni)
    in_rng, nxt_ok = _masks(df, START, END)
    ok = df["valid_feat"].to_numpy() & in_rng
    dep = np.maximum(24.0 * df["sigma_pct"].to_numpy(), 0.05)
    t = df.open_time.to_numpy()
    day = (t // 86_400_000 - D0).astype(np.int64)
    a = int(np.searchsorted(t, T0)); z = int(np.searchsorted(t, pd.Timestamp(END).value // 1_000_000, side="right") - 1)
    return df, ok, nxt_ok, dep, t, np.clip(day, 0, ND - 1), a, z


def pierce_minutes(df, ok, nxt_ok, dep):
    c = df.close.to_numpy(); l = df.low.to_numpy()
    L1 = c[:-1] * (1 - dep[:-1])
    hit = ok[:-1] & nxt_ok[:-1] & (l[1:] <= L1 * (1 - N.THROUGH))
    return df.open_time.to_numpy()[1:][hit] // 60_000


def main():
    U = universe()
    # 1) 全市场扎穿时刻 → 熔断：本分钟之前 240 分钟内（严格早于本分钟）已有 ≥3 次扎穿则不开新仓
    pm = np.sort(np.concatenate([pierce_minutes(*[load(s, u)[k] for k in (0, 1, 2, 3)]) for s, u in U]))
    print("pierce events", len(pm), flush=True)

    def allowed_at(minutes):
        lo = np.searchsorted(pm, minutes - 240, side="left"); hi = np.searchsorted(pm, minutes, side="left")
        return (hi - lo) < 3

    agg = {k: {q: np.zeros(ND) for q in ("real", "ur_close", "ur_worst", "notion")} for k in ("A", "B")}
    coin_worst = {"A": {}, "B": {}}; eps = []; legsA = 0; addsA = np.zeros(8, np.int64)
    for sym, uni in U:
        df, ok, nxt_ok, dep, t, day, a, z = load(sym, uni)
        o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
        # A：用户程序去止损
        tr_t = df[["open_time", "open", "high", "low", "close"]]
        b = tr_t.set_index(pd.to_datetime(t, unit="ms"))[["open", "high", "low", "close"]].resample("15min").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        cur, prev = R.trend_signals(b.close.to_numpy(), b.high.to_numpy(), b.low.to_numpy())
        flip = np.where((cur == 1) & (prev == -1), 1, np.where((cur == -1) & (prev == 1), -1, 0))
        cms = b.index.as_unit("ns").asi8 // 1_000_000 + 15 * 60_000
        sig_at = np.zeros(len(t), np.int8); sig_dir = np.zeros(len(t), np.int8)
        for off in (0, 5, 10):
            idx = np.searchsorted(t, cms[flip != 0] + off * 60_000)
            okk = (idx < len(t)) & (t[np.minimum(idx, len(t) - 1)] == cms[flip != 0] + off * 60_000)
            sig_at[idx[okk]] = 1; sig_dir[idx[okk]] = flip[flip != 0][okk]
        ra = N.sim_replica_nostop(o, h, l, c, sig_at, sig_dir, a, z, day, ND)
        for q, arr in zip(("real", "ur_close", "ur_worst", "notion"), ra[:4]):
            agg["A"][q] += arr
        legsA += ra[4]; addsA += ra[5]; coin_worst["A"][sym] = float(ra[2].min())
        # B：插针 + 补仓 + 减仓
        allow = allowed_at(t // 60_000)
        rb = N.sim_wick_martingale(o, h, l, c, dep, ok, nxt_ok, a, z, day, ND, WC.COOLDOWN_BARS, allow)
        for q, arr in zip(("real", "ur_close", "ur_worst", "notion"), rb[:4]):
            agg["B"][q] += arr
        coin_worst["B"][sym] = float(rb[2].min())
        if len(rb[4]):
            eps.append(pd.DataFrame({"symbol": sym, "entry": pd.to_datetime(t[rb[4]], unit="ms"),
                                     "exit": pd.to_datetime(np.where(rb[5] >= 0, t[np.maximum(rb[5], 0)], -1), unit="ms"),
                                     "open_at_end": rb[5] < 0, "adds": rb[6], "pnl_usdt": rb[7]}))
    days = pd.date_range(START, periods=ND, freq="D")
    out = {}
    daily = []
    for k in ("A", "B"):
        g = agg[k]; cum = np.cumsum(g["real"]); eq = cum + g["ur_close"]; eqw = cum + g["ur_worst"]
        dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq])))
        ddw = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) [1:] - eqw))
        m = pd.Series(eq, index=days).resample("ME").last().diff().fillna(pd.Series(eq, index=days).resample("ME").last().iloc[0])
        out[k] = {"realized_usdt": round(float(cum[-1]), 1), "unrealized_at_end_usdt": round(float(g["ur_close"][-1]), 1),
                  "equity_end_usdt": round(float(eq[-1]), 1), "max_drawdown_mtm_usdt": round(dd, 1),
                  "max_drawdown_intraday_conservative_usdt": round(ddw, 1), "min_equity_usdt": round(float(eq.min()), 1),
                  "peak_notional_usdt": round(float(g["notion"].max()), 0), "median_notional_usdt": round(float(np.median(g["notion"])), 0),
                  "positive_months": f"{int((m > 0).sum())}/{len(m)}",
                  "worst_coin_intraday_unrealized_usdt": dict(sorted(coin_worst[k].items(), key=lambda x: x[1])[:6])}
        daily.append(pd.DataFrame({"day": days, "version": k, "realized_cum": cum, "unrealized": g["ur_close"], "equity": eq, "notional": g["notion"]}))
    out["A"].update(legs_closed=int(legsA), closed_by_adds={int(i): int(v) for i, v in enumerate(addsA) if v})
    e = pd.concat(eps, ignore_index=True)
    out["B"].update(episodes=int(len(e)), per_day=round(len(e) / ND, 2), open_at_end=int(e.open_at_end.sum()),
                    by_adds=e.groupby("adds").agg(n=("pnl_usdt", "size"), avg_pnl=("pnl_usdt", "mean"), still_open=("open_at_end", "sum")).round(2).to_dict("index"),
                    win_rate_closed=round(float((e.pnl_usdt[~e.open_at_end] > 0).mean()), 3))
    # 对照：插针方案 C（有止损），同样每笔 50 USDT 名义
    lsf = pd.read_parquet(L.ROOT / "data" / "ls_dev_fills.parquet"); lsf = lsf[(lsf.variant == "C") & (lsf.universe != "time2021") & (lsf.entry_time >= START)]
    h5 = pd.read_parquet(L.ROOT / "ls" / "holdout_trades.parquet")
    cc = pd.concat([L.apply_breaker(lsf[lsf.side == 1]), h5[h5.side == 1]]).sort_values("exit_time")
    eqc = (cc.net * 50).cumsum().to_numpy()
    out["C_with_stop_50usdt"] = {"trades": int(len(cc)), "net_usdt": round(float(eqc[-1]), 1),
                                 "max_drawdown_usdt": round(float(np.max(np.maximum.accumulate(np.concatenate([[0], eqc])) - np.concatenate([[0], eqc]))), 1),
                                 "worst_trade_usdt": round(float(cc.net.min() * 50), 1)}
    (ROOT / "artifacts" / "nostop_summary.json").write_text(json.dumps(out, indent=1, ensure_ascii=False, default=str))
    pd.concat(daily).to_parquet(ROOT / "artifacts" / "nostop_daily.parquet", index=False)
    e.to_parquet(ROOT / "artifacts" / "nostop_wick_episodes.parquet", index=False)
    for k, v in out.items():
        print(k, json.dumps(v, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
