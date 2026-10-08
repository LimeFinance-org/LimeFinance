#!/usr/bin/env python3
"""Development-only top-of-list ranking model comparison on auxiliary-rich data."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base

from aux_rich_ranker import FEATURES, load_events


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_variants"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
CONFIGS_TO_TEST = (6, 9, 11, 12)

PARAMS = {
    "top_lambdarank": dict(
        objective="lambdarank", n_estimators=400, learning_rate=0.03,
        num_leaves=31, max_depth=6, min_child_samples=500,
        reg_alpha=0.5, reg_lambda=5.0, lambdarank_truncation_level=50,
    ),
    "xendcg": dict(
        objective="rank_xendcg", n_estimators=400, learning_rate=0.03,
        num_leaves=31, max_depth=6, min_child_samples=500,
        reg_alpha=0.5, reg_lambda=5.0,
    ),
    "deeper_regularized": dict(
        objective="lambdarank", n_estimators=350, learning_rate=0.025,
        num_leaves=63, max_depth=7, min_child_samples=1000,
        reg_alpha=1.0, reg_lambda=10.0, lambdarank_truncation_level=100,
    ),
}


def fit(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, variant: str) -> np.ndarray:
    if len(train) < 100 or len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    work = train.copy()
    work["_label"] = y
    work["_group"] = pd.to_datetime(work.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d-%H")
    work = work.sort_values(["_group", "signal_time", "symbol"], kind="stable")
    groups = work.groupby("_group", sort=False).size().to_numpy(dtype=np.int32)
    params = PARAMS[variant]
    model = lgb.LGBMRanker(
        metric="ndcg", label_gain=[0, 1], **params,
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(work[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0), work["_label"].to_numpy(dtype=np.int8), group=groups)
    return model.predict(score[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0))


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray, variant: str) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = fit(train[train_mask], score[score_mask], y[train_mask], variant)
    return output


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    aux_events = load_events()
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    eval_events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = cache["labels"], cache["exits"]
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for variant in PARAMS:
        for config_index in CONFIGS_TO_TEST:
            risk, hold = configs[config_index]
            purge = (hold + 1) * 180_000
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge
                aux_train = aux_events[(aux_events.signal_time >= train_start) & (aux_events.signal_time < cutoff)]
                eval_train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)]
                train = pd.concat([aux_train, eval_train], ignore_index=True)
                y = np.concatenate([aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0, eval_labels[eval_train.index, config_index] > 0]).astype(np.int8)
                scores = predict(train, eval_events, y, variant)
                metric = base.select_and_measure(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], train_end, val_end)
                rows.append({"variant": variant, "config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "fold": fold_index, **metric})
            print(f"finished {variant} config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "variant_development_folds.csv", index=False)
    summary = frame.groupby(["variant", "config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "variant", "config_index"], ascending=[False, False, False, True, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.variant == selected.variant) & (summary.config_index == int(selected.config_index))
    summary.to_csv(RESULTS / "variant_development_summary.csv", index=False)
    variant = str(selected.variant)
    config_index = int(selected.config_index)
    hold = configs[config_index][1]
    cutoff = dev_end - (hold + 1) * 180_000
    aux_train = aux_events[(aux_events.signal_time >= start_ms) & (aux_events.signal_time < cutoff)]
    eval_train = eval_events[(eval_events.signal_time >= start_ms) & (eval_events.signal_time < cutoff)]
    train = pd.concat([aux_train, eval_train], ignore_index=True)
    y = np.concatenate([aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0, eval_labels[eval_train.index, config_index] > 0]).astype(np.int8)
    scores = predict(train, eval_events, y, variant)
    old_oos = base.select_and_measure(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "selected_variant": variant, "selected_config_index": config_index,
        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": hold,
        "selection_rule": "three purged development folds only", "development_selected": selected.to_dict(),
        "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "variant_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
