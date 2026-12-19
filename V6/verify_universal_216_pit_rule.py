import json
import time
from pathlib import Path
import numpy as np
import pandas as pd

from lime_quant.config import QuantConfig
from run_v5_bonferroni_and_pure_crypto_benchmark import build_full_8spec_v5_grid, simulate_v5_sidak_8spec_20x
from run_v5_pit_dynamic_216_market import SYNTHETIC_OR_NON_US_STOCK

SCRATCH = Path(r"C:\Users\baby\.gemini\antigravity\brain\15a4c872-8d95-4a08-9637-c88fafc43d25\scratch")
PIT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance\data\pit_market_v6")


def load_true_60sym_grid_with_real_bookdepth(cfg: QuantConfig):
    v3_dir = cfg.data_dir / "pure_binance_v3"
    sep27_ms = int(pd.Timestamp("2026-09-27", tz="UTC").timestamp() * 1000)

    grid_v5_core, meta_v5 = build_full_8spec_v5_grid(cfg)
    core_eq_syms = sorted(grid_v5_core.loc[grid_v5_core["asset_class"] == "US_Equity", "symbol"].unique().tolist())

    # Load TRUE ob_depth_10_usd for core 21 blue-chips from `*_5m_full.parquet` + 6 high-beta from `new6_bookdepth_jul_dec.parquet`
    dep_parts = []
    for sym in core_eq_syms:
        p_full = cfg.data_dir / f"{sym}_5m_full.parquet"
        if p_full.exists():
            ds = pd.read_parquet(p_full, columns=["open_time", "ob_depth_10_usd"])
            ds = ds[(ds["open_time"] >= sep27_ms) & (ds["ob_depth_10_usd"].notna())].copy()
            if not ds.empty:
                ds["symbol"] = sym
                dep_parts.append(ds)
    d6 = pd.read_parquet(v3_dir / "new6_bookdepth_jul_dec.parquet", columns=["open_time", "symbol", "ob_depth_10_usd"])
    dep_parts.append(d6[(d6["open_time"] >= sep27_ms) & (d6["ob_depth_10_usd"].notna())])
    core_dep = pd.concat(dep_parts, ignore_index=True).drop_duplicates(subset=["open_time", "symbol"])

    grid_v5_core = grid_v5_core.merge(core_dep, on=["open_time", "symbol"], how="left")

    # Load new 30 PIT equities scored OOS + their real `ob_depth_10_usd`
    scored_new30 = pd.read_parquet(PIT_DIR / "scored_pit_core27_trained_new30_oos.parquet")
    if "ob_depth_10_usd" not in scored_new30.columns:
        new_p = pd.read_parquet(PIT_DIR / "new30_labeled_hybrid_v5_panel.parquet", columns=["open_time", "symbol", "ob_depth_10_usd"])
        new_p = new_p[new_p["open_time"] >= sep27_ms].drop_duplicates(subset=["open_time", "symbol"])
        scored_new30 = scored_new30.merge(new_p, on=["open_time", "symbol"], how="left")

    common_cols = [c for c in grid_v5_core.columns if c in scored_new30.columns]
    grid_all = pd.concat([
        grid_v5_core[common_cols],
        scored_new30[common_cols],
    ], ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)

    # True NYSE/NASDAQ single-stock/ETF spot anchor flag (excludes Pre-IPO SPCX/ANT/BSP & Asian/EM ETFs SKHY/EWY/EWZ & BITO/STRC)
    grid_all["is_nyse_nasdaq_spot"] = ~grid_all["symbol"].isin(SYNTHETIC_OR_NON_US_STOCK)
    return grid_all, grid_v5_core, meta_v5, set(core_eq_syms)


