#!/usr/bin/env python3
"""Frozen-signal test of genuinely reachable DCA ladders.

The first s2 run found zero supplements because its selected 5% stop and 5%
adverse interval make a supplement impossible under stop-before-add execution.
This follow-up keeps the selected 5m LightGBM q=.60 signal frozen and tests a
predeclared ladder grid whose stop can actually sit beyond one or more grid
levels.  DCA parameters are selected on the first half's two validation
blocks, then frozen for the second-half forward test.

The purpose is not to search for a favorable forward result.  It is to answer
the concrete question: does a real, reachable five-level ladder improve final
trade accuracy enough to compensate for its larger capital and tail risk?
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import dca_signal_research as d


HERE = Path(__file__).resolve().parent
OUT = HERE / "results_dca_ladder"
OUT.mkdir(parents=True, exist_ok=True)

SIGNAL_EXEC_TF = "5m"
SIGNAL_NAME = "lgbm_q0.60"
SIGNAL_THRESHOLD = 0.60
DEVELOPMENT_START = 0.20
DEVELOPMENT_END = 0.50
FORWARD_START = 0.50
PURGE_BARS = 576  # 48h at 5m; no fold uses labels beyond its validation block.


def make_ladder_configs() -> list[dict[str, Any]]:
    configs: list[dict[str, Any]] = []
    # Stops are intentionally wider than the user's 1-5% request in the
    # ladder branch.  A five-level adverse grid cannot be reached with a 1-5%
    # stop; those requested stops are audited separately in the report.
    for interval in (0.03, 0.04, 0.05):
        for multiplier in (1.2, 1.5, 2.0):
            for max_adds in (0, 1, 3, 5):
                for stop in (0.05, 0.10, 0.15, 0.20):
                    config = {
                        "name": f"i{interval:.0%}_m{multiplier:.1f}_a{max_adds}_tp5_sl{stop:.0%}",
                        "interval_pct": interval,
                        "multiplier": multiplier,
                        "max_adds": max_adds,
                        "tp_pct": 0.05,
                        "stop_pct": stop,
                        "hold_hours": 48,
                        "opposite_bars": 2,
                    }
                    config["geometric_levels_before_stop"] = max(0, min(max_adds, int(np.ceil(stop / interval) - 1)))
                    configs.append(config)
    return configs


LADDER_CONFIGS = make_ladder_configs()


def load_signal_models(symbols: list[str]) -> Any:
    # Only the frozen 5m model is needed for this follow-up.  Fitting the
    # unused 3m model would add several minutes without changing the test.
    x_train, y_train = d.collect_model_training(symbols, SIGNAL_EXEC_TF)
    if d.LGBMClassifier is None:
        raise RuntimeError("LightGBM is unavailable")
    model = d.LGBMClassifier(
        objective="multiclass",
        num_class=3,
        n_estimators=160,
        learning_rate=0.05,
        num_leaves=15,
        max_depth=4,
        min_child_samples=100,
        subsample=0.85,
        colsample_bytree=0.85,
        reg_lambda=2.0,
        random_state=d.MODEL_RANDOM_STATE + d.TF_MINUTES[SIGNAL_EXEC_TF],
        n_jobs=-1,
        verbosity=-1,
    )
    model.fit(x_train, y_train)
    print(f"fitted frozen LightGBM {SIGNAL_EXEC_TF} samples={len(y_train)}", flush=True)
    return model


def evaluate_phase(
    symbols: list[str],
    model: Any,
    start_fraction: float,
    end_fraction: float,
    save_trades: bool,
) -> tuple[pd.DataFrame, dict[str, list[dict[str, Any]]], dict[str, int]]:
    trades_by_config: dict[str, list[dict[str, Any]]] = {config["name"]: [] for config in LADDER_CONFIGS}
    signal_counts = {"signals": 0, "correct": 0}
    for count, symbol in enumerate(symbols, start=1):
        market = d.load_market(symbol, SIGNAL_EXEC_TF)
        n = len(market["close"])
        start = int(n * start_fraction)
        end = int(n * end_fraction)
        signal = d.model_signal(market, model, SIGNAL_THRESHOLD)
        stats = d.signal_stats(signal, market["close"], start, end, d.horizon_bars(SIGNAL_EXEC_TF))
        d.accumulate_signal_stats(signal_counts, stats)
        batch = d.simulate_symbol_batch(symbol, market, signal, LADDER_CONFIGS, start, end)
        for config in LADDER_CONFIGS:
            trades_by_config[config["name"]].extend(d.annotate_trades(batch[config["name"]], n, SIGNAL_EXEC_TF, SIGNAL_NAME))
        if count % 25 == 0 or count == len(symbols):
            phase = "development" if start_fraction < FORWARD_START else "forward"
            print(f"{phase} ladder {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    for config in LADDER_CONFIGS:
        trades = trades_by_config[config["name"]]
        summary = d.summarize_trades(trades, start_fraction, end_fraction)
        rows.append({
            **{f"param_{key}": value for key, value in config.items()},
            **summary,
        })
    return pd.DataFrame(rows), trades_by_config, signal_counts


def select_development(table: pd.DataFrame) -> pd.Series:
    table["frequency_ok"] = table.trades >= d.MIN_TRADES_PER_FOLD
    table["accuracy_ok"] = table.win_rate_pct >= 70.0
    table["positive_ok"] = table.net_pnl_usdt > 0.0
    # The two internal folds are evaluated separately below.  The primary
    # selection still requires both folds to be stable, not just the aggregate.
    feasible = table[table.frequency_ok & table.accuracy_ok & table.positive_ok]
    pool = feasible if not feasible.empty else table[table.frequency_ok & table.accuracy_ok]
    if pool.empty:
        pool = table[table.frequency_ok] if not table[table.frequency_ok].empty else table
    return pool.sort_values(["net_pnl_usdt", "profit_factor", "win_rate_pct"], ascending=False, kind="stable").iloc[0]


def main() -> None:
    symbols = d.common_symbols()
    print(f"common_symbols={len(symbols)} signal={SIGNAL_EXEC_TF}/{SIGNAL_NAME} configs={len(LADDER_CONFIGS)}", flush=True)
    model = load_signal_models(symbols)

    # Select only on two disjoint validation blocks inside the first half.
    fold_tables: list[pd.DataFrame] = []
    dev_trade_cache: dict[str, list[dict[str, Any]]] = {}
    for fold, (start_fraction, end_fraction) in enumerate(((0.20, 0.35), (0.35, 0.50)), start=1):
        table, trades, counts = evaluate_phase(symbols, model, start_fraction, end_fraction, save_trades=False)
        table["fold"] = fold
        table["signal_count"] = counts["signals"]
        table["signal_accuracy_pct"] = 100.0 * counts["correct"] / max(counts["signals"], 1)
        fold_tables.append(table)
        for name, values in trades.items():
            dev_trade_cache[f"{fold}:{name}"] = values
    fold_detail = pd.concat(fold_tables, ignore_index=True)
    fold_detail.to_csv(OUT / "development_folds.csv", index=False)
    summary = fold_detail.groupby(["param_name"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_pnl_usdt=("net_pnl_usdt", "mean"), min_net_pnl_usdt=("net_pnl_usdt", "min"), max_drawdown_usdt=("max_drawdown_usdt", "max"),
        mean_trades=("trades", "mean"), min_trades=("trades", "min"), mean_adds=("avg_adds", "mean"), max_adds_observed=("max_adds", "max"),
        min_level_accuracy_pct=("level_signal_accuracy_pct", "min"), max_loss_run=("loss_run_max", "max"),
    )
    params = pd.DataFrame([{f"param_{key}": value for key, value in config.items()} for config in LADDER_CONFIGS])
    summary = params.merge(summary, on="param_name", how="left")
    summary["frequency_ok"] = summary.min_trades >= d.MIN_TRADES_PER_FOLD
    summary["accuracy_ok"] = summary.min_win_rate_pct >= 70.0
    summary["positive_ok"] = summary.min_net_pnl_usdt > 0.0
    summary["risk_score"] = summary.min_net_pnl_usdt - 0.25 * summary.max_drawdown_usdt
    feasible = summary[summary.frequency_ok & summary.accuracy_ok & summary.positive_ok]
    pool = feasible if not feasible.empty else summary[summary.frequency_ok & summary.accuracy_ok]
    if pool.empty:
        pool = summary[summary.frequency_ok] if not summary[summary.frequency_ok].empty else summary
    selected = pool.sort_values(["min_net_pnl_usdt", "risk_score", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    summary["selected_for_forward"] = summary.param_name == selected.param_name
    summary.to_csv(OUT / "development_summary.csv", index=False)
    print("development ladder selected", selected.to_dict(), flush=True)

    forward_table, forward_trades, signal_counts = evaluate_phase(symbols, model, FORWARD_START, 1.0, save_trades=True)
    selected_forward = forward_table[forward_table.param_name == selected.param_name].iloc[0]
    forward_table.to_csv(OUT / "forward_comparison.csv", index=False)
    pd.DataFrame(forward_trades[selected.param_name]).drop(columns=["fills_json"], errors="ignore").to_csv(OUT / "selected_forward_trades.csv", index=False)

    selected_config = next(config for config in LADDER_CONFIGS if config["name"] == selected.param_name)
    result = {
        "status": "PASS",
        "study": "dca_ladder_frozen_signal",
        "common_symbols": len(symbols),
        "timeframes": ["1m", "3m", "5m", "15m"],
        "frozen_signal": {"exec_tf": SIGNAL_EXEC_TF, "name": SIGNAL_NAME, "probability_threshold": SIGNAL_THRESHOLD, "model_train_fraction": d.MODEL_TRAIN_FRACTION},
        "ladder_config_count": len(LADDER_CONFIGS),
        "development_selected": selected.to_dict(),
        "selected_config": selected_config,
        "forward_selected": selected_forward.to_dict(),
        "forward_signal_count": signal_counts["signals"],
        "forward_signal_accuracy_pct": 100.0 * signal_counts["correct"] / max(signal_counts["signals"], 1),
        "target_met": bool(selected_forward["win_rate_pct"] >= 70.0 and selected_forward["net_pnl_usdt"] > 0.0),
        "real_orders_allowed": False,
        "costs": {"fee_bps_per_side": 5.0, "slippage_bps_per_side": 1.0, "initial_notional_usdt": d.INITIAL_NOTIONAL},
        "notes": [
            "The direction model is frozen before DCA parameter selection and the second half.",
            "The selected DCA configuration is chosen only from two disjoint folds in the first half.",
            "The ladder branch deliberately includes stops wider than 5% because a five-level 3-5% adverse grid is not reachable with a 1-5% stop.",
            "Same-symbol overlap is disallowed; completed positions only are scored.",
            "This is still not live authorization; exchange paper trading and portfolio-level margin controls remain required.",
        ],
    }
    (OUT / "selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    report = [
        "# 可实际触发的五级分仓前向测试", "",
        f"冻结信号：5m LightGBM `q={SIGNAL_THRESHOLD:.2f}`；共同币种 {len(symbols)}；使用 1m/3m/5m/15m 特征。",
        f"开发期选择：`{selected.param_name}`；开发期最差折净利润 {selected.min_net_pnl_usdt:.4f} USDT，最差折胜率 {selected.min_win_rate_pct:.2f}%。",
        f"冻结前向：交易 {selected_forward.trades}，胜率 {selected_forward.win_rate_pct:.2f}%，净利润 {selected_forward.net_pnl_usdt:.4f} USDT，Profit Factor {selected_forward.profit_factor:.3f}，最大回撤 {selected_forward.max_drawdown_usdt:.4f} USDT。",
        f"补仓与尾部：平均补仓 {selected_forward.avg_adds:.2f} 次，最多实际补仓 {selected_forward.max_adds} 次，最深单笔浮亏 {selected_forward.max_adverse_pct:.2f}%，最大连续亏损 {selected_forward.loss_run_max} 笔，最大组合名义占用 {selected_forward.max_active_notional:.4f} USDT。",
        "",
        "注意：当止损不超过 5% 时，5% 间隔的第一个补仓点已经与止损重合；要真正测试五次补仓，必须接受约 15%-25% 的价格风险或改用风险预算/波动率止损。",
        "前向不同时满足正净利润、胜率和风险约束时，禁止实盘。",
    ]
    (OUT / "DCA_LADDER_REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
