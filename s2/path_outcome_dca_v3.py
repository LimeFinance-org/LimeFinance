#!/usr/bin/env python3
"""Third path-outcome run: probability calibration and fixed trend gates.

The previous two runs showed that the main failure mode is not a lack of
signals.  This iteration removes class-balancing weights, adds only three
predeclared 15m regime gates, and requires the development candidate to keep
the requested signal rate as well as its two-fold trading statistics.
"""

from __future__ import annotations

import json
import pickle
import warnings
import argparse
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

import dca_signal_research as base
import path_outcome_dca as prior

try:
    from lightgbm import LGBMClassifier
except Exception as exc:  # pragma: no cover
    raise RuntimeError("LightGBM is required") from exc


ROOT = Path(__file__).resolve().parent
OUT = ROOT / "results_path_outcome_v3"
OUT.mkdir(parents=True, exist_ok=True)
MODEL_SOURCE: Path | None = None


def resolve_cli_path(value: Path | None) -> Path | None:
    if value is None or value.is_absolute():
        return value
    from_cwd = Path.cwd() / value
    if from_cwd.exists() or from_cwd.parent.exists():
        return from_cwd.resolve()
    return (ROOT / value).resolve()

EXEC_TF = "5m"
MODEL_SPEC = {"name": "path_tp3_sl5_h48", "tp_pct": 0.03, "stop_pct": 0.05, "hold_hours": 48}
THRESHOLDS = (0.55, 0.60, 0.65, 0.70)
ADD_DELTA = 0.05
DEVELOPMENT_FRACTION = 0.50
MIN_TRADES_PER_FOLD = 20
MIN_SIGNAL_RATE_PER_100_PER_DAY = 50.0

# `none` is a control.  The other gates are fixed before results are read.
GATES: tuple[dict[str, Any], ...] = (
    {"name": "none"},
    {"name": "trend15", "kind": "relaxed"},
    {"name": "trend15_adx20", "kind": "relaxed_adx", "adx_min": 20.0},
    {"name": "strict15", "kind": "strict"},
)

DCA_CONFIGS: tuple[dict[str, Any], ...] = (
    {
        "name": "noadd_tp3_sl5", "interval_pct": 0.03, "multiplier": 1.2,
        "max_adds": 0, "tp_pct": 0.03, "stop_pct": 0.05,
        "hold_hours": 48, "opposite_bars": 2,
    },
    {
        "name": "a1_i3_m1.2_tp3_sl5", "interval_pct": 0.03, "multiplier": 1.2,
        "max_adds": 1, "tp_pct": 0.03, "stop_pct": 0.05,
        "hold_hours": 48, "opposite_bars": 2,
    },
    {
        "name": "a3_i3_m1.2_tp3_sl10", "interval_pct": 0.03, "multiplier": 1.2,
        "max_adds": 3, "tp_pct": 0.03, "stop_pct": 0.10,
        "hold_hours": 48, "opposite_bars": 2,
    },
    {
        "name": "a3_i4_m1.5_tp5_sl15", "interval_pct": 0.04, "multiplier": 1.5,
        "max_adds": 3, "tp_pct": 0.05, "stop_pct": 0.15,
        "hold_hours": 48, "opposite_bars": 2,
    },
)


