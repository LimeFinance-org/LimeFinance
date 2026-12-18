import json
import time
import pandas as pd

from lime_quant.config import QuantConfig
from lime_quant.universe import build_multi_asset_universe
from lime_quant.data_fetcher import fetch_historical_panel
from lime_quant.features import build_feature_panel
from lime_quant.labeling import attach_triple_barrier_labels
from lime_quant.trainer import run_purged_walk_forward
from lime_quant.backtester import prepare_fast_sim_slices, simulate_portfolio_fast


def evaluate_edge_buckets(scored: pd.DataFrame) -> list:
    """Evaluates strictly out-of-sample net win-rate & net expectancy across predicted wave tiers."""
    sub = scored[(scored["wf_fold"] >= 0) & scored["is_tradable_event"]].dropna(subset=["exp_gross_move"]).copy()
    rows = []
    for side_name, sign, p_col, y_col, r_col in [
        ("LONG", +1.0, "prob_long", "y_long", "net_ret_long"),
        ("SHORT", -1.0, "prob_short", "y_short", "net_ret_short"),
    ]:
        valid = sub.dropna(subset=[p_col, y_col, r_col]).copy()
        valid["dir_bps"] = sign * valid["exp_gross_move"] * 1e4
        for lo, hi in [(10, 18), (18, 24), (24, 30), (30, 38), (38, 200)]:
            b = valid[(valid["dir_bps"] >= lo) & (valid["dir_bps"] < hi) & (valid[p_col] >= 0.47)]
            if len(b) >= 12:
                rows.append({
                    "side": side_name,
                    "predGrossBpsBucket": f"[{lo}, {hi}) bps",
                    "samples": int(len(b)),
                    "avgCalProbPct": round(float(b[p_col].mean() * 100.0), 2),
                    "actualNetWinRatePct": round(float(b[y_col].mean() * 100.0), 2),
                    "avgNetRetBps": round(float(b[r_col].mean() * 1e4), 2),
                })
    return rows


