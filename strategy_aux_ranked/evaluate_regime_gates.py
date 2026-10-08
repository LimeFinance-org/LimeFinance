#!/usr/bin/env python3
"""Evaluate public regime/noise filters as causal hard gates.

The ranker is fixed to the previously selected strict separate-side model
hypothesis (5% risk, 60 x 3m hold).  Each gate is evaluated at arrival time,
with next-open labels, no same-symbol overlap, and a daily cap.  The gate is
not allowed to retrain on its own future-window labels.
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


AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EVENTS = HERE / "results_regime_filters" / "events_with_filters.csv"
LABELS = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
OUT = HERE / "results_regime_filters"
STEP_MS = 180_000
CONFIG_INDEX = 7  # 5% target/stop, 60 x 3m bars; fixed before this gate test.
TOP_KS = (1, 2, 3, 4, 6, 8)
FILTERS = (
    "pass_all", "pass_tlb3", "pass_chop14", "pass_er20", "pass_adx14", "pass_active15",
    "pass_tlb_chop", "pass_tlb_er", "pass_tlb_chop_er", "pass_tlb_chop_er_adx",
    "pass_tlb_chop_er_active",
)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(EVENTS))
    events["pass_all"] = True
    all_cache = np.load(LABELS)
    all_labels, all_exits = all_cache["labels"], all_cache["exits"]
    original = events.original_event_row.to_numpy(np.int64)
    labels = all_labels[original]
    exits = all_exits[original]
    features = rr.FEATURES + ["hour_sin", "hour_cos", "weekday"]
    hold = rr.HOLDS[CONFIG_INDEX % len(rr.HOLDS)]
    purge_ms = (hold + 1) * STEP_MS
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]

    rows: list[dict[str, object]] = []
    frozen_models: list[tuple[pd.DataFrame, np.ndarray]] = []
    for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
        cutoff = train_end - purge_ms
        train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)].copy()
        y = (labels[train.index, CONFIG_INDEX] > 0).astype(np.int8)
        scores = predict_variant("separate_side", train, events, y, features)
        for filter_name in FILTERS:
            eligible = events[events[filter_name].astype(bool)]
            for top_k in TOP_KS:
                metric = select_timestamp(
                    eligible,
                    scores,
                    labels[:, CONFIG_INDEX],
                    exits[:, CONFIG_INDEX],
                    train_end,
                    val_end,
                    top_k,
                    max_per_day=rr.TOP_PER_DAY,
                )
                rows.append(
                    {
                        "split": "development",
                        "fold": fold_index,
                        "filter": filter_name,
                        "config_index": CONFIG_INDEX,
                        "top_k_per_timestamp": top_k,
                        "purge_hours": purge_ms / 3_600_000,
                        **metric,
                    }
                )
        print(f"finished development fold {fold_index}", flush=True)

    detail = pd.DataFrame(rows)
    summary = detail.groupby(["filter", "config_index", "top_k_per_timestamp"], as_index=False).agg(
        fold_count=("fold", "count"),
        mean_win_rate_pct=("win_rate_pct", "mean"),
        min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"),
        min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"),
        min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= rr.TOP_PER_DAY
    pool = summary[summary.eligible_frequency]
    if pool.empty:
        pool = summary
    selected = pool.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "filter", "top_k_per_timestamp"],
        ascending=[False, False, False, True, True],
        kind="stable",
    ).iloc[0]
    selected_filter = str(selected["filter"])
    selected_top_k = int(selected["top_k_per_timestamp"])
    summary["selected_for_oos"] = (
        (summary["filter"] == selected_filter)
        & (summary["top_k_per_timestamp"] == selected_top_k)
    )
    detail.to_csv(OUT / "gate_development_folds.csv", index=False)
    summary.to_csv(OUT / "gate_development_summary.csv", index=False)

    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - purge_ms)].copy()
    y = (labels[train.index, CONFIG_INDEX] > 0).astype(np.int8)
    scores = predict_variant("separate_side", train, events, y, features)
    eligible = events[events[selected_filter].astype(bool)]
    oos = select_timestamp(
        eligible,
        scores,
        labels[:, CONFIG_INDEX],
        exits[:, CONFIG_INDEX],
        dev_end,
        study_end,
        selected_top_k,
        max_per_day=rr.TOP_PER_DAY,
    )
    output = {
        "status": "PASS",
        "config_index": CONFIG_INDEX,
        "risk_pct": rr.RISKS[CONFIG_INDEX // len(rr.HOLDS)] * 100,
        "hold_3m_bars": hold,
        "selected_filter": selected_filter,
        "top_k_per_timestamp": selected_top_k,
        "selection_rule": "three purged chronological development folds; current-timestamp ranking; highest minimum net among frequency-qualified gates",
        "development_selected": selected.to_dict(),
        "frozen_oos": oos,
        "target_met": bool(
            oos.get("signals_min_day", 0) >= rr.TOP_PER_DAY
            and oos.get("win_rate_pct", 0.0) >= 70.0
            and oos.get("net_sum_pct", 0.0) >= 100.0
        ),
        "real_orders_allowed": False,
    }
    (OUT / "gate_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
