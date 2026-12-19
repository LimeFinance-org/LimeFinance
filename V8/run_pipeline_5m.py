import json
import time
import pandas as pd

from lime_quant.config import QuantConfig
from lime_quant.universe import build_multi_asset_universe
from lime_quant.data_fetcher_5m import fetch_historical_panel_5m
from lime_quant.features_5m import build_feature_panel_5m
from lime_quant.labeling_5m import attach_5m_wave_labels
from lime_quant.trainer_5m import run_purged_walk_forward_5m
from lime_quant.backtester_5m import prepare_fast_sim_slices_5m, simulate_portfolio_5m


def evaluate_5m_asymmetric_buckets(scored: pd.DataFrame) -> list:
    sub = scored[(scored["wf_fold"] >= 0) & scored["is_tradable_event"]].copy()
    rows = []
    for side_name, z_col, p_col, e_col, r_col in [
        ("LONG", "z_long", "prob_long", "exp_net_long", "net_ret_long"),
        ("SHORT", "z_short", "prob_short", "exp_net_short", "net_ret_short"),
    ]:
        valid = sub.dropna(subset=[z_col, p_col, e_col, r_col]).copy()
        valid = valid[valid[e_col] > -0.0008]  # exclude gated-off inactive folds
        for zlo, zhi in [(1.8, 2.2), (2.2, 2.6), (2.6, 3.0), (3.0, 15.0)]:
            b = valid[(valid[z_col] >= zlo) & (valid[z_col] < zhi)]
            if len(b) >= 15:
                rows.append({
                    "side": side_name,
                    "zBucket": f"[{zlo:.1f}, {zhi:.1f}) sigma",
                    "samples": int(len(b)),
                    "uniqueSymbols": int(b["symbol"].nunique()),
                    "avgCalProbPct": round(float(b[p_col].mean() * 100.0), 2),
                    "actualNetWinRatePct": round(float((b[r_col] > 0).mean() * 100.0), 2),
                    "avgNetRetBps": round(float(b[r_col].mean() * 1e4), 2),
                })
    return rows


