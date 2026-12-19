import json
import time
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from lime_quant.config import QuantConfig
from run_v5_pit_dynamic_216_market import SYNTHETIC_OR_NON_US_STOCK
from run_v7_symmetric_shield_main import enrich_trades_with_exact_klines
from train_and_verify_v8_zeropeek import (
    build_specialist_j_xgboost_rmult,
    prepare_v8_oos_packed,
    simulate_v8_zeropeek,
)
from verify_universal_216_pit_rule import load_true_60sym_grid_with_real_bookdepth

ROOT_DIR = Path(r"c:\Users\baby\Desktop\LimeFinance")
PIT_CACHE = ROOT_DIR / "data" / "pit_market_v6"
V8_DIR = ROOT_DIR / "V8"
V8_OUT = V8_DIR / "outputs"


def main():
    t0 = time.time()
    V8_OUT.mkdir(parents=True, exist_ok=True)
    cfg = QuantConfig()

    spec_j_df, logs_j = build_specialist_j_xgboost_rmult(cfg)
    grid_all, _, meta_v5, _ = load_true_60sym_grid_with_real_bookdepth(cfg)
    meta_v8 = dict(meta_v5)
    meta_v8["specialistJ_XGBoost_RMult"] = logs_j

    pit_1d = pd.read_parquet(PIT_CACHE / "all_216_equities_1d_pit.parquet")
    pit_1d["day_idx"] = (pit_1d["open_time"].values // 86_400_000).astype("int64")
    pit_lut = pit_1d[["symbol", "day_idx", "pit_prev3d_qvol", "pit_age_days"]].drop_duplicates(subset=["symbol", "day_idx"])

    oos_20m, uniq_ts, slices, reg_lut = prepare_v8_oos_packed(grid_all, spec_j_df, pit_lut, meta_v8, 20_000_000.0)

    print("=== [1/3] Running Locked Zero-Peeking V8 Engine (Sprint + Half-Kelly, 100.00 USDT Start!) ===", flush=True)
    eq_sp, tr_sp_raw, sum_sp = simulate_v8_zeropeek(
        uniq_ts, slices, reg_lut, cfg, mode="isolated_kelly_sprint",
        use_open_bell_guard=True, use_spec_j_xgb=True,
        use_smooth_ramp_and_soft_consensus=True, use_dynamic_liq_cap=True,
    )
    eq_hk, tr_hk_raw, sum_hk = simulate_v8_zeropeek(
        uniq_ts, slices, reg_lut, cfg, mode="half_kelly",
        use_open_bell_guard=True, use_spec_j_xgb=True,
        use_smooth_ramp_and_soft_consensus=True, use_dynamic_liq_cap=True,
    )

    if not tr_sp_raw.empty:
        sum_sp["longTrades"] = int((tr_sp_raw["side"] == "LONG").sum())
        sum_sp["shortTrades"] = int((tr_sp_raw["side"] == "SHORT").sum())
        sum_sp["meanHoldMins"] = round(float(tr_sp_raw["holdMins"].mean()), 1)
    if not tr_hk_raw.empty:
        sum_hk["longTrades"] = int((tr_hk_raw["side"] == "LONG").sum())
        sum_hk["shortTrades"] = int((tr_hk_raw["side"] == "SHORT").sum())
        sum_hk["meanHoldMins"] = round(float(tr_hk_raw["holdMins"].mean()), 1)

    tr_sp, cn_sp = enrich_trades_with_exact_klines(tr_sp_raw, oos_20m)
    tr_hk, cn_hk = enrich_trades_with_exact_klines(tr_hk_raw, oos_20m)

    tr_sp.to_csv(V8_OUT / "trades_v8_zeropeek_sprint_oos.csv", index=False)
    eq_sp.to_csv(V8_OUT / "equity_curve_v8_zeropeek_sprint_oos.csv", index=False)
    tr_hk.to_csv(V8_OUT / "trades_v8_zeropeek_halfkelly_oos.csv", index=False)
    eq_hk.to_csv(V8_OUT / "equity_curve_v8_zeropeek_halfkelly_oos.csv", index=False)

    cn_sp.to_csv(V8_OUT / "交割单明细_V8_零偷看三族融合冲刺档_北京时间含开平仓价.csv", index=False, encoding="utf-8-sig")
    cn_hk.to_csv(V8_OUT / "交割单明细_V8_零偷看三族融合半凯利档_北京时间含开平仓价.csv", index=False, encoding="utf-8-sig")

    # Simple-interest (uncompounded fixed 100.00 U base) audit
    prior_bal = np.r_[100.0, tr_sp["balanceAfterUsd"].values[:-1]]
    acct_ret = tr_sp["netPnlUsd"].values / prior_bal
    simple_100u_final = round(float(100.0 + (100.0 * acct_ret).sum()), 2)

    monthly = {}
    t_tmp = tr_sp.copy()
    t_tmp["ym"] = pd.to_datetime(t_tmp["entryTime"]).dt.strftime("%Y-%m")
    for ym, grp in t_tmp.groupby("ym"):
        monthly[ym] = {
            "trades": int(len(grp)),
            "winRatePct": round(float((grp["netPnlUsd"] > 0).mean() * 100.0), 2),
            "netPnlUsd": round(float(grp["netPnlUsd"].sum()), 2),
        }

    print("=== [2/3] Running V8 Continuous Daily Volume Plateau ($10M -> $20M/day) ===", flush=True)
    vol_plateau = {}
    for vol_m in [10.0, 12.5, 15.0, 17.5, 20.0]:
        _, u_v, s_v, r_v = prepare_v8_oos_packed(grid_all, spec_j_df, pit_lut, meta_v8, vol_m * 1e6)
        _, _, rep_v = simulate_v8_zeropeek(
            u_v, s_v, r_v, cfg, mode="isolated_kelly_sprint",
            use_open_bell_guard=True, use_spec_j_xgb=True,
            use_smooth_ramp_and_soft_consensus=True, use_dynamic_liq_cap=True,
        )
        vol_plateau[f"vol_{vol_m:.1f}M"] = {
            "finalEquity": rep_v["finalEquity"],
            "winRatePct": rep_v["winRatePct"],
            "profitFactor": rep_v["profitFactor"],
            "maxDrawdownPct": rep_v["maxDrawdownPct"],
            "sharpeAnnual": rep_v["sharpeAnnual"],
            "totalTrades": rep_v["totalTrades"],
            "isolatedLiqCount": rep_v["isolatedLiqCount"],
        }
        print(f"  >={vol_m:4.1f}M/day: Eq=${rep_v['finalEquity']:8.2f} | WR={rep_v['winRatePct']:5.2f}% ({rep_v['totalTrades']}tr) | PF={rep_v['profitFactor']:5.2f} | DD={rep_v['maxDrawdownPct']:6.2f}% | Sh={rep_v['sharpeAnnual']:4.2f}", flush=True)

    ablation_json = json.loads((PIT_CACHE / "v8_zeropeek_ablation.json").read_text(encoding="utf-8"))
    sig_plateau_raw = ablation_json["7_AllFour_V8_Full"]["plateau5Scales"]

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
    (V8_OUT / "universe_pit20m_dynamic_v8.json").write_text(json.dumps(universe_meta, indent=2, ensure_ascii=False), encoding="utf-8")

    report = {
        "elapsedSeconds": round(time.time() - t0, 1),
        "v7Benchmark": {
            "finalEquitySprint": 4190.32,
            "finalEquityHalfKelly": 1577.42,
            "maxDrawdownPct": -25.20,
            "halfKellyMaxDrawdownPct": -17.73,
            "sharpeAnnual": 7.86,
            "winRatePct": 79.69,
            "profitFactor": 12.00,
            "totalTrades": 64,
            "perturbationPlateauMedianEq": 1331.38,
        },
        "v8BeatsV7": bool(
            sum_sp["finalEquity"] > 4190.32
            and sum_sp["maxDrawdownPct"] >= -25.20
            and sum_sp["isolatedLiqCount"] == 0
        ),
        "v8DynamicUniverseMeta": universe_meta,
        "v8IsolatedKellySprint": sum_sp,
        "v8HalfKelly": sum_hk,
        "v8SimpleInterestNoCompounding100U": simple_100u_final,
        "v8ZeroPeekingProtocol": {
            "preOct2026MarSepStudyRows": 1242029,
            "rejected1605NyForceCloseRule": "Rejected BEFORE touching OOS because Mar-Sep 2026 blind check showed -2.42 bps < -1.87 bps",
            "accepted0920To0940NyOpenBellLoneVoteGuard": "Accepted BEFORE touching OOS because Mar-Sep 2026 showed 40.51%-44.44% WR and -18.04 bps during opening bell auction",
            "specialistJXgbFoldLogs": logs_j,
        },
        "v8LockedAblationMatrix": ablation_json,
        "v8AntiOverfittingAudit": {
            "monthlyOosBreakdown": monthly,
            "signalThresholdPerturbationPlateau": sig_plateau_raw,
            "perturbationPlateauMedianEq": ablation_json["7_AllFour_V8_Full"]["plateauMedianEq"],
            "dailyVolumeThresholdPlateau_10M_to_20M": vol_plateau,
        },
    }
    (V8_OUT / "backtest_report_v8_zeropeek_pit20m.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n=== [3/3] Saved V8 complete outputs to {V8_OUT} in {time.time()-t0:.1f}s! ===", flush=True)
    print(f"V8 Sprint: ${sum_sp['finalEquity']:.2f} (WR={sum_sp['winRatePct']}%, DD={sum_sp['maxDrawdownPct']}%, Sh={sum_sp['sharpeAnnual']}, SimpleNoCompound=${simple_100u_final:.2f}) | Half-Kelly: ${sum_hk['finalEquity']:.2f} (WR={sum_hk['winRatePct']}%, DD={sum_hk['maxDrawdownPct']}%, Sh={sum_hk['sharpeAnnual']})", flush=True)
    print("Monthly Breakdown:", json.dumps(monthly, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
