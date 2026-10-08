#!/usr/bin/env python3
"""Purged cross-universe ranker with causal 1m/3m/5m/15m features."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from compare_variants import add_time_features

MTF_ROOT = Path(__file__).resolve().parent.parent / "strategy_ranked_mtf"
sys.path.insert(0, str(MTF_ROOT))
from micro_features import MICRO_FEATURES, augment as add_micro
from mtf_ranker import FEATURES as MTF_FEATURES, augment as add_mtf
from rich_features import RICH_FEATURES, augment as add_rich


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_rich"
RESULTS.mkdir(parents=True, exist_ok=True)
KLINE = ROOT / "kline_1mos"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
FEATURES = MTF_FEATURES + RICH_FEATURES + MICRO_FEATURES
CONFIGS_TO_TEST = (1, 6, 9, 11, 12, 14)
STEP = 180_000


def fit_ranker(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    if len(train) < 100 or len(np.unique(y)) < 2:
        return np.full(len(score), float(y.mean()) if len(y) else 0.0)
    work = train.copy()
    work["_label"] = y
    work["_group"] = pd.to_datetime(work.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d-%H")
    work = work.sort_values(["_group", "signal_time", "symbol"], kind="stable")
    groups = work.groupby("_group", sort=False).size().to_numpy(dtype=np.int32)
    model = lgb.LGBMRanker(
        objective="lambdarank", metric="ndcg", label_gain=[0, 1],
        n_estimators=250, learning_rate=0.03, num_leaves=15, max_depth=4,
        min_child_samples=500, reg_alpha=0.5, reg_lambda=5.0,
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(work[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0), work["_label"].to_numpy(dtype=np.int8), group=groups)
    return model.predict(score[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0))


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = fit_ranker(train[train_mask], score[score_mask], y[train_mask])
    return output


def load_events() -> pd.DataFrame:
    source_path = BASE_RESULTS / "aux_events.csv"
    rich_path = RESULTS / "aux_rich_events.csv"
    if rich_path.exists():
        return pd.read_csv(rich_path)
    source = pd.read_csv(source_path)
    # kline_1mos has a small tail where 3m rows extend beyond the 1m archive.
    # Drop only those rows; keep the original row id so cached labels remain
    # aligned after the causal 1m join.
    source["_aux_original_index"] = np.arange(len(source), dtype=np.int64)
    valid_parts: list[pd.DataFrame] = []
    for symbol, group in source.groupby("symbol", sort=False):
        one_path = KLINE / "1m" / f"{symbol}_1m.csv"
        last_1m = int(pd.read_csv(one_path, usecols=["open_time"]).open_time.max())
        valid_parts.append(group[group.signal_time + 120_000 <= last_1m])
    source = pd.concat(valid_parts, ignore_index=True)
    events = add_mtf(source, KLINE)
    events = add_rich(events, KLINE)
    events = add_micro(events, KLINE)
    events = add_time_features(events)
    events.to_csv(rich_path, index=False)
    return events


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    aux_events = load_events()
    aux_cache = np.load(BASE_RESULTS / "aux_labels.npz")
    aux_labels = aux_cache["labels"]
    eval_events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    eval_cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    eval_labels, eval_exits = eval_cache["labels"], eval_cache["exits"]
    configs = [(base.RISKS[i // len(base.HOLDS)], base.HOLDS[i % len(base.HOLDS)]) for i in range(len(base.RISKS) * len(base.HOLDS))]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for config_index in CONFIGS_TO_TEST:
        risk, hold = configs[config_index]
        purge = (hold + 1) * STEP
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge
            aux_train = aux_events[(aux_events.signal_time >= train_start) & (aux_events.signal_time < cutoff)]
            eval_train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)]
            train = pd.concat([aux_train, eval_train], ignore_index=True)
            y = np.concatenate([aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0, eval_labels[eval_train.index, config_index] > 0]).astype(np.int8)
            scores = predict(train, eval_events, y)
            metric = base.select_and_measure(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "purge_hours": purge / 3_600_000, "train_rows": len(train), "fold": fold_index, **metric})
        print(f"finished config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "aux_rich_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index"], ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "aux_rich_development_summary.csv", index=False)
    config_index = int(selected.config_index)
    risk, hold = configs[config_index]
    cutoff = dev_end - (hold + 1) * STEP
    aux_train = aux_events[(aux_events.signal_time >= start_ms) & (aux_events.signal_time < cutoff)]
    eval_train = eval_events[(eval_events.signal_time >= start_ms) & (eval_events.signal_time < cutoff)]
    train = pd.concat([aux_train, eval_train], ignore_index=True)
    y = np.concatenate([aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0, eval_labels[eval_train.index, config_index] > 0]).astype(np.int8)
    scores = predict(train, eval_events, y)
    old_oos = base.select_and_measure(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "auxiliary_symbols": int(aux_events.symbol.nunique()), "evaluation_symbols": int(eval_events.symbol.nunique()),
        "auxiliary_events": len(aux_events), "selected_config_index": config_index,
        "risk_pct": risk * 100, "hold_3m_bars": hold, "purge_hours": (hold + 1) * STEP / 3_600_000,
        "feature_count": len(FEATURES), "tested_config_indices": list(CONFIGS_TO_TEST),
        "selection_rule": "three purged development folds only", "development_selected": selected.to_dict(),
        "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "aux_rich_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
