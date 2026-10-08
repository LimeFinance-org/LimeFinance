#!/usr/bin/env python3
"""Causal search over a predeclared, interpretable factor-score family."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
from causal_selection import select_and_measure_causal

import ranked_research as base


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_factor_causal"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EVENTS_PATH = ROOT / "strategy_ranked_mtf" / "results_micro" / "micro_candidate_events.csv"
CACHE = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
STEP = 180_000
CONFIGS_TO_TEST = (2, 5, 8, 11, 14)  # representative 12h brackets: 1/3/5/10/15%
RAW_TO_TEST = (300, 400, 500)

FORMULAS: dict[str, list[tuple[str, float]]] = {
    "momentum": [("ret20_side", 1.0), ("ret80_side", 1.0), ("trend15_return4_side", 0.5), ("micro_ret60_side", 0.5)],
    "fast_momentum": [("ret6_side", 1.0), ("ret20_side", 1.0), ("micro_ret15_side", 0.5), ("micro_ret30_side", 0.5)],
    "trend_stack": [("trend_alignment", 1.0), ("ema_stack", 0.75), ("trend5_alignment", 1.0), ("trend5_stack", 0.75), ("trend15_slope34_side", 0.5)],
    "momentum_trend": [("ret20_side", 1.0), ("ret80_side", 0.75), ("trend_alignment", 0.75), ("trend5_alignment", 0.75), ("trend15_price_ema34_side", 0.5)],
    "breakout": [("high_break12_side", 1.0), ("low_break12_side", 1.0), ("close_location_side", 0.5), ("micro_path_efficiency", 0.25), ("volume5_ratio", 0.25)],
    "mean_reversion": [("rsi_side", -1.0), ("rsi7_side", -1.0), ("rsi28_side", -0.5), ("ret20_side", -0.75), ("trend15_price_ema34_side", -0.5)],
    "pullback_quality": [("pullback", 1.0), ("trend_alignment", 0.75), ("trend5_alignment", 0.75), ("rsi_side", -0.25), ("micro_path_efficiency", 0.5)],
    "composite": [("ret20_side", 0.75), ("ret80_side", 0.75), ("trend_alignment", 0.75), ("trend5_alignment", 0.75), ("ema_stack", 0.5), ("rsi_side", 0.25), ("volume5_ratio", 0.25)],
}


def score(frame: pd.DataFrame, train: pd.DataFrame, formula: list[tuple[str, float]]) -> np.ndarray:
    values = np.zeros(len(frame), dtype=float)
    for name, weight in formula:
        mean = float(train[name].mean())
        std = float(train[name].std())
        if not np.isfinite(std) or std < 1e-9:
            continue
        values += weight * (frame[name].to_numpy(float) - mean) / std
    return values


def threshold(history: pd.DataFrame, scores: np.ndarray, raw_per_day: int) -> float:
    if history.empty:
        return float("inf")
    values = scores[history.index.to_numpy("int64")]
    days = max(1, pd.to_datetime(history.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d").nunique())
    desired = min(len(values), max(1, raw_per_day * days))
    return float(np.partition(values, len(values) - desired)[len(values) - desired])


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    events = pd.read_csv(EVENTS_PATH)
    cache = np.load(CACHE)
    labels, exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    dev_span = dev_end - start
    folds = [
        (start, start + dev_span * 4 // 10, start + dev_span * 5 // 10),
        (start, start + dev_span * 5 // 10, start + dev_span * 6 // 10),
        (start, start + dev_span * 6 // 10, start + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for formula_name, formula in FORMULAS.items():
        for config_index in CONFIGS_TO_TEST:
            risk, hold = configs[config_index]
            purge = (hold + 1) * STEP
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge
                history = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)]
                scores = score(events, history, formula)
                for raw in RAW_TO_TEST:
                    th = threshold(history, scores, raw)
                    eligible = events[scores >= th]
                    metric = select_and_measure_causal(eligible, scores, labels[:, config_index], exits[:, config_index], train_end, val_end, th, max_per_day=50)
                    rows.append({
                        "formula": formula_name, "config_index": config_index, "risk_pct": risk * 100,
                        "hold_3m_bars": hold, "raw_per_day": raw, "threshold": th, "fold": fold_index,
                        **metric,
                    })
        print(f"finished factor formula {formula_name}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["formula", "config_index", "risk_pct", "hold_3m_bars", "raw_per_day"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (
        (summary.formula == selected.formula) & (summary.config_index == selected.config_index) & (summary.raw_per_day == selected.raw_per_day)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_formula": str(selected["formula"]), "selected_config_index": int(selected["config_index"]),
        "risk_pct": float(selected["risk_pct"]), "hold_3m_bars": int(selected["hold_3m_bars"]),
        "selected_raw_per_day": int(selected["raw_per_day"]), "selection_rule": "three purged chronological development folds only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
