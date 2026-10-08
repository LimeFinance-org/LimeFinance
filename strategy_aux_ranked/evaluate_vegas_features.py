#!/usr/bin/env python3
"""Compare the fixed Vegas Tunnel feature augmentation under strict OOS."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "strategy_ranked_research"))
sys.path.insert(0, str(HERE))
import ranked_research as rr  # noqa: E402
from compare_variants import add_time_features, predict_variant  # noqa: E402
from timestamp_rank_causal import select_timestamp  # noqa: E402


OUT = HERE / "results_vegas"
EVENTS = OUT / "events_with_vegas.csv"
LABELS = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
STEP_MS = 180_000
CONFIGS = (6, 7, 9, 10, 12, 13, 14)
TOP_KS = (1, 2, 3, 4, 6)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(EVENTS))
    cache = np.load(LABELS)
    original = events.original_event_row.to_numpy(np.int64)
    labels = cache["labels"][original]
    exits = cache["exits"][original]
    base = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    vegas = [
        "vegas15_state", "vegas15_break", "vegas15_width_pct", "vegas15_price_pos",
        "vegas15_ema12_gap", "vegas15_ema144_gap", "vegas15_ema169_gap", "vegas15_slope144",
        "vegas1h_state", "vegas1h_break", "vegas1h_width_pct", "vegas1h_price_pos",
        "vegas1h_ema12_gap", "vegas1h_ema144_gap", "vegas1h_ema169_gap", "vegas1h_slope144",
        "vegas_agreement_state",
    ]
    feature_sets = {"base_separate_side": base, "vegas_augmented_separate_side": base + vegas}
    configs = [(risk, hold) for risk in rr.RISKS for hold in rr.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for model_name, features in feature_sets.items():
        for cidx in CONFIGS:
            risk, hold = configs[cidx]
            purge_ms = (hold + 1) * STEP_MS
            for fold, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge_ms
                train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)].copy()
                y = (labels[train.index, cidx] > 0).astype(np.int8)
                scores = predict_variant("separate_side", train, events, y, features)
                for top_k in TOP_KS:
                    metric = select_timestamp(events, scores, labels[:, cidx], exits[:, cidx], train_end, val_end, top_k, max_per_day=rr.TOP_PER_DAY)
                    rows.append({"model": model_name, "config_index": cidx, "risk_pct": risk * 100, "hold_3m_bars": hold, "top_k_per_timestamp": top_k, "fold": fold, **metric})
                print(f"finished {model_name} config={cidx} fold={fold}", flush=True)
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "feature_development_folds.csv", index=False)
    summary = detail.groupby(["model", "config_index", "risk_pct", "hold_3m_bars", "top_k_per_timestamp"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    summary.to_csv(OUT / "feature_development_summary.csv", index=False)
    eligible = summary[summary.eligible_frequency]
    selected = (eligible if not eligible.empty else summary).sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "model", "config_index", "top_k_per_timestamp"],
        ascending=[False, False, False, True, True, True], kind="stable",
    ).iloc[0]
    selected_model = str(selected["model"])
    selected_config = int(selected["config_index"])
    selected_top_k = int(selected["top_k_per_timestamp"])
    purge_ms = (configs[selected_config][1] + 1) * STEP_MS
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - purge_ms)].copy()
    y = (labels[train.index, selected_config] > 0).astype(np.int8)
    scores = predict_variant("separate_side", train, events, y, feature_sets[selected_model])
    oos = select_timestamp(events, scores, labels[:, selected_config], exits[:, selected_config], dev_end, study_end, selected_top_k, max_per_day=rr.TOP_PER_DAY)
    compare: list[dict[str, object]] = []
    for model_name, features in feature_sets.items():
        cidx, tk = 7, 2
        ph = (configs[cidx][1] + 1) * STEP_MS
        tr = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - ph)].copy()
        yy = (labels[tr.index, cidx] > 0).astype(np.int8)
        sc = predict_variant("separate_side", tr, events, yy, features)
        compare.append({"model": model_name, "config_index": cidx, "top_k_per_timestamp": tk, **select_timestamp(events, sc, labels[:, cidx], exits[:, cidx], dev_end, study_end, tk, max_per_day=rr.TOP_PER_DAY)})
    pd.DataFrame(compare).to_csv(OUT / "frozen_oos_comparison.csv", index=False)
    result = {"status": "PASS", "selected_model": selected_model, "selected_config_index": selected_config, "risk_pct": configs[selected_config][0] * 100, "hold_3m_bars": configs[selected_config][1], "top_k_per_timestamp": selected_top_k, "development_selected": selected.to_dict(), "frozen_oos": oos, "target_met": bool(oos.get("signals_min_day", 0) >= 50 and oos.get("win_rate_pct", 0.0) >= 70 and oos.get("net_sum_pct", 0.0) >= 100), "real_orders_allowed": False}
    (OUT / "feature_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
