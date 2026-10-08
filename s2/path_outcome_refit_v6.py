#!/usr/bin/env python3
"""Fast refit test: train on the first half, forward-test on 30 symbols.

The strategy architecture and thresholds are frozen from the 30-symbol
development screen.  Only the model is refit with all labels available before
the 50% boundary; no label window is allowed to cross that boundary.
"""

from __future__ import annotations

import argparse
import json
import pickle
import warnings
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier

import dca_signal_research as base
import path_outcome_dca as prior
import path_outcome_dca_v3 as v3


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_path_outcome_v6_30"
EXEC_TF = "5m"
REFIT_FRACTION = 0.50
FORWARD_FRACTION = 0.50
MODEL_SPEC = {"name": "path_tp3_sl5_h48", "tp_pct": 0.03, "stop_pct": 0.05, "hold_hours": 48}

# Frozen before this run from the 30-symbol development result.
FROZEN = {
    "name": "refit50_q0.65_addq0.70_a3_i3_m1.2_tp3_sl10",
    "gate": {"name": "none"},
    "threshold": 0.65,
    "add_threshold": 0.70,
    "dca": {
        "name": "a3_i3_m1.2_tp3_sl10",
        "interval_pct": 0.03,
        "multiplier": 1.2,
        "max_adds": 3,
        "tp_pct": 0.03,
        "stop_pct": 0.10,
        "hold_hours": 48,
        "opposite_bars": 2,
    },
}


def collect_first_half(symbols: list[str], max_samples: int = 180_000) -> tuple[np.ndarray, np.ndarray]:
    old_fraction = prior.MODEL_TRAIN_FRACTION
    prior.MODEL_TRAIN_FRACTION = REFIT_FRACTION
    try:
        return prior.collect_training(symbols, MODEL_SPEC, max_samples=max_samples)
    finally:
        prior.MODEL_TRAIN_FRACTION = old_fraction


def fit_refit(symbols: list[str], output: Path) -> Any:
    model_file = output / "path_models.pkl"
    if model_file.exists():
        with model_file.open("rb") as handle:
            cached = pickle.load(handle)
        if MODEL_SPEC["name"] in cached:
            print("reused first-half refit model", flush=True)
            return cached[MODEL_SPEC["name"]]
    x_train, y_train = collect_first_half(symbols)
    counts = np.bincount(y_train, minlength=3).astype(float)
    weights = len(y_train) / np.maximum(3.0 * counts, 1.0)
    sample_weight = weights[y_train]
    model = LGBMClassifier(
        objective="multiclass", num_class=3, n_estimators=220,
        learning_rate=0.035, num_leaves=15, max_depth=4,
        min_child_samples=120, subsample=0.85, colsample_bytree=0.85,
        reg_lambda=4.0, random_state=20260812, n_jobs=-1, verbosity=-1,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model.fit(x_train, y_train, sample_weight=sample_weight)
    with model_file.open("wb") as handle:
        pickle.dump({MODEL_SPEC["name"]: model}, handle, protocol=pickle.HIGHEST_PROTOCOL)
    (output / "model_metadata.json").write_text(json.dumps({"train_fraction": REFIT_FRACTION, "samples": len(y_train), "class_counts": counts.tolist(), "class_weights": weights.tolist()}, indent=2), encoding="utf-8")
    return model


def run_forward(symbols: list[str], model: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    all_trades: list[dict[str, Any]] = []
    signal_count = 0
    signal_correct = 0
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        start = int(n * FORWARD_FRACTION)
        entry = v3.signal(market, model, FROZEN["threshold"], FROZEN["gate"])
        add = v3.signal(market, model, FROZEN["add_threshold"], FROZEN["gate"])
        stats = base.signal_stats(entry, market["close"], start, n, base.horizon_bars(EXEC_TF))
        signal_count += int(stats["signals"])
        signal_correct += int(stats["correct"])
        dca = dict(FROZEN["dca"])
        batch = base.simulate_symbol_batch(symbol, market, entry, [dca], start, n, add_signal=add, strict_pending_add=True)
        all_trades.extend(prior.annotate(batch[dca["name"]], n, FROZEN["name"]))
        if count % 10 == 0 or count == len(symbols):
            print(f"v6 forward {count}/{len(symbols)}", flush=True)
    summary = base.summarize_trades(all_trades, 0.50, 1.0)
    forward_days = len(symbols) * 15.0
    summary["raw_signal_count"] = signal_count
    summary["raw_signal_accuracy_pct"] = 100.0 * signal_correct / max(signal_count, 1)
    summary["signal_rate_per_100_per_day"] = 100.0 * signal_count / max(forward_days, 1e-12)
    return summary, all_trades


def main() -> None:
    global OUT
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    OUT = args.out if args.out.is_absolute() else (Path.cwd() / args.out).resolve()
    OUT.mkdir(parents=True, exist_ok=True)
    symbols = base.common_symbols()
    if 0 < args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(p)] for p in positions]
    print(f"refit train universe={len(base.common_symbols())} forward subset={len(symbols)}", flush=True)
    model = fit_refit(base.common_symbols(), OUT)
    summary, trades = run_forward(symbols, model)
    pd.DataFrame(trades).to_csv(OUT / "forward_trades.csv", index=False)
    (OUT / "forward_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    report = {"protocol": "refit labels use first 50%; forward is second 50%; deterministic 30-symbol subset", "frozen": FROZEN, "forward": summary, "target_met": bool(summary["win_rate_pct"] >= 70.0 and summary["net_pnl_usdt"] > 0.0 and summary["signal_rate_per_100_per_day"] >= 50.0), "real_orders_allowed": False}
    (OUT / "V6_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
