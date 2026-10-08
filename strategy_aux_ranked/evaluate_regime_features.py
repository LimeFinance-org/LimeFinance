#!/usr/bin/env python3
"""Test public regime measures as ranking features, not hard gates."""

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


OUT = HERE / "results_regime_filters"
EVENTS = OUT / "events_with_filters.csv"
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
    labels_all = np.load(LABELS)
    original = events.original_event_row.to_numpy(np.int64)
    labels = labels_all["labels"][original]
    exits = labels_all["exits"][original]
    base_features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    regime_features = [
        "tlb3_direction", "tlb3_reversal", "chop14", "er20", "adx14", "plus_di14",
        "minus_di14", "atr_pct15", "active15",
    ]
    feature_sets = {
        "base_separate_side": base_features,
        "regime_augmented_separate_side": base_features + regime_features,
    }
    configs = [(risk, hold) for risk in rr.RISKS for hold in rr.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for model_name, features in feature_sets.items():
        for config_index in CONFIGS:
            risk, hold = configs[config_index]
            purge_ms = (hold + 1) * STEP_MS
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge_ms
                train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)].copy()
                y = (labels[train.index, config_index] > 0).astype(np.int8)
                scores = predict_variant("separate_side", train, events, y, features)
                for top_k in TOP_KS:
                    metric = select_timestamp(
                        events, scores, labels[:, config_index], exits[:, config_index],
                        train_end, val_end, top_k, max_per_day=rr.TOP_PER_DAY,
                    )
                    rows.append({
                        "model": model_name, "config_index": config_index, "risk_pct": risk * 100,
                        "hold_3m_bars": hold, "top_k_per_timestamp": top_k, "fold": fold_index,
                        "purge_hours": purge_ms / 3_600_000, **metric,
                    })
                print(f"finished {model_name} config={config_index} fold={fold_index}", flush=True)
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "regime_feature_development_folds.csv", index=False)
    summary = detail.groupby(["model", "config_index", "risk_pct", "hold_3m_bars", "top_k_per_timestamp"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    summary.to_csv(OUT / "regime_feature_development_summary.csv", index=False)
    eligible = summary[summary.eligible_frequency]
    selected = (eligible if not eligible.empty else summary).sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "model", "config_index", "top_k_per_timestamp"],
        ascending=[False, False, False, True, True, True], kind="stable",
    ).iloc[0]
    selected_model = str(selected["model"])
    selected_config = int(selected["config_index"])
    selected_top_k = int(selected["top_k_per_timestamp"])
    hold = configs[selected_config][1]
    purge_ms = (hold + 1) * STEP_MS
    features = feature_sets[selected_model]
    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - purge_ms)].copy()
    y = (labels[train.index, selected_config] > 0).astype(np.int8)
    scores = predict_variant("separate_side", train, events, y, features)
    oos = select_timestamp(
        events, scores, labels[:, selected_config], exits[:, selected_config], dev_end, study_end,
        selected_top_k, max_per_day=rr.TOP_PER_DAY,
    )
    # A fixed apples-to-apples OOS comparison for config 7/top-k 2, the prior
    # strict selection, is useful even if another development cell is chosen.
    comparison: list[dict[str, object]] = []
    for model_name, fs in feature_sets.items():
        cidx, tk = 7, 2
        ph = (configs[cidx][1] + 1) * STEP_MS
        tr = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - ph)].copy()
        yy = (labels[tr.index, cidx] > 0).astype(np.int8)
        sc = predict_variant("separate_side", tr, events, yy, fs)
        comparison.append({"model": model_name, "config_index": cidx, "top_k_per_timestamp": tk, **select_timestamp(events, sc, labels[:, cidx], exits[:, cidx], dev_end, study_end, tk, max_per_day=rr.TOP_PER_DAY)})
    pd.DataFrame(comparison).to_csv(OUT / "regime_feature_frozen_oos_comparison.csv", index=False)
    output = {
        "status": "PASS", "selected_model": selected_model, "selected_config_index": selected_config,
        "risk_pct": configs[selected_config][0] * 100, "hold_3m_bars": hold,
        "top_k_per_timestamp": selected_top_k, "development_selected": selected.to_dict(),
        "frozen_oos": oos, "target_met": bool(oos.get("signals_min_day", 0) >= 50 and oos.get("win_rate_pct", 0.0) >= 70 and oos.get("net_sum_pct", 0.0) >= 100),
        "real_orders_allowed": False,
    }
    (OUT / "regime_feature_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
