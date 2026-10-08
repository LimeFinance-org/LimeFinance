#!/usr/bin/env python3
"""Strict timestamp-level test of pooled versus separate-side rankers.

This closes two protocol holes in the older ``compare_variants.py`` result:

* training rows are purged by the selected label horizon;
* candidates are selected as they arrive at each timestamp, rather than
  ranking a complete future UTC day.

The model and feature set are intentionally kept fixed so this experiment
tests the hypothesis (separate long/short heads), not another broad sweep.
"""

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


RESULTS = HERE / "results_strict_variant_timestamp"
EVENTS_PATH = ROOT / "strategy_ranked_research" / "results" / "candidate_events.csv"
LABELS_PATH = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
AUDIT_PATH = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
STEP_MS = 180_000
TOP_KS = (1, 2, 3, 4, 6, 8, 12)
# The pooled model was already covered by the existing causal timestamp
# experiments.  This run focuses on the previously promising separate-side
# hypothesis so an interrupted run does not needlessly recompute the pooled
# branch.
VARIANTS = ("separate_side",)


def main() -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    audit = json.loads(AUDIT_PATH.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(EVENTS_PATH))
    cache = np.load(LABELS_PATH)
    labels, exits = cache["labels"], cache["exits"]
    if len(events) != labels.shape[0]:
        raise ValueError("event and label rows are not aligned")
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    configs = [(risk, hold) for risk in rr.RISKS for hold in rr.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]

    rows: list[dict[str, object]] = []
    for variant in VARIANTS:
        for config_index, (risk, hold) in enumerate(configs):
            purge_ms = (hold + 1) * STEP_MS
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge_ms
                train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)].copy()
                if len(train) < 100:
                    continue
                y = (labels[train.index, config_index] > 0).astype(np.int8)
                scores = predict_variant(variant, train, events, y, features)
                for top_k in TOP_KS:
                    metric = select_timestamp(
                        events,
                        scores,
                        labels[:, config_index],
                        exits[:, config_index],
                        train_end,
                        val_end,
                        top_k,
                        max_per_day=rr.TOP_PER_DAY,
                    )
                    rows.append(
                        {
                            "variant": variant,
                            "config_index": config_index,
                            "risk_pct": risk * 100,
                            "hold_3m_bars": hold,
                            "top_k_per_timestamp": top_k,
                            "purge_hours": purge_ms / 3_600_000,
                            "train_rows": len(train),
                            "fold": fold_index,
                            **metric,
                        }
                    )
                print(f"finished {variant} config={config_index} fold={fold_index}", flush=True)

    detail = pd.DataFrame(rows)
    detail.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = (
        detail.groupby(
            ["variant", "config_index", "risk_pct", "hold_3m_bars", "top_k_per_timestamp"],
            as_index=False,
        )
        .agg(
            fold_count=("fold", "count"),
            mean_win_rate_pct=("win_rate_pct", "mean"),
            min_win_rate_pct=("win_rate_pct", "min"),
            mean_net_sum_pct=("net_sum_pct", "mean"),
            min_net_sum_pct=("net_sum_pct", "min"),
            mean_signals_per_day=("signals_per_day", "mean"),
            min_signals_per_day=("signals_min_day", "min"),
        )
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    eligible = summary[summary.eligible_frequency]
    pool = eligible if not eligible.empty else summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index", "top_k_per_timestamp"],
        ascending=[False, False, False, True, True],
        kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (
        (summary.variant == selected.variant)
        & (summary.config_index == selected.config_index)
        & (summary.top_k_per_timestamp == selected.top_k_per_timestamp)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)

    selected_variant = str(selected.variant)
    selected_config = int(selected.config_index)
    selected_top_k = int(selected.top_k_per_timestamp)
    _, selected_hold = configs[selected_config]
    purge_ms = (selected_hold + 1) * STEP_MS
    cutoff = dev_end - purge_ms
    train = events[(events.signal_time >= start_ms) & (events.signal_time < cutoff)].copy()
    y = (labels[train.index, selected_config] > 0).astype(np.int8)
    scores = predict_variant(selected_variant, train, events, y, features)
    oos = select_timestamp(
        events,
        scores,
        labels[:, selected_config],
        exits[:, selected_config],
        dev_end,
        study_end,
        selected_top_k,
        max_per_day=rr.TOP_PER_DAY,
    )
    output = {
        "status": "PASS",
        "selected_variant": selected_variant,
        "selected_config_index": selected_config,
        "risk_pct": configs[selected_config][0] * 100,
        "hold_3m_bars": selected_hold,
        "top_k_per_timestamp": selected_top_k,
        "purge_hours": purge_ms / 3_600_000,
        "selection_rule": "three purged chronological development folds; current-timestamp ranking; highest minimum net among frequency-qualified rows",
        "development_selected": selected.to_dict(),
        "frozen_oos": oos,
        "target_met": bool(
            oos.get("signals_min_day", 0) >= rr.TOP_PER_DAY
            and oos.get("win_rate_pct", 0.0) >= 70.0
            and oos.get("net_sum_pct", 0.0) >= 100.0
        ),
        "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(
        json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8"
    )
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
