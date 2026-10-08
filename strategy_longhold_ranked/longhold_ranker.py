#!/usr/bin/env python3
"""Strict long-horizon 3m ranked experiment with unchanged 1:1 brackets."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_ranker import predict


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
EVENTS_PATH = ROOT / "strategy_ranked_mtf" / "results_micro" / "micro_candidate_events.csv"
DATA = ROOT / "kline_rolling_round5_day1"
RISKS = (0.05, 0.10, 0.15)
HOLDS = (720, 1440, 2880)  # 36h, 72h, 144h in 3m bars
FEATURES = [
    "trend_alignment", "ema_stack", "price_ema34", "price_ema60", "price_ema80",
    "ema34_60", "ema60_80", "ema80_200", "slope34", "slope80", "slope200",
    "rsi_side", "atr_pct", "volume_ratio", "body_side", "close_location_side",
    "pullback", "cross", "false_break", "rsi_reclaim", "range_extreme",
    "trend5_alignment", "trend5_stack", "trend5_slope34", "trend5_slope80",
    "trend5_atr_pct", "trend_agreement", "trend_disagreement",
    "hour_sin", "hour_cos", "weekday",
    "ret1_side", "ret3_side", "ret6_side", "ret12_side", "ret20_side", "ret40_side", "ret80_side",
    "ema9_side", "ema21_side", "slope9_side", "slope21_side", "rsi7_side", "rsi28_side",
    "atr7_ratio", "atr28_ratio", "range12_side", "range48_side", "volume5_ratio", "volume60_ratio",
    "body_abs", "wick_imbalance", "high_break12_side", "low_break12_side",
    "trend15_return4_side", "trend15_rsi14_side", "trend15_atr_pct", "trend15_price_ema34_side",
    "trend15_slope34_side", "trend15_slope80_side",
    "micro_ret1_side", "micro_ret3_side", "micro_ret5_side", "micro_ret15_side", "micro_ret30_side", "micro_ret60_side",
    "micro_consistency_side", "micro_last_body_side", "micro_close_location_side", "micro_range_pct",
    "micro_path_efficiency", "micro_vol_last_ratio", "micro_vol_accel", "micro_rv5", "micro_rv15", "micro_wick_imbalance_side",
]


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    events = pd.read_csv(EVENTS_PATH)
    cached_path = RESULTS / "longhold_labels.npz"
    if cached_path.exists():
        cached = np.load(cached_path)
        labels, exits = cached["labels"], cached["exits"]
    else:
        base.DATA = DATA
        raw_events, data = base.build_dataset(symbols, start_ms, oos_end)
        if len(raw_events) != len(events) or not raw_events[["symbol", "signal_time", "idx"]].reset_index(drop=True).equals(events[["symbol", "signal_time", "idx"]].reset_index(drop=True)):
            raise RuntimeError("micro candidate order does not match base 3m event order")
        old_risks, old_holds = base.RISKS, base.HOLDS
        try:
            base.RISKS, base.HOLDS = RISKS, HOLDS
            _, labels, exits = base.label_all(events, data)
        finally:
            base.RISKS, base.HOLDS = old_risks, old_holds
        np.savez_compressed(cached_path, labels=labels, exits=exits)
    configs = [(risk, hold) for risk in RISKS for hold in HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for config_index, (risk, hold) in enumerate(configs):
        purge = (hold + 1) * 180_000
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge
            train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)]
            scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), FEATURES)
            metric = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "purge_hours": purge / 3_600_000, "fold": fold_index, **metric})
        print(f"finished config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "longhold_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index"], ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "longhold_development_summary.csv", index=False)
    config_index = int(selected.config_index)
    hold = configs[config_index][1]
    cutoff = dev_end - (hold + 1) * 180_000
    train = events[(events.signal_time >= start_ms) & (events.signal_time < cutoff)]
    scores = predict(train, events, (labels[train.index, config_index] > 0).astype(int), FEATURES)
    old_oos = base.select_and_measure(events, scores, labels[:, config_index], exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_config_index": config_index, "candidate_events": len(events),
        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": configs[config_index][1],
        "purge_hours": (configs[config_index][1] + 1) * 180_000 / 3_600_000, "feature_count": len(FEATURES),
        "selection_rule": "three purged development folds only", "development_selected": selected.to_dict(),
        "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "longhold_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
