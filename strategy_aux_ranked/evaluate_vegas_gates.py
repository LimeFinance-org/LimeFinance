#!/usr/bin/env python3
"""Evaluate fixed Vegas Tunnel gates under the strict timestamp protocol.

This is deliberately separate from the feature-ranking experiment.  The
Vegas rules are fixed public hypotheses; the only selection allowed here is
among the predeclared gates and top-K values on purged development folds.
All fills remain next-3m-open, with the shared cost model and same-symbol
non-overlap scheduler.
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
EVENTS = HERE / "results_vegas" / "events_with_vegas.csv"
LABELS = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
OUT = HERE / "results_vegas"
STEP_MS = 180_000
CONFIG_INDEX = 7  # fixed 5% target/stop, 60 x 3m bars
TOP_KS = (1, 2, 3, 4, 6, 8)
GATES = (
    "pass_all",
    "pass_vegas15",
    "pass_vegas1h",
    "pass_vegas_agreement",
    "pass_vegas_break15",
)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = add_time_features(pd.read_csv(EVENTS))
    events["pass_all"] = True
    cache = np.load(LABELS)
    original = events.original_event_row.to_numpy(np.int64)
    labels = cache["labels"][original]
    exits = cache["exits"][original]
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
    for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
        cutoff = train_end - purge_ms
        train = events[(events.signal_time >= train_start) & (events.signal_time < cutoff)].copy()
        y = (labels[train.index, CONFIG_INDEX] > 0).astype(np.int8)
        scores = predict_variant("separate_side", train, events, y, features)
        for gate in GATES:
            eligible = events[events[gate].astype(bool)]
            for top_k in TOP_KS:
                metric = select_timestamp(
                    eligible, scores, labels[:, CONFIG_INDEX], exits[:, CONFIG_INDEX],
                    train_end, val_end, top_k, max_per_day=rr.TOP_PER_DAY,
                )
                rows.append({
                    "split": "development", "fold": fold_index, "gate": gate,
                    "config_index": CONFIG_INDEX, "top_k_per_timestamp": top_k,
                    "purge_hours": purge_ms / 3_600_000, **metric,
                })
        print(f"finished development fold {fold_index}", flush=True)

    detail = pd.DataFrame(rows)
    summary = detail.groupby(["gate", "config_index", "top_k_per_timestamp"], as_index=False).agg(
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
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "gate", "top_k_per_timestamp"],
        ascending=[False, False, False, True, True], kind="stable",
    ).iloc[0]
    gate = str(selected.gate)
    top_k = int(selected.top_k_per_timestamp)
    summary["selected_for_oos"] = (
        (summary.gate == gate) & (summary.top_k_per_timestamp == top_k)
    )
    detail.to_csv(OUT / "gate_development_folds.csv", index=False)
    summary.to_csv(OUT / "gate_development_summary.csv", index=False)

    train = events[(events.signal_time >= start_ms) & (events.signal_time < dev_end - purge_ms)].copy()
    y = (labels[train.index, CONFIG_INDEX] > 0).astype(np.int8)
    scores = predict_variant("separate_side", train, events, y, features)
    oos = select_timestamp(
        events[events[gate].astype(bool)], scores, labels[:, CONFIG_INDEX], exits[:, CONFIG_INDEX],
        dev_end, study_end, top_k, max_per_day=rr.TOP_PER_DAY,
    )

    # Fixed apples-to-apples comparison for the public Vegas gates and the
    # ungated baseline at the same config/top-K, not selected post hoc.
    compare: list[dict[str, object]] = []
    for name in GATES:
        metric = select_timestamp(
            events[events[name].astype(bool)], scores, labels[:, CONFIG_INDEX], exits[:, CONFIG_INDEX],
            dev_end, study_end, 2, max_per_day=rr.TOP_PER_DAY,
        )
        compare.append({"gate": name, "config_index": CONFIG_INDEX, "top_k_per_timestamp": 2, **metric})
    pd.DataFrame(compare).to_csv(OUT / "gate_frozen_oos_comparison.csv", index=False)
    output = {
        "status": "PASS",
        "config_index": CONFIG_INDEX,
        "risk_pct": rr.RISKS[CONFIG_INDEX // len(rr.HOLDS)] * 100,
        "hold_3m_bars": hold,
        "selected_gate": gate,
        "top_k_per_timestamp": top_k,
        "selection_rule": "three purged chronological development folds; current-timestamp ranking; highest minimum net among frequency-qualified fixed gates",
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
