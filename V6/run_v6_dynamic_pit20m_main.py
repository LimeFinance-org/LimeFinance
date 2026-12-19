import json
import time
from pathlib import Path
from typing import Dict, Tuple
import numpy as np
import pandas as pd

from lime_quant.config import QuantConfig
from run_v5_bonferroni_and_pure_crypto_benchmark import simulate_v5_sidak_8spec_20x
from run_v5_pit_dynamic_216_market import SYNTHETIC_OR_NON_US_STOCK
from verify_universal_216_pit_rule import load_true_60sym_grid_with_real_bookdepth

ROOT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance")
SCRATCH = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25\scratch")
PIT_CACHE = ROOT_DIR / "data" / "pit_market_v6"
V6_DIR = ROOT_DIR / "V6"
V6_OUT = V6_DIR / "outputs"


def _load_pit_daily_table() -> pd.DataFrame:
    local_p = PIT_CACHE / "all_216_equities_1d_pit.parquet"
    if local_p.exists():
        return pd.read_parquet(local_p)
    scr_p = SCRATCH / "all_216_equities_1d_pit.parquet"
    df = pd.read_parquet(scr_p)
    PIT_CACHE.mkdir(parents=True, exist_ok=True)
    df.to_parquet(local_p, index=False)
    return df