def fit_model(symbols: list[str]) -> Any:
    if MODEL_SOURCE is not None and MODEL_SOURCE.exists():
        with MODEL_SOURCE.open("rb") as handle:
            cached = pickle.load(handle)
        if isinstance(cached, dict) and MODEL_SPEC["name"] in cached:
            print(f"reused model source {MODEL_SOURCE}", flush=True)
            return cached[MODEL_SPEC["name"]]
    model_file = OUT / "path_models.pkl"
    if model_file.exists():
        with model_file.open("rb") as handle:
            cached = pickle.load(handle)
        if isinstance(cached, dict) and MODEL_SPEC["name"] in cached:
            print("reused cached unweighted path model", flush=True)
            return cached[MODEL_SPEC["name"]]

    x_train, y_train = prior.collect_training(symbols, MODEL_SPEC)
    model = LGBMClassifier(
        objective="multiclass", num_class=3, n_estimators=220,
        learning_rate=0.035, num_leaves=15, max_depth=4,
        min_child_samples=120, subsample=0.85, colsample_bytree=0.85,
        reg_lambda=4.0, random_state=20260812, n_jobs=-1, verbosity=-1,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # Deliberately no class weights: model probabilities should retain
        # their empirical base rate for the fixed cost/edge screen.
        model.fit(x_train, y_train)
    with model_file.open("wb") as handle:
        pickle.dump({MODEL_SPEC["name"]: model}, handle, protocol=pickle.HIGHEST_PROTOCOL)
    (OUT / "model_metadata.json").write_text(
        json.dumps({"model": MODEL_SPEC, "samples": int(len(y_train)), "classes": np.bincount(y_train, minlength=3).tolist()}, indent=2),
        encoding="utf-8",
    )
    return model


def apply_gate(signal: np.ndarray, market: dict[str, np.ndarray], gate: dict[str, Any]) -> np.ndarray:
    result = np.asarray(signal, dtype=np.int8).copy()
    kind = gate.get("kind")
    if kind is None:
        return result
    if kind == "relaxed":
        long_ok = market["15m_relaxed_long"]
        short_ok = market["15m_relaxed_short"]
    elif kind == "relaxed_adx":
        long_ok = market["15m_relaxed_long"] & (market["15m_adx"] >= float(gate["adx_min"]))
        short_ok = market["15m_relaxed_short"] & (market["15m_adx"] >= float(gate["adx_min"]))
    elif kind == "strict":
        long_ok = market["15m_strict_long"]
        short_ok = market["15m_strict_short"]
    else:
        raise ValueError(kind)
    result[(result == 1) & ~long_ok] = 0
    result[(result == -1) & ~short_ok] = 0
    return result


def signal(market: dict[str, np.ndarray], model: Any, threshold: float, gate: dict[str, Any]) -> np.ndarray:
    return apply_gate(prior.path_signal(market, model, threshold), market, gate)


def make_candidates() -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for gate in GATES:
        for threshold in THRESHOLDS:
            add_threshold = min(float(threshold) + ADD_DELTA, 0.90)
            for dca in DCA_CONFIGS:
                result.append({
                    "name": f"{MODEL_SPEC['name']}_{gate['name']}_q{threshold:.2f}_addq{add_threshold:.2f}_{dca['name']}",
                    "gate": dict(gate), "threshold": float(threshold),
                    "add_threshold": add_threshold, "dca": dict(dca),
                })
    return result


def day_count(market: dict[str, np.ndarray], start: int, end: int) -> float:
    bars = max(0, int(end) - int(start))
    return bars * base.TF_MINUTES[EXEC_TF] / 1440.0


def evaluate_development(symbols: list[str], model: Any) -> tuple[pd.DataFrame, dict[str, Any]]:
    specs = make_candidates()
    trades_by_name: dict[str, list[dict[str, Any]]] = {item["name"]: [] for item in specs}
    signal_counts: dict[str, int] = {item["name"]: 0 for item in specs}
    for count, symbol in enumerate(symbols, start=1):
        market = base.load_market(symbol, EXEC_TF)
        n = len(market["close"])
        dev_end = int(n * DEVELOPMENT_FRACTION)
        entry_cache: dict[tuple[str, float], np.ndarray] = {}
        add_cache: dict[tuple[str, float], np.ndarray] = {}
        for gate in GATES:
            for threshold in THRESHOLDS:
                key = (str(gate["name"]), float(threshold))
                entry_cache[key] = signal(market, model, threshold, gate)
                add_cache[key] = signal(market, model, min(threshold + ADD_DELTA, 0.90), gate)

        entry_columns: list[np.ndarray] = []
        add_columns: list[np.ndarray] = []
        configs: list[dict[str, Any]] = []
        for item in specs:
            key = (str(item["gate"]["name"]), float(item["threshold"]))
            entry = entry_cache[key]
            add = add_cache[key]
            entry_columns.append(entry)
            add_columns.append(add)
            config = dict(item["dca"])
            config["name"] = item["name"]
            configs.append(config)
            signal_counts[item["name"]] += int(np.count_nonzero(entry[int(n * 0.20):dev_end]))

        batch = base.simulate_symbol_batch(
            symbol, market, np.column_stack(entry_columns), configs, 0, dev_end,
            add_signal=np.column_stack(add_columns), strict_pending_add=True,
        )
        for item in specs:
            name = item["name"]
            trades_by_name[name].extend(prior.annotate(batch[name], n, name))
        if count % 25 == 0 or count == len(symbols):
            print(f"v3 development {count}/{len(symbols)}", flush=True)

    rows: list[dict[str, Any]] = []
    first_market = base.load_market(symbols[0], EXEC_TF)
    total_days = len(symbols) * day_count(first_market, int(len(first_market["close"]) * 0.20), int(len(first_market["close"]) * 0.50))
    # Every symbol has the same one-month 5m length in this dataset; the
    # explicit denominator makes the requested 100-coin/day rate transparent.
    for item in specs:
        trades = trades_by_name[item["name"]]
        fold1 = base.summarize_trades(trades, 0.20, 0.375)
        fold2 = base.summarize_trades(trades, 0.375, 0.50)
        min_wr = min(fold1["win_rate_pct"], fold2["win_rate_pct"])
        min_net = min(fold1["net_pnl_usdt"], fold2["net_pnl_usdt"])
        max_dd = max(fold1["max_drawdown_usdt"], fold2["max_drawdown_usdt"])
        rate = 100.0 * signal_counts[item["name"]] / max(total_days, 1e-12)
        row: dict[str, Any] = {
            "candidate": item["name"], "gate": item["gate"]["name"],
            "entry_threshold": item["threshold"], "add_threshold": item["add_threshold"],
            **{f"dca_{key}": value for key, value in item["dca"].items()},
            "mean_win_rate_pct": (fold1["win_rate_pct"] + fold2["win_rate_pct"]) / 2.0,
            "min_win_rate_pct": min_wr,
            "mean_net_pnl_usdt": (fold1["net_pnl_usdt"] + fold2["net_pnl_usdt"]) / 2.0,
            "min_net_pnl_usdt": min_net,
            "max_drawdown_usdt": max_dd,
            "mean_trades": (fold1["trades"] + fold2["trades"]) / 2.0,
            "mean_adds": (fold1["avg_adds"] + fold2["avg_adds"]) / 2.0,
            "max_adds_observed": max(fold1["max_adds"], fold2["max_adds"]),
            "min_level_accuracy_pct": min(fold1["level_signal_accuracy_pct"], fold2["level_signal_accuracy_pct"]),
            "signal_rate_per_100_per_day": rate,
            "frequency_ok": min(fold1["trades"], fold2["trades"]) >= MIN_TRADES_PER_FOLD,
            "signal_ok": rate >= MIN_SIGNAL_RATE_PER_100_PER_DAY,
            "accuracy_ok": min_wr >= 70.0,
            "positive_ok": min_net > 0.0,
        }
        row["robust_score"] = float(min_net - 0.25 * max_dd + 0.02 * (min_wr - 70.0))
        rows.append(row)
    table = pd.DataFrame(rows)
    feasible = table[table.frequency_ok & table.signal_ok & table.accuracy_ok & table.positive_ok]
    if feasible.empty:
        feasible = table[table.frequency_ok & table.signal_ok & table.positive_ok]
    if feasible.empty:
        feasible = table[table.frequency_ok & table.signal_ok]
    if feasible.empty:
        feasible = table
    selected_row = feasible.sort_values(["robust_score", "min_net_pnl_usdt", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0]
    selected = next(item for item in specs if item["name"] == str(selected_row["candidate"]))
    table["selected_for_forward"] = table["candidate"] == selected["name"]
    table.to_csv(OUT / "development_candidates.csv", index=False)
    (OUT / "selection.json").write_text(json.dumps({"selected": selected, "candidate_count": len(specs), "feasible_count": int(len(table[table.frequency_ok & table.signal_ok & table.accuracy_ok & table.positive_ok]))}, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return table, selected


def run_forward(symbols: list[str], model: Any, selected: dict[str, Any]) -> dict[str, Any]:
    trades: list[dict[str, Any]] = []
    signal_count = 0
    signal_correct = 0
    for count, symbol_name in enumerate(symbols, start=1):
        market = base.load_market(symbol_name, EXEC_TF)
        n = len(market["close"])
        start = int(n * DEVELOPMENT_FRACTION)
        entry = signal(market, model, float(selected["threshold"]), selected["gate"])
        add = signal(market, model, float(selected["add_threshold"]), selected["gate"])
        stats = base.signal_stats(entry, market["close"], start, n, base.horizon_bars(EXEC_TF))
        signal_count += int(stats["signals"])
        signal_correct += int(stats["correct"])
        dca = dict(selected["dca"])
        batch = base.simulate_symbol_batch(symbol_name, market, entry, [dca], start, n, add_signal=add, strict_pending_add=True)
        trades.extend(prior.annotate(batch[dca["name"]], n, selected["name"]))
        if count % 25 == 0 or count == len(symbols):
            print(f"v3 forward {count}/{len(symbols)}", flush=True)
    summary = base.summarize_trades(trades, 0.50, 1.0)
    total_forward_days = len(symbols) * 15.0
    summary["raw_signal_count"] = int(signal_count)
    summary["raw_signal_accuracy_pct"] = 100.0 * signal_correct / max(signal_count, 1)
    summary["signal_rate_per_100_per_day"] = 100.0 * signal_count / max(total_forward_days, 1e-12)
    return summary, trades


def main() -> None:
    global OUT, MODEL_SOURCE
    parser = argparse.ArgumentParser(description="Run the v3 path-outcome test")
    parser.add_argument("--limit", type=int, default=0, help="deterministic evenly-spaced symbol count; 0 means all")
    parser.add_argument("--out", type=Path, default=ROOT / "results_path_outcome_v3", help="result folder")
    parser.add_argument("--model-source", type=Path, default=None, help="reuse an existing compatible path_models.pkl")
    args = parser.parse_args()
    OUT = resolve_cli_path(args.out)
    assert OUT is not None
    OUT.mkdir(parents=True, exist_ok=True)
    MODEL_SOURCE = resolve_cli_path(args.model_source)
    symbols = base.common_symbols()
    if args.limit > 0 and args.limit < len(symbols):
        positions = np.linspace(0, len(symbols) - 1, args.limit, dtype=int)
        symbols = [symbols[int(position)] for position in positions]
        print(f"using deterministic representative subset={len(symbols)}", flush=True)
    print(f"common_symbols={len(symbols)} data={base.DATA_ROOT}", flush=True)
    model = fit_model(symbols)
    selection_file = OUT / "selection.json"
    candidates_file = OUT / "development_candidates.csv"
    if selection_file.exists() and candidates_file.exists():
        selection_data = json.loads(selection_file.read_text(encoding="utf-8"))
        selected = selection_data["selected"]
        table = pd.read_csv(candidates_file)
        print("reused completed v3 development selection", flush=True)
    else:
        table, selected = evaluate_development(symbols, model)
    print("v3 selected development", selected, flush=True)
    forward, trades = run_forward(symbols, model, selected)
    pd.DataFrame(trades).to_csv(OUT / "forward_trades.csv", index=False)
    (OUT / "forward_summary.json").write_text(json.dumps(forward, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    selected_row = table[table.selected_for_forward].iloc[0]
    report = {
        "protocol": "first20_train; two development folds 20-37.5 and 37.5-50; frozen forward 50-100",
        "selected": selected,
        "development_selected_row": {key: (None if pd.isna(value) else value) for key, value in selected_row.to_dict().items()},
        "forward": forward,
        "target_met": bool(selected_row.accuracy_ok and selected_row.positive_ok and selected_row.signal_ok and forward["win_rate_pct"] >= 70.0 and forward["net_pnl_usdt"] > 0.0),
        "real_orders_allowed": False,
    }
    (OUT / "V3_REPORT.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str), flush=True)


if __name__ == "__main__":
    main()