def main() -> None:
    t0 = time.time()
    cfg = QuantConfig()
    print("=== [1/5] Building Multi-Asset Universe (US Equities + BTC/ETH/HYPE) ===", flush=True)
    universe, symbols = build_multi_asset_universe(cfg)
    print(f"Selected {len(symbols)} symbols: {symbols}", flush=True)

    feat_cache = cfg.data_dir / "labeled_panel_cs_wave_v4.parquet"
    if feat_cache.exists():
        print("\n=== [2-3/5] Loading Cached Zero-Leakage Feature & 6h-Trailing Wave Panel ===", flush=True)
        labeled_panel = pd.read_parquet(feat_cache)
    else:
        print("\n=== [2/5] Loading Historical 15m Klines + Taker Flow + Premium Basis ===", flush=True)
        raw_panel = fetch_historical_panel(symbols, cfg)
        print(f"Loaded {len(raw_panel)} symbols, {sum(len(v) for v in raw_panel.values()):,} total 15m bars.", flush=True)

        print("\n=== [3/5] Computing Zero-Leakage Features & Exact 6h Trailing Wave Labels ===", flush=True)
        feat_panel = build_feature_panel(raw_panel, cfg)
        labeled_panel = attach_triple_barrier_labels(feat_panel, cfg)
        labeled_panel.to_parquet(feat_cache, index=False)

    trad_cnt = int(labeled_panel["is_tradable_event"].sum())
    print(f"Panel ready: {labeled_panel.shape}, Active Non-Crash Events = {trad_cnt:,} ({trad_cnt/len(labeled_panel)*100:.1f}%)", flush=True)

    print("\n=== [4/5] Running Purged Walk-Forward (6.5h Purge Gap) Dual-Engine Wave Training ===", flush=True)
    scored_panel, fold_logs = run_purged_walk_forward(labeled_panel, cfg)
    print(f"Completed {len(fold_logs)} asset-class walk-forward folds in {time.time()-t0:.1f}s.", flush=True)
    for fl in fold_logs:
        print(" ", fl, flush=True)

    bucket_stats = evaluate_edge_buckets(scored_panel)
    print("\n=== Out-of-Sample Monotonicity Check: Predicted Wave vs Actual Net Win-Rate (After 0.15% Cost) ===", flush=True)
    for b in bucket_stats:
        print(
            f"  {b['side']:5s} {b['predGrossBpsBucket']:15s} n={b['samples']:5d}  "
            f"calProb={b['avgCalProbPct']:5.2f}%  actualNetWin={b['actualNetWinRatePct']:5.2f}%  "
            f"avgNet={b['avgNetRetBps']:+6.2f} bps",
            flush=True,
        )

    print("\n=== [5/5] Running Event-Driven 20x Isolated-Margin Portfolio Backtests (Cost = 0.15%) ===", flush=True)
    uniq_ts, slices = prepare_fast_sim_slices(scored_panel)

    # A. Full Walk-Forward OOS Window (Mid-July -> Dec 17, 2026): Uncapped Chandelier Trailing (<=6h) + Dynamic Rotation
    eq_full, tr_full, sum_full = simulate_portfolio_fast(
        uniq_ts, slices, cfg, start_utc=None,
        enable_dynamic_rotation=True, equal_slot_sizing=False, fixed_60m_cap_mode=False,
    )
    # B. Ablation Comparison: Fixed 60m Limit + Small Fixed TP ("只吃一点就跑") + Equal Slots + No Rotation
    _, _, sum_fixed_60m = simulate_portfolio_fast(
        uniq_ts, slices, cfg, start_utc=None,
        enable_dynamic_rotation=False, equal_slot_sizing=True, fixed_60m_cap_mode=True,
    )
    # C. Recent Pure Out-of-Sample Holdout Window (2026-10-01 -> 2026-12-17, Fresh 100 USDT)
    eq_recent, tr_recent, sum_recent = simulate_portfolio_fast(
        uniq_ts, slices, cfg, start_utc=cfg.pure_oos_start_utc,
        enable_dynamic_rotation=True, equal_slot_sizing=False, fixed_60m_cap_mode=False,
    )

    print("\n--- A. Full Walk-Forward OOS (<=6h Trailing Runner + High-Win-Rate Tiered + Dynamic Rotation) ---", flush=True)
    print(json.dumps(sum_full, indent=2, ensure_ascii=False), flush=True)

    print("\n--- B. Baseline Ablation (Fixed 60m Limit + Small Fixed TP + Equal Slots) ---", flush=True)
    print(json.dumps(sum_fixed_60m, indent=2, ensure_ascii=False), flush=True)

    print(f"\n--- C. Sacred Pure Out-of-Sample Holdout ({cfg.pure_oos_start_utc} -> 2026-12-17, Fresh 100U) ---", flush=True)
    print(json.dumps(sum_recent, indent=2, ensure_ascii=False), flush=True)

    eq_full.to_csv(cfg.output_dir / "equity_curve_full_oos.csv", index=False)
    tr_full.to_csv(cfg.output_dir / "trades_full_oos.csv", index=False)
    eq_recent.to_csv(cfg.output_dir / "equity_curve_recent_oos.csv", index=False)
    tr_recent.to_csv(cfg.output_dir / "trades_recent_oos.csv", index=False)

    report_json = {
        "elapsedSeconds": round(time.time() - t0, 1),
        "config": {
            "initialCapital": cfg.initial_capital,
            "leverage": cfg.leverage,
            "marginMode": "ISOLATED",
            "roundTripCostPct": cfg.round_trip_cost * 100.0,
            "maxHoldHours": cfg.max_hold_bars * 0.25,
            "maxSlots": cfg.max_slots,
            "entryGrossHurdleBps": cfg.entry_gross_hurdle * 1e4,
            "entryProbThreshold": cfg.entry_prob_threshold,
            "rotationEdgeHurdleBps": cfg.rotation_edge_hurdle * 1e4,
        },
        "walkForwardFolds": fold_logs,
        "probabilityCalibrationBuckets": bucket_stats,
        "fullWalkForwardOOS": sum_full,
        "baselineFixed60mSmallTP": sum_fixed_60m,
        "recentPureOOS": sum_recent,
    }
    (cfg.output_dir / "backtest_report.json").write_text(
        json.dumps(report_json, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nSaved complete outputs to {cfg.output_dir} in {time.time() - t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