def main() -> None:
    t0 = time.time()
    cfg = QuantConfig()
    print("=== [1/5] Multi-Asset Universe (US Blue-Chips + BTC/ETH/HYPE) ===", flush=True)
    _, symbols = build_multi_asset_universe(cfg)
    print(f"Universe ({len(symbols)}): {symbols}", flush=True)

    feat_cache = cfg.data_dir / "labeled_panel_5m_oi_depth_v2.parquet"
    if feat_cache.exists():
        print("\n=== [2-3/5] Loading Cached v2 5m + Real OI + OrderBook Depth Panel (1.06M bars) ===", flush=True)
        labeled_panel = pd.read_parquet(feat_cache)
    else:
        raw_5m = fetch_historical_panel_5m(symbols, cfg)
        feat_5m = build_feature_panel_5m(raw_5m)
        labeled_panel = attach_5m_wave_labels(feat_5m, cfg)
        labeled_panel.to_parquet(feat_cache, index=False)

    print(f"5m Panel ready: {labeled_panel.shape}", flush=True)

    print("\n=== [4/5] Running Purged Walk-Forward (6.5h Purge Gap) Asymmetric 5m OI+Depth Training ===", flush=True)
    scored_panel, fold_logs = run_purged_walk_forward_5m(labeled_panel, cfg)
    print(f"Completed {len(fold_logs)} asset-class walk-forward folds in {time.time()-t0:.1f}s.", flush=True)
    for fl in fold_logs:
        print(" ", fl, flush=True)

    bucket_stats = evaluate_5m_asymmetric_buckets(scored_panel)
    print("\n=== 5m Asymmetric Out-of-Sample Monotonicity (Strict 0.15% Cost) ===", flush=True)
    for b in bucket_stats:
        print(
            f"  {b['side']:5s} {b['zBucket']:18s} n={b['samples']:5d} (syms={b['uniqueSymbols']:2d})  "
            f"calProb={b['avgCalProbPct']:5.2f}%  actualNetWin={b['actualNetWinRatePct']:5.2f}%  "
            f"avgNet={b['avgNetRetBps']:+6.2f} bps",
            flush=True,
        )

    print("\n=== [5/5] Running 5m 20x Isolated-Margin Compounding Backtests (Strict Cost = 0.15%) ===", flush=True)
    uniq_ts, slices = prepare_fast_sim_slices_5m(scored_panel)

    # A. Balanced 20x Isolated Compounding Mode (Risk 2.2%..4.2% per trade, up to 10 slots)
    eq_bal, tr_bal, sum_bal = simulate_portfolio_5m(
        uniq_ts, slices, cfg, start_utc=cfg.pure_oos_start_utc,
        enable_compounding=True, aggressive_turbo=False,
        adaptive_z_hurdle=2.60, min_prob_hurdle=0.500, min_exp_net_bps=4.0,
    )
    # B. Aggressive Full-Firepower 20x Isolated Compounding Mode (Risk 4.8%..8.8% per sniper slot, concentrated 6 slots)
    eq_agg, tr_agg, sum_agg = simulate_portfolio_5m(
        uniq_ts, slices, cfg, start_utc=cfg.pure_oos_start_utc,
        enable_compounding=True, aggressive_turbo=True,
        adaptive_z_hurdle=2.60, min_prob_hurdle=0.500, min_exp_net_bps=4.0,
    )
    # C. Same Aggressive Signals WITHOUT Compounding (Fixed 100U Base) to verify true Compounding lift
    eq_nocomp, tr_nocomp, sum_nocomp = simulate_portfolio_5m(
        uniq_ts, slices, cfg, start_utc=cfg.pure_oos_start_utc,
        enable_compounding=False, aggressive_turbo=True,
        adaptive_z_hurdle=2.60, min_prob_hurdle=0.500, min_exp_net_bps=4.0,
    )

    print("\n--- A. Balanced 20x Isolated Compounding (5m OI+BookDepth, Oct-Dec Pure OOS) ---", flush=True)
    print(json.dumps(sum_bal, indent=2, ensure_ascii=False), flush=True)

    print("\n--- B. Aggressive Full-Firepower 20x Isolated Compounding (5m OI+BookDepth, Oct-Dec Pure OOS) ---", flush=True)
    print(json.dumps(sum_agg, indent=2, ensure_ascii=False), flush=True)

    print("\n--- C. Non-Compounding Comparison (Same Aggressive Signals, Fixed 100U Sizing Base) ---", flush=True)
    print(json.dumps(sum_nocomp, indent=2, ensure_ascii=False), flush=True)

    eq_agg.to_csv(cfg.output_dir / "equity_curve_5m_aggressive_oos.csv", index=False)
    tr_agg.to_csv(cfg.output_dir / "trades_5m_aggressive_oos.csv", index=False)
    eq_bal.to_csv(cfg.output_dir / "equity_curve_5m_balanced_oos.csv", index=False)
    tr_bal.to_csv(cfg.output_dir / "trades_5m_balanced_oos.csv", index=False)

    report_5m = {
        "elapsedSeconds": round(time.time() - t0, 1),
        "strictRoundTripCostPct": cfg.round_trip_cost * 100.0,
        "leverage": cfg.leverage,
        "marginMode": "ISOLATED",
        "walkForwardFolds": fold_logs,
        "asymmetricZBuckets": bucket_stats,
        "oosBalancedCompounding": sum_bal,
        "oosAggressiveCompounding": sum_agg,
        "oosAggressiveNoCompounding": sum_nocomp,
    }
    (cfg.output_dir / "backtest_report_5m.json").write_text(
        json.dumps(report_5m, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\nSaved complete 5m asymmetric OI+Depth report to {cfg.output_dir} in {time.time()-t0:.1f}s", flush=True)


if __name__ == "__main__":
    main()