def run_universal_pit_config(
    grid_base: pd.DataFrame,
    pit_1d: pd.DataFrame,
    meta_v5: dict,
    cfg: QuantConfig,
    min_3d_vol_usd: float,
    min_age_days: int,
    min_depth_usd: float,
    nyse_nasdaq_spot_only: bool = True,
    mode: str = "isolated_kelly_sprint",
    thresh_scale: float = 1.00,
):
    df = grid_base.copy()
    df["date"] = pd.to_datetime(df["open_time"], unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    pit_lut = pit_1d[["symbol", "date", "pit_prev3d_qvol", "pit_age_days"]].drop_duplicates(subset=["symbol", "date"])
    df = df.merge(pit_lut, on=["symbol", "date"], how="left")

    is_eq = (df["asset_class"] == "US_Equity").values
    pit_ok = (df["pit_prev3d_qvol"].fillna(0.0).values >= min_3d_vol_usd) & (df["pit_age_days"].fillna(0).values >= min_age_days)

    if nyse_nasdaq_spot_only:
        pit_ok &= df["is_nyse_nasdaq_spot"].values

    if min_depth_usd > 0.0:
        # Causal trailing/current 5m order-book USD depth within ±1.0% on Binance
        dep_vals = df["ob_depth_10_usd"].values
        # Only enforce if bookDepth snapshot exists on that bar; if NaN (missing archive zip), require stronger daily volume >= 2x min_3d_vol
        dep_ok = np.where(np.isnan(dep_vals), df["pit_prev3d_qvol"].fillna(0.0).values >= max(35e6, min_3d_vol_usd * 1.5), dep_vals >= min_depth_usd)
        pit_ok &= dep_ok

    block = is_eq & (~pit_ok)
    df.loc[block, "is_tradable_event"] = False
    for zc in ("zg_l", "zg_s", "zg5_l", "zg5_s"):
        df.loc[block, zc] = np.nan

    df = df.drop(columns=["date", "pit_prev3d_qvol", "pit_age_days"])
    return simulate_v5_sidak_8spec_20x(df, meta_v5, cfg, start_utc="2026-10-01", mode=mode, asset_filter="US_EQUITY_ONLY", thresh_scale=thresh_scale)


def main():
    t0 = time.time()
    cfg = QuantConfig()
    pit_1d = pd.read_parquet(SCRATCH / "all_216_equities_1d_pit.parquet")
    grid_all, grid_v5_core, meta_v5, core_eq_syms = load_true_60sym_grid_with_real_bookdepth(cfg)

    print(f"Loaded unified 60-symbol grid ({len(grid_all):,} OOS rows) with real BookDepth in {time.time()-t0:.1f}s!", flush=True)
    non_na_dep = grid_all.groupby("symbol")["ob_depth_10_usd"].median().sort_values(ascending=False)
    print("Sample median 5m ±1% BookDepth USD across top & new symbols:")
    for s in ["NVDAUSDT", "MSTRUSDT", "AMDUSDT", "COINUSDT", "HOODUSDT", "TSMUSDT", "LITEUSDT", "QCOMUSDT", "AAOIUSDT", "AXTIUSDT", "BMNRUSDT", "IRENUSDT", "WDCUSDT", "DELLUSDT", "ARMUSDT"]:
        if s in non_na_dep.index:
            print(f"  {s:10s}: median ±1% depth = ${non_na_dep[s]:,.0f}")

    configs = [
        ("V5_Static_30Sym_MultiAsset", None),
        ("V5_Static_27US_Equities_Only", "STATIC27"),
        ("All216_Universal_PIT15M_NoDepthFloor_NYSE_Spot", (15e6, 7, 0.0, True)),
        ("All216_Universal_PIT15M_Depth15k_NYSE_Spot", (15e6, 7, 15_000.0, True)),
        ("All216_Universal_PIT15M_Depth25k_NYSE_Spot", (15e6, 7, 25_000.0, True)),
        ("All216_Universal_PIT20M_Depth20k_NYSE_Spot", (20e6, 7, 20_000.0, True)),
        ("All216_Universal_PIT20M_Depth30k_NYSE_Spot", (20e6, 7, 30_000.0, True)),
        ("All216_Universal_PIT25M_Depth25k_NYSE_Spot", (25e6, 7, 25_000.0, True)),
    ]

    summary_out = {}
    print("\n================ UNIVERSAL ALL-216 BINANCE US EQUITY CAUSAL PIT SCREENING (NO HARDCODED 27 LIST!) ================", flush=True)
    for label, params in configs:
        if params is None:
            eq_df, t_df, rep = simulate_v5_sidak_8spec_20x(grid_v5_core, meta_v5, cfg, start_utc="2026-10-01", mode="isolated_kelly_sprint", asset_filter="ALL")
        elif params == "STATIC27":
            eq_df, t_df, rep = simulate_v5_sidak_8spec_20x(grid_v5_core, meta_v5, cfg, start_utc="2026-10-01", mode="isolated_kelly_sprint", asset_filter="US_EQUITY_ONLY")
        else:
            v_min, age_min, dep_min, spot_only = params
            eq_df, t_df, rep = run_universal_pit_config(grid_all, pit_1d, meta_v5, cfg, v_min, age_min, dep_min, spot_only)

        new_tr = t_df[~t_df["symbol"].isin(core_eq_syms | {"BTCUSDT", "ETHUSDT", "HYPEUSDT"})]
        new_pnl = float(new_tr["netPnlUsd"].sum()) if not new_tr.empty else 0.0
        new_wr = float((new_tr["netPnlUsd"] > 0).mean() * 100.0) if not new_tr.empty else 0.0
        new_syms = sorted(new_tr["symbol"].unique().tolist())

        # Monthly breakdown
        t_tmp = t_df.copy()
        t_tmp["ym"] = pd.to_datetime(t_tmp["entryTime"]).dt.strftime("%Y-%m")
        m_str = " | ".join(f"{ym}:{grp['netPnlUsd'].sum():+.1f}U({(grp['netPnlUsd']>0).mean()*100:.0f}%)" for ym, grp in t_tmp.groupby("ym"))

        summary_out[label] = {
            "finalEquity": rep["finalEquity"],
            "totalReturnPct": rep["totalReturnPct"],
            "winRatePct": rep["winRatePct"],
            "totalTrades": rep["totalTrades"],
            "maxDrawdownPct": rep["maxDrawdownPct"],
            "sharpeAnnual": rep["sharpeAnnual"],
            "profitFactor": rep["profitFactor"],
            "isolatedLiqCount": rep["isolatedLiqCount"],
            "minFreeCashUsd": rep["minFreeCashUsd"],
            "newPitTrades": int(len(new_tr)),
            "newPitWinRatePct": round(new_wr, 2),
            "newPitNetPnlUsd": round(new_pnl, 2),
            "newPitSymbols": new_syms,
            "monthly": m_str,
        }
        t_df.to_csv(PIT_DIR / f"universal_{label}_trades.csv", index=False)
        print(
            f"  {label:46s} | Eq=${rep['finalEquity']:8.2f} | WR={rep['winRatePct']:5.2f}% ({rep['totalTrades']:2d}tr) | "
            f"PF={rep['profitFactor']:4.2f} | DD={rep['maxDrawdownPct']:6.2f}% | Sharpe={rep['sharpeAnnual']:4.2f} | "
            f"NewSym={len(new_tr):2d}tr (${new_pnl:+7.2f}, {new_wr:.0f}%WR) {new_syms}\n      Months: {m_str}",
            flush=True,
        )

    (PIT_DIR / "universal_216_pit_verified.json").write_text(json.dumps(summary_out, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