def build_pit_masked_oos_grid(
    grid_all: pd.DataFrame,
    pit_lut: pd.DataFrame,
    min_3d_vol_usd: float = 20_000_000.0,
    min_age_days: int = 7,
) -> pd.DataFrame:
    oct1_ms = int(pd.Timestamp("2026-10-01", tz="UTC").timestamp() * 1000)
    df = grid_all[grid_all["open_time"] >= oct1_ms].copy()
    df["day_idx"] = (df["open_time"].values // 86_400_000).astype("int64")
    df = df.merge(pit_lut, on=["symbol", "day_idx"], how="left")

    is_eq = (df["asset_class"] == "US_Equity").values
    pit_ok = (
        (df["pit_prev3d_qvol"].fillna(0.0).values >= min_3d_vol_usd)
        & (df["pit_age_days"].fillna(0).values >= min_age_days)
        & df["is_nyse_nasdaq_spot"].values
    )
    block = is_eq & (~pit_ok)
    df.loc[block, "is_tradable_event"] = False
    for zc in ("zg_l", "zg_s", "zg5_l", "zg5_s"):
        df.loc[block, zc] = np.nan
    return df.drop(columns=["day_idx", "pit_prev3d_qvol", "pit_age_days"])


def enrich_trades_with_exact_klines(tr_df: pd.DataFrame, oos_grid: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
    df = tr_df.sort_values(["exitTime", "entryTime"]).reset_index(drop=True).copy()
    df.insert(0, "tradeNo", np.arange(1, len(df) + 1))

    ent_utc = pd.to_datetime(df["entryTime"], utc=True)
    ext_utc = pd.to_datetime(df["exitTime"], utc=True)
    ent_ms = ent_utc.dt.as_unit("ms").astype("int64").values
    ext_ms = ext_utc.dt.as_unit("ms").astype("int64").values

    df["entryTimeBeijing"] = (ent_utc + pd.Timedelta(hours=8)).dt.strftime("%Y-%m-%d %H:%M:%S")
    df["exitTimeBeijing"] = (ext_utc + pd.Timedelta(hours=8)).dt.strftime("%Y-%m-%d %H:%M:%S")

    by_sym: Dict[str, pd.DataFrame] = {
        sym: g[["open_time", "open", "high", "low", "close"]].sort_values("open_time").reset_index(drop=True)
        for sym, g in oos_grid.groupby("symbol", sort=False)
    }

    entry_pxs, peak_pxs, exit_pxs = [], [], []
    for i, r in df.iterrows():
        sym = r["symbol"]
        t0, t1 = int(ent_ms[i]), int(ext_ms[i])
        sg = by_sym.get(sym)
        side_s = 1.0 if r["side"] == "LONG" else -1.0
        if sg is not None:
            m_ent = sg[sg["open_time"] == t0]
            ep = float(m_ent["open"].iloc[0]) if not m_ent.empty else 0.0
            win_bars = sg[(sg["open_time"] >= t0) & (sg["open_time"] <= t1)]
            if not win_bars.empty:
                pk = float(win_bars["high"].max()) if side_s > 0 else float(win_bars["low"].min())
            else:
                pk = ep
        else:
            ep, pk = 0.0, 0.0
        xp = ep * (1.0 + side_s * (float(r["grossRetPct"]) / 100.0))
        if side_s > 0:
            pk = max(pk, ep, xp)
        else:
            pk = min(pk, ep, xp) if pk > 0 else xp
        entry_pxs.append(round(ep, 4))
        peak_pxs.append(round(pk, 4))
        exit_pxs.append(round(xp, 4))

    df["entryPrice"] = entry_pxs
    df["bestMfePrice"] = peak_pxs
    df["exitPrice"] = exit_pxs
    df["slotReturnPct"] = (df["netPnlUsd"] / df["isolatedMargin"] * 100.0).round(2)
    df["balanceAfterUsd"] = (100.0 + df["netPnlUsd"].cumsum()).round(2)

    cn_df = pd.DataFrame({
        "序号": df["tradeNo"],
        "合约代码": df["symbol"],
        "资产类别": df["assetClass"],
        "方向": np.where(df["side"] == "LONG", "做多(LONG)", "做空(SHORT)"),
        "开仓时间(北京时间)": df["entryTimeBeijing"],
        "平仓时间(北京时间)": df["exitTimeBeijing"],
        "持仓分钟": df["holdMins"],
        "开仓成交价": df["entryPrice"],
        "持仓期最优极值价": df["bestMfePrice"],
        "平仓成交价": df["exitPrice"],
        "标的涨跌幅(%)": df["grossRetPct"].round(4),
        "单槽逐仓保证金(U)": df["isolatedMargin"].round(2),
        "20倍名义仓位(U)": df["notional"].round(2),
        "单槽净收益率(%)": df["slotReturnPct"],
        "本单净盈亏(U)": df["netPnlUsd"].round(2),
        "平仓后账户总净值(U)": df["balanceAfterUsd"],
        "平仓原因": df["exitReason"],
    })
    return df, cn_df


def main():
    t0 = time.time()
    V6_OUT.mkdir(parents=True, exist_ok=True)
    cfg = QuantConfig()

    pit_1d = _load_pit_daily_table()
    pit_1d["day_idx"] = (pit_1d["open_time"].values // 86_400_000).astype("int64")
    pit_lut = pit_1d[["symbol", "day_idx", "pit_prev3d_qvol", "pit_age_days"]].drop_duplicates(subset=["symbol", "day_idx"])

    grid_all, grid_v5_core, meta_v5, core_eq_syms = load_true_60sym_grid_with_real_bookdepth(cfg)
    oos_20m = build_pit_masked_oos_grid(grid_all, pit_lut, min_3d_vol_usd=20_000_000.0, min_age_days=7)

    print("=== [1/3] Running V6 Dynamic All-216-US-Equity PIT >= $20M/day Engine (100.00 USDT Start!) ===", flush=True)
    eq_sp, tr_sp_raw, sum_sp = simulate_v5_sidak_8spec_20x(oos_20m, meta_v5, cfg, start_utc="2026-10-01", mode="isolated_kelly_sprint", asset_filter="US_EQUITY_ONLY")
    eq_hk, tr_hk_raw, sum_hk = simulate_v5_sidak_8spec_20x(oos_20m, meta_v5, cfg, start_utc="2026-10-01", mode="half_kelly", asset_filter="US_EQUITY_ONLY")

    tr_sp, cn_sp = enrich_trades_with_exact_klines(tr_sp_raw, oos_20m)
    tr_hk, cn_hk = enrich_trades_with_exact_klines(tr_hk_raw, oos_20m)

    tr_sp.to_csv(V6_OUT / "trades_v6_pit20m_sprint_oos.csv", index=False)
    eq_sp.to_csv(V6_OUT / "equity_curve_v6_pit20m_sprint_oos.csv", index=False)
    tr_hk.to_csv(V6_OUT / "trades_v6_pit20m_halfkelly_oos.csv", index=False)
    eq_hk.to_csv(V6_OUT / "equity_curve_v6_pit20m_halfkelly_oos.csv", index=False)

    cn_sp.to_csv(V6_OUT / "交割单明细_V6_两千万动态冲刺档_北京时间含开平仓价.csv", index=False, encoding="utf-8-sig")
    cn_hk.to_csv(V6_OUT / "交割单明细_V6_两千万动态半凯利档_北京时间含开平仓价.csv", index=False, encoding="utf-8-sig")

    # Monthly OOS Breakdown on V6 Sprint
    monthly = {}
    t_tmp = tr_sp.copy()
    t_tmp["ym"] = pd.to_datetime(t_tmp["entryTime"]).dt.strftime("%Y-%m")
    for ym, grp in t_tmp.groupby("ym"):
        monthly[ym] = {
            "trades": int(len(grp)),
            "winRatePct": round(float((grp["netPnlUsd"] > 0).mean() * 100.0), 2),
            "netPnlUsd": round(float(grp["netPnlUsd"].sum()), 2),
        }

    # +-5% Simultaneous Signal-Threshold Perturbation Plateau on V6 PIT >= $20M/day
    print("=== [2/3] Running +-5% Simultaneous Threshold Perturbation Plateau on V6 PIT >= $20M/day ===", flush=True)
    sig_plateau = {}
    for sc in [0.950, 0.975, 1.000, 1.025, 1.050]:
        _, _, rep_s = simulate_v5_sidak_8spec_20x(oos_20m, meta_v5, cfg, start_utc="2026-10-01", mode="isolated_kelly_sprint", asset_filter="US_EQUITY_ONLY", thresh_scale=sc)
        sig_plateau[f"scale_{sc:.3f}"] = {
            "finalEquity": rep_s["finalEquity"],
            "winRatePct": rep_s["winRatePct"],
            "maxDrawdownPct": rep_s["maxDrawdownPct"],
            "totalTrades": rep_s["totalTrades"],
            "isolatedLiqCount": rep_s["isolatedLiqCount"],
        }
        print(f"  scale={sc:.3f}: Eq={rep_s['finalEquity']:.2f} U | WR={rep_s['winRatePct']:.2f}% ({rep_s['totalTrades']}tr) | DD={rep_s['maxDrawdownPct']:.2f}%", flush=True)

    # Load verified continuous volume threshold plateau (10M -> 20M)
    audit_prev_p = PIT_CACHE / "v6_pit15m_antifit_audit.json"
    vol_plateau = json.loads(audit_prev_p.read_text(encoding="utf-8"))["volThresholdPlateau"] if audit_prev_p.exists() else {}

    # Compute dynamic universe statistics across 216 Binance US equity contracts during OOS
    oos_1d = pit_1d[(pit_1d["date"] >= "2026-10-01") & (pit_1d["date"] <= "2026-12-17")].copy()
    valid_20m = oos_1d[
        (~oos_1d["is_leveraged_etf"])
        & (~oos_1d["symbol"].isin(SYNTHETIC_OR_NON_US_STOCK | {"STXXUSDT", "QNTXUSDT", "KSTRUSDT", "RAMUSDT", "DRAMUSDT", "CBRSUSDT"}))
        & (oos_1d["pit_prev3d_qvol"] >= 20_000_000.0)
        & (oos_1d["pit_age_days"] >= 7)
    ]
    daily_counts = valid_20m.groupby("date")["symbol"].nunique()
    qual_syms = sorted(valid_20m["symbol"].unique().tolist())

    universe_meta = {
        "totalBinanceUsEquityContractsScanned": int(pit_1d["symbol"].nunique()),
        "selectionRule": "100% Causal Point-in-Time: NYSE/NASDAQ Spot-Anchored Unleveraged Equity + Trailing 3-Day Completed Quote Volume >= $20,000,000/day + Listed >= 7 Days",
        "uniqueQualifyingSymbolsInOos": len(qual_syms),
        "dailyActiveMin": int(daily_counts.min()),
        "dailyActiveMedian": int(daily_counts.median()),
        "dailyActiveMax": int(daily_counts.max()),
        "qualifyingSymbols": qual_syms,
        "tradedSymbolsCount": int(tr_sp["symbol"].nunique()),
        "tradedSymbols": sorted(tr_sp["symbol"].unique().tolist()),
    }
    (V6_OUT / "universe_pit20m_dynamic.json").write_text(json.dumps(universe_meta, indent=2, ensure_ascii=False), encoding="utf-8")

    report = {
        "elapsedSeconds": round(time.time() - t0, 1),
        "v5Benchmark": {
            "finalEquity30Sym": 1723.16,
            "finalEquityStatic27UsEquity": 1793.18,
            "maxDrawdownPct": -32.17,
            "sharpeAnnual": 6.72,
            "winRatePct": 73.13,
            "profitFactor": 3.72,
        },
        "v6BeatsV5": bool(sum_sp["finalEquity"] > 1793.18 and sum_sp["isolatedLiqCount"] == 0),
        "v6DynamicUniverseMeta": universe_meta,
        "v6IsolatedKellySprint": sum_sp,
        "v6HalfKelly": sum_hk,
        "v6AntiOverfittingAudit": {
            "monthlyOosBreakdown": monthly,
            "signalThresholdPerturbationPlateau": sig_plateau,
            "dailyVolumeThresholdPlateau_10M_to_20M": vol_plateau,
        },
    }
    (V6_OUT / "backtest_report_v6_dynamic_pit20m.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n=== [3/3] Saved V6 complete outputs to {V6_OUT} in {time.time()-t0:.1f}s! ===", flush=True)
    print(f"V6 Sprint Final Equity: {sum_sp['finalEquity']:.2f} U | Half-Kelly: {sum_hk['finalEquity']:.2f} U (DD={sum_hk['maxDrawdownPct']}%)", flush=True)
    print("Monthly Breakdown:", json.dumps(monthly, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
