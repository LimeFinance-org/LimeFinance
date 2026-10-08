#!/usr/bin/env python3
"""Timestamp-level ranker trained on causal auxiliary plus live-universe rows."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms
from aux_rich_ranker import load_events
from timestamp_rank_causal import select_timestamp


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_timestamp_rank_aux"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
BASE_RESULTS = HERE / "results"
STEP = 180_000
CONFIGS_TO_TEST = (7, 10, 13)
TOP_K_TO_TEST = (2, 3, 4, 6)
VARIANT = "xendcg"


def train_scores(aux_events: pd.DataFrame, aux_labels: np.ndarray, eval_events: pd.DataFrame, eval_labels: np.ndarray, start: int, cutoff: int, config_index: int, score_frame: pd.DataFrame) -> np.ndarray:
    aux_train = aux_events[(aux_events.signal_time >= start) & (aux_events.signal_time < cutoff)]
    eval_train = eval_events[(eval_events.signal_time >= start) & (eval_events.signal_time < cutoff)].copy()
    train = pd.concat([aux_train, eval_train], ignore_index=True)
    y = np.concatenate([
        (aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0).astype(np.int8),
        (eval_labels[eval_train.index, config_index] > 0).astype(np.int8),
    ])
    models = cms.train_models(train, y, VARIANT)
    return cms.score_models(models, score_frame)


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    aux_events = load_events()
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    eval_events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in cms.base.RISKS for hold in cms.base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    for config_index in CONFIGS_TO_TEST:
        risk, hold = configs[config_index]
        purge = (hold + 1) * STEP
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge
            scores = train_scores(aux_events, aux_labels, eval_events, eval_labels, train_start, cutoff, config_index, eval_events)
            for top_k in TOP_K_TO_TEST:
                metric = select_timestamp(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], train_end, val_end, top_k)
                rows.append({
                    "training": "auxiliary_plus_evaluation_100", "config_index": config_index,
                    "risk_pct": risk * 100, "hold_3m_bars": hold, "top_k_per_timestamp": top_k,
                    "fold": fold_index, **metric,
                })
            print(f"finished aux timestamp config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(["training", "config_index", "risk_pct", "hold_3m_bars", "top_k_per_timestamp"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(["min_net_sum_pct", "min_win_rate_pct"], ascending=False, kind="stable").iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (summary.config_index == selected.config_index) & (summary.top_k_per_timestamp == selected.top_k_per_timestamp)
    summary.to_csv(RESULTS / "development_summary.csv", index=False)

    selected_config = int(selected.config_index)
    selected_hold = configs[selected_config][1]
    selected_top_k = int(selected.top_k_per_timestamp)
    oos_scores = train_scores(aux_events, aux_labels, eval_events, eval_labels, start_ms, dev_end - (selected_hold + 1) * STEP, selected_config, eval_events)
    old_oos = select_timestamp(eval_events, oos_scores, eval_labels[:, selected_config], eval_exits[:, selected_config], dev_end, study_end, selected_top_k)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_config_index": selected_config, "risk_pct": float(selected.risk_pct),
        "hold_3m_bars": selected_hold, "top_k_per_timestamp": selected_top_k,
        "selection_rule": "three purged chronological development folds; current-timestamp ranking; auxiliary rows only before each cutoff",
        "development_selected": selected.to_dict(), "old_oos": old_oos,
        "target_met_old_oos": bool(old_oos.get("signals_min_day", 0) >= 50 and old_oos.get("net_sum_pct", 0.0) >= 100.0),
        "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()

