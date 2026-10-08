#!/usr/bin/env python3
"""Frozen round-6 evaluation for the development-selected model variant.

The model variant and risk/holding configuration are read from
results_variants/variant_selection.json.  No round-6 rows are used for model
selection or fitting; the round-6 window is only scored and measured here.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base
from causal_selection import select_and_measure_causal, threshold_from_history
from compare_variants import add_time_features

from aux_rich_ranker import FEATURES, KLINE, load_events
from compare_model_variants import predict
from micro_features import augment as add_micro
from mtf_ranker import augment as add_mtf
from rich_features import augment as add_rich


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
ROUND6 = ROOT / "kline_rolling_round6_day1"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EXTENSION = ROOT / "strategy_ranked_research" / "results" / "round6_data_extension.json"
SELECTION = HERE / "results_variants" / "variant_selection.json"
BASE_RESULTS = HERE / "results"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
OUT = HERE / "results_variants" / "round6_variant_oos.json"
OLD_SCORES = HERE / "results_variants" / "old_variant_scores.npy"
ROUND6_SCORES = HERE / "results_variants" / "round6_variant_scores.npy"
ROUND6_EVENTS = HERE / "results_variants" / "round6_variant_events.csv"
ROUND6_LABELS = HERE / "results_variants" / "round6_variant_labels.npz"


def select_per_timestamp(
    frame: pd.DataFrame,
    scores: np.ndarray,
    labels: np.ndarray,
    exits: np.ndarray,
    start_ms: int,
    end_ms: int,
    threshold: float,
    max_per_timestamp: int,
    max_per_day: int = 50,
) -> dict[str, object]:
    """Causal cross-sectional selection at each completed 3m timestamp."""
    current = frame[(frame.signal_time >= start_ms) & (frame.signal_time < end_ms)].copy()
    if current.empty:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    current["score"] = scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    daily_count: dict[str, int] = {}
    current = current.sort_values(["signal_time", "score", "symbol"], ascending=[True, False, True], kind="stable")
    for timestamp, group in current.groupby("signal_time", sort=True):
        selected_at_timestamp = 0
        for idx, row in group.iterrows():
            if selected_at_timestamp >= max_per_timestamp:
                break
            day = str(row.day)
            if daily_count.get(day, 0) >= max_per_day:
                continue
            if float(row.score) < threshold:
                continue
            symbol = str(row.symbol)
            entry_idx = int(row.entry_idx)
            if entry_idx <= next_free.get(symbol, -1):
                continue
            accepted.append(idx)
            next_free[symbol] = int(row.exit_idx)
            daily_count[day] = daily_count.get(day, 0) + 1
            selected_at_timestamp += 1
    picked = current.loc[accepted]
    daily = picked.groupby("day").size()
    all_days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    daily = pd.Series(daily, dtype=float).reindex(all_days, fill_value=0.0)
    wins = int((picked.label > 0).sum())
    return {
        "trades": int(len(picked)), "wins": wins,
        "win_rate_pct": float(100.0 * wins / len(picked)) if len(picked) else 0.0,
        "net_sum_pct": float(picked.label.sum() * 100.0),
        "signals_per_day": float(daily.mean()), "signals_min_day": int(daily.min()),
        "signals_max_day": int(daily.max()), "daily_ge_50": int((daily >= max_per_day).sum()),
    }


def select_rolling_threshold(
    history_frame: pd.DataFrame,
    history_scores: np.ndarray,
    current_frame: pd.DataFrame,
    current_scores: np.ndarray,
    labels: np.ndarray,
    exits: np.ndarray,
    start_ms: int,
    end_ms: int,
    raw_per_day: int,
    lookback_days: int,
    max_per_timestamp: int = 1,
    max_per_day: int = 50,
) -> dict[str, object]:
    """Use only scores from prior timestamps to adapt the live threshold."""
    current = current_frame[(current_frame.signal_time >= start_ms) & (current_frame.signal_time < end_ms)].copy()
    if current.empty:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    current["score"] = current_scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    current = current.sort_values(["signal_time", "score", "symbol"], ascending=[True, False, True], kind="stable")
    history = history_frame.copy()
    history = history[history.signal_time < start_ms]
    history_times = history.signal_time.to_numpy("int64")
    history_values = history_scores[history.index.to_numpy("int64")]
    all_times = np.concatenate([history_times, current.signal_time.to_numpy("int64")])
    all_values = np.concatenate([history_values, current.score.to_numpy(float)])
    order = np.argsort(all_times, kind="stable")
    all_times = all_times[order]
    all_values = all_values[order]
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    daily_count: dict[str, int] = {}
    window_ms = int(lookback_days * 86_400_000)
    desired = int(raw_per_day * lookback_days)
    for timestamp, group in current.groupby("signal_time", sort=True):
        left = int(np.searchsorted(all_times, int(timestamp) - window_ms, side="left"))
        right = int(np.searchsorted(all_times, int(timestamp), side="left"))
        past = all_values[left:right]
        if len(past) < desired:
            threshold = float(np.min(past)) if len(past) else float("-inf")
        else:
            threshold = float(np.partition(past, len(past) - desired)[len(past) - desired])
        chosen_at_timestamp = 0
        for idx, row in group.iterrows():
            if chosen_at_timestamp >= max_per_timestamp:
                break
            day = str(row.day)
            if daily_count.get(day, 0) >= max_per_day:
                continue
            if float(row.score) < threshold:
                continue
            symbol = str(row.symbol)
            entry_idx = int(row.entry_idx)
            if entry_idx <= next_free.get(symbol, -1):
                continue
            accepted.append(idx)
            next_free[symbol] = int(row.exit_idx)
            daily_count[day] = daily_count.get(day, 0) + 1
            chosen_at_timestamp += 1
    picked = current.loc[accepted]
    daily = picked.groupby("day").size()
    all_days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    daily = pd.Series(daily, dtype=float).reindex(all_days, fill_value=0.0)
    wins = int((picked.label > 0).sum())
    return {
        "trades": int(len(picked)), "wins": wins,
        "win_rate_pct": float(100.0 * wins / len(picked)) if len(picked) else 0.0,
        "net_sum_pct": float(picked.label.sum() * 100.0),
        "signals_per_day": float(daily.mean()), "signals_min_day": int(daily.min()),
        "signals_max_day": int(daily.max()), "daily_ge_50": int((daily >= max_per_day).sum()),
    }


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    selection = json.loads(SELECTION.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    test_start = int(extension["old_end_ms"])
    test_end = int(extension["new_end_ms"])
    variant = str(selection["selected_variant"])
    config_index = int(selection["selected_config_index"])
    hold = int(selection["hold_3m_bars"])

    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    aux_events = load_events()
    aux_labels = np.load(BASE_RESULTS / "aux_labels.npz")["labels"]
    old_events = pd.read_csv(EVAL_RESULTS / "micro_candidate_events.csv")
    old_cache = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    old_labels, old_exits = old_cache["labels"], old_cache["exits"]

    # Purge all training rows whose label horizon could touch the development
    # boundary.  The chosen model/config are frozen before this OOS run.
    purge_ms = (hold + 1) * 180_000
    cutoff = dev_end - purge_ms
    aux_train = aux_events[(aux_events.signal_time >= start_ms) & (aux_events.signal_time < cutoff)]
    old_train = old_events[(old_events.signal_time >= start_ms) & (old_events.signal_time < cutoff)]
    train = pd.concat([aux_train, old_train], ignore_index=True)
    train_y = np.concatenate([
        aux_labels[aux_train._aux_original_index.to_numpy("int64"), config_index] > 0,
        old_labels[old_train.index, config_index] > 0,
    ]).astype(np.int8)

    # Build the fresh extension and only then score it.  All feature joins are
    # backward-looking and use completed bars.
    base.DATA = ROUND6
    fresh, data = base.build_dataset(symbols, test_start, test_end)
    fresh, labels, exits = base.label_all(fresh, data)
    fresh.reset_index(drop=True, inplace=True)
    fresh = add_mtf(fresh, ROUND6)
    fresh = add_rich(fresh, ROUND6)
    fresh = add_micro(fresh, ROUND6)
    fresh = add_time_features(fresh)

    scores = predict(train, fresh, train_y, variant)
    base.TOP_PER_DAY = 50
    metric = base.select_and_measure(
        fresh, scores, labels[:, config_index], exits[:, config_index], test_start, test_end
    )
    # The daily top-50 metric above is useful as a capacity diagnostic, but it
    # sorts a complete UTC day and is not directly executable.  Also report
    # chronological selection with thresholds calibrated only from prior
    # historical scores.  These are diagnostics, not additional tuning on
    # round6.
    # Calibrate the live threshold on the same 100-symbol evaluation universe
    # that will actually be traded.  Auxiliary symbols are for representation
    # learning, not for the live quota distribution.
    history_scores = predict(train, old_events, train_y, variant)
    # Persist the frozen score arrays so later execution-policy diagnostics do
    # not retrain the model or touch the OOS labels.
    np.save(OLD_SCORES, history_scores)
    np.save(ROUND6_SCORES, scores)
    fresh.to_csv(ROUND6_EVENTS, index=False)
    np.savez_compressed(ROUND6_LABELS, labels=labels, exits=exits)
    causal_metrics: dict[str, object] = {}
    old_causal_metrics: dict[str, object] = {}
    timestamp_metrics: dict[str, object] = {}
    old_timestamp_metrics: dict[str, object] = {}
    rolling_metrics: dict[str, object] = {}
    old_rolling_metrics: dict[str, object] = {}
    for raw_per_day in (100, 150, 200, 300, 400):
        threshold = threshold_from_history(old_events, history_scores, start_ms, cutoff, raw_per_day)
        causal_metrics[str(raw_per_day)] = {
            "threshold": threshold,
            **select_and_measure_causal(
                fresh, scores, labels[:, config_index], exits[:, config_index],
                test_start, test_end, threshold, max_per_day=50,
            ),
        }
        old_causal_metrics[str(raw_per_day)] = {
            "threshold": threshold,
            **select_and_measure_causal(
                old_events, history_scores, old_labels[:, config_index], old_exits[:, config_index],
                dev_end, test_start, threshold, max_per_day=50,
            ),
        }
        for per_timestamp in (1, 2):
            key = f"{raw_per_day}_top{per_timestamp}"
            timestamp_metrics[key] = {
                "threshold": threshold,
                **select_per_timestamp(
                    fresh, scores, labels[:, config_index], exits[:, config_index],
                    test_start, test_end, threshold, per_timestamp,
                ),
            }
        for lookback_days in (1, 3, 7):
            for per_timestamp in (1, 2, 3):
                key = f"{raw_per_day}_{lookback_days}d_top{per_timestamp}"
                rolling_metrics[key] = {
                    "raw_per_day": raw_per_day, "lookback_days": lookback_days,
                    "max_per_timestamp": per_timestamp,
                    **select_rolling_threshold(
                        old_events, history_scores, fresh, scores, labels[:, config_index], exits[:, config_index],
                        test_start, test_end, raw_per_day, lookback_days, per_timestamp,
                    ),
                }
                old_rolling_metrics[key] = {
                    "raw_per_day": raw_per_day, "lookback_days": lookback_days,
                    "max_per_timestamp": per_timestamp,
                    **select_rolling_threshold(
                        old_events[old_events.signal_time < dev_end], history_scores, old_events, history_scores,
                        old_labels[:, config_index], old_exits[:, config_index], dev_end, test_start,
                        raw_per_day, lookback_days, per_timestamp,
                    ),
                }
            old_timestamp_metrics[key] = {
                "threshold": threshold,
                **select_per_timestamp(
                    old_events, history_scores, old_labels[:, config_index], old_exits[:, config_index],
                    dev_end, test_start, threshold, per_timestamp,
                ),
            }
    output = {
        "status": "PASS",
        "model_variant": variant,
        "config_index": config_index,
        "risk_pct": float(selection["risk_pct"]),
        "hold_3m_bars": hold,
        "purge_hours": purge_ms / 3_600_000,
        "auxiliary_symbols": int(aux_events.symbol.nunique()),
        "evaluation_symbols": int(fresh.symbol.nunique()),
        "train_rows": int(len(train)),
        "feature_count": len(FEATURES),
        "test_start_ms": test_start,
        "test_end_ms": test_end,
        "selection_source": "three purged development folds only",
        "metric": metric,
        "causal_metric_diagnostic": causal_metrics,
        "old_oos_causal_metric": old_causal_metrics,
        "timestamp_metric_diagnostic": timestamp_metrics,
        "old_oos_timestamp_metric": old_timestamp_metrics,
        "rolling_metric_diagnostic": rolling_metrics,
        "old_oos_rolling_metric": old_rolling_metrics,
        "real_orders_allowed": False,
    }
    OUT.write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
