#!/usr/bin/env python3
"""Cross-universe, purged, causal ranker: train on kline_1mos, score 100 coins."""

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


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
RESULTS.mkdir(parents=True, exist_ok=True)
KLINE = ROOT / "kline_1mos"
EVAL_RESULTS = ROOT / "strategy_ranked_research" / "results"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
FEATURES = base.FEATURES + ["hour_sin", "hour_cos", "weekday"]
STEP = 180_000


def common_symbols() -> list[str]:
    three = {p.name[: -len("_3m.csv")] for p in (KLINE / "3m").glob("*_3m.csv")}
    fifteen = {p.name[: -len("_15m.csv")] for p in (KLINE / "15m").glob("*_15m.csv")}
    return sorted(three & fifteen)


def build_auxiliary(start_ms: int, end_ms: int) -> tuple[pd.DataFrame, dict[str, base.SymbolData]]:
    base.DATA = KLINE
    return base.build_dataset(common_symbols(), start_ms, end_ms)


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
        min_child_samples=300, reg_alpha=0.5, reg_lambda=5.0,
        random_state=20260811, n_jobs=-1, verbosity=-1,
    )
    model.fit(
        work[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0),
        work["_label"].to_numpy(dtype=np.int8), group=groups,
    )
    return model.predict(score[FEATURES].replace([np.inf, -np.inf], np.nan).fillna(0.0))


def predict(train: pd.DataFrame, score: pd.DataFrame, y: np.ndarray) -> np.ndarray:
    output = np.zeros(len(score), dtype=float)
    for side in (-1, 1):
        train_mask = train.side.to_numpy() == side
        score_mask = score.side.to_numpy() == side
        if not score_mask.any():
            continue
        output[score.index[score_mask].to_numpy("int64")] = fit_ranker(
            train[train_mask], score[score_mask], y[train_mask],
        )
    return output


def load_or_build(audit: dict[str, object]) -> tuple[pd.DataFrame, np.ndarray, np.ndarray, pd.DataFrame, np.ndarray, np.ndarray]:
    start_ms = int(audit["study_start_ms"])
    end_ms = int(audit["study_end_exclusive_ms"])
    aux_events_path = RESULTS / "aux_events.csv"
    aux_labels_path = RESULTS / "aux_labels.npz"
    if aux_events_path.exists() and aux_labels_path.exists():
        aux_events = pd.read_csv(aux_events_path)
        aux_cache = np.load(aux_labels_path)
        aux_labels, aux_exits = aux_cache["labels"], aux_cache["exits"]
    else:
        aux_events, aux_data = build_auxiliary(start_ms, end_ms)
        aux_events, aux_labels, aux_exits = base.label_all(aux_events, aux_data)
        aux_events.reset_index(drop=True, inplace=True)
        aux_events = add_time_features(aux_events)
        aux_events.to_csv(aux_events_path, index=False)
        np.savez_compressed(aux_labels_path, labels=aux_labels, exits=aux_exits)
    eval_events = add_time_features(pd.read_csv(EVAL_RESULTS / "candidate_events.csv"))
    eval_cache = np.load(EVAL_RESULTS / "labels_and_exits.npz")
    return aux_events, aux_labels, aux_exits, eval_events, eval_cache["labels"], eval_cache["exits"]


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    oos_end = int(audit["study_end_exclusive_ms"])
    aux_events, aux_labels, _, eval_events, eval_labels, eval_exits = load_or_build(audit)
    configs = [(risk, hold) for risk in base.RISKS for hold in base.HOLDS]
    dev_span = dev_end - start_ms
    folds = [
        (start_ms, start_ms + dev_span * 4 // 10, start_ms + dev_span * 5 // 10),
        (start_ms, start_ms + dev_span * 5 // 10, start_ms + dev_span * 6 // 10),
        (start_ms, start_ms + dev_span * 6 // 10, start_ms + dev_span * 7 // 10),
    ]
    rows: list[dict[str, object]] = []
    base.TOP_PER_DAY = 50
    for config_index, (risk, hold) in enumerate(configs):
        purge_ms = (hold + 1) * STEP
        for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
            cutoff = train_end - purge_ms
            aux_train = aux_events[(aux_events.signal_time >= train_start) & (aux_events.signal_time < cutoff)]
            eval_train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)]
            train = pd.concat([aux_train, eval_train], ignore_index=True)
            y = np.concatenate([aux_labels[aux_train.index, config_index] > 0, eval_labels[eval_train.index, config_index] > 0]).astype(np.int8)
            scores = predict(train, eval_events, y)
            metric = base.select_and_measure(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], train_end, val_end)
            rows.append({"config_index": config_index, "risk_pct": risk * 100, "hold_3m_bars": hold, "purge_hours": purge_ms / 3_600_000, "train_rows": len(train), "fold": fold_index, **metric})
        print(f"finished config {config_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "aux_development_folds.csv", index=False)
    summary = frame.groupby(["config_index", "risk_pct", "hold_3m_bars"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= base.TOP_PER_DAY
    selected = summary[summary.eligible_frequency].sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct", "config_index"], ascending=[False, False, False, True], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = summary.config_index == int(selected.config_index)
    summary.to_csv(RESULTS / "aux_development_summary.csv", index=False)
    config_index = int(selected.config_index)
    hold = configs[config_index][1]
    cutoff = dev_end - (hold + 1) * STEP
    aux_train = aux_events[(aux_events.signal_time >= start_ms) & (aux_events.signal_time < cutoff)]
    eval_train = eval_events[(eval_events.signal_time >= start_ms) & (eval_events.signal_time < cutoff)]
    train = pd.concat([aux_train, eval_train], ignore_index=True)
    y = np.concatenate([aux_labels[aux_train.index, config_index] > 0, eval_labels[eval_train.index, config_index] > 0]).astype(np.int8)
    scores = predict(train, eval_events, y)
    old_oos = base.select_and_measure(eval_events, scores, eval_labels[:, config_index], eval_exits[:, config_index], dev_end, oos_end)
    output = {
        "status": "PASS", "auxiliary_symbols": int(aux_events.symbol.nunique()), "evaluation_symbols": int(eval_events.symbol.nunique()),
        "auxiliary_events": len(aux_events), "selected_config_index": config_index,
        "risk_pct": configs[config_index][0] * 100, "hold_3m_bars": configs[config_index][1],
        "purge_hours": (hold + 1) * STEP / 3_600_000, "feature_count": len(FEATURES),
        "selection_rule": "three purged development folds only", "development_selected": selected.to_dict(),
        "old_oos_diagnostic": old_oos, "real_orders_allowed": False,
    }
    (RESULTS / "aux_selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
