#!/usr/bin/env python3
"""Causal timestamp-level cross-sectional ranking.

At each signal timestamp the model can see all candidates that have arrived
at that timestamp, rank them, and accept only the top K.  It never ranks a
complete future UTC day and uses next-bar fills plus the shared non-overlap
rules.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import causal_model_selection as cms


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_timestamp_rank"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
EVAL_RESULTS = ROOT / "strategy_ranked_mtf" / "results_micro"
STEP = 180_000
CONFIGS_TO_TEST = (0, 1, 3, 4, 6, 7, 9, 10, 12, 13)
TOP_K_TO_TEST = (1, 2, 3, 4, 6, 8)
VARIANTS = ("xendcg", "top_lambdarank")


def select_timestamp(
    frame: pd.DataFrame,
    scores: np.ndarray,
    labels: np.ndarray,
    exits: np.ndarray,
    start_ms: int,
    end_ms: int,
    top_k: int,
    max_per_day: int = 50,
) -> dict[str, object]:
    current = frame[(frame.signal_time >= start_ms) & (frame.signal_time < end_ms)].copy()
    if current.empty:
        return {"trades": 0, "wins": 0, "win_rate_pct": 0.0, "net_sum_pct": 0.0, "signals_per_day": 0.0, "signals_min_day": 0}
    current["score"] = scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    current = current.sort_values(["signal_time", "score", "symbol", "side"], ascending=[True, False, True, True], kind="stable")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    daily_count: dict[str, int] = {}
    for timestamp, group in current.groupby("signal_time", sort=True):
        count = 0
        for idx, row in group.iterrows():
            day = str(row.day)
            if count >= top_k or daily_count.get(day, 0) >= max_per_day:
                continue
            symbol = str(row.symbol)
            if int(row.entry_idx) <= next_free.get(symbol, -1):
                continue
            accepted.append(int(idx))
            next_free[symbol] = int(row.exit_idx)
            daily_count[day] = daily_count.get(day, 0) + 1
            count += 1
    picked = current.loc[accepted]
    all_days = pd.date_range(
        pd.to_datetime(start_ms, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end_ms - 1, unit="ms", utc=True).floor("D"),
        freq="D",
    ).strftime("%Y-%m-%d")
    daily = pd.Series(daily_count, dtype=float).reindex(all_days, fill_value=0.0)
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
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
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
    for variant in VARIANTS:
        for config_index in CONFIGS_TO_TEST:
            risk, hold = configs[config_index]
            purge = (hold + 1) * STEP
            for fold_index, (train_start, train_end, val_end) in enumerate(folds, start=1):
                cutoff = train_end - purge
                train = eval_events[(eval_events.signal_time >= train_start) & (eval_events.signal_time < cutoff)].copy()
                train_y = (eval_labels[train.index, config_index] > 0).astype(np.int8)
                models = cms.train_models(train, train_y, variant)
                validation_scores = cms.score_models(models, eval_events)
                for top_k in TOP_K_TO_TEST:
                    metric = select_timestamp(
                        eval_events, validation_scores, eval_labels[:, config_index], eval_exits[:, config_index],
                        train_end, val_end, top_k,
                    )
                    rows.append({
                        "variant": variant, "training": "evaluation_100_only", "config_index": config_index,
                        "risk_pct": risk * 100, "hold_3m_bars": hold, "top_k_per_timestamp": top_k,
                        "fold": fold_index, **metric,
                    })
                print(f"finished timestamp rank {variant} config {config_index} fold {fold_index}", flush=True)
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "development_folds.csv", index=False)
    summary = frame.groupby(
        ["variant", "training", "config_index", "risk_pct", "hold_3m_bars", "top_k_per_timestamp"], as_index=False,
    ).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["eligible_frequency"] = summary.min_signals_per_day >= 50
    eligible = summary[summary.eligible_frequency]
    selected = eligible.sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_win_rate_pct"], ascending=False, kind="stable",
    ).iloc[0] if not eligible.empty else summary.sort_values("min_net_sum_pct", ascending=False).iloc[0]
    summary["selected_for_oos"] = (
        (summary.variant == selected.variant) & (summary.config_index == selected.config_index) &
        (summary.top_k_per_timestamp == selected.top_k_per_timestamp)
    )
    summary.to_csv(RESULTS / "development_summary.csv", index=False)
    output = {
        "status": "PASS" if not eligible.empty else "NO_FREQUENCY_PASS",
        "selected_variant": str(selected.variant), "selected_config_index": int(selected.config_index),
        "risk_pct": float(selected.risk_pct), "hold_3m_bars": int(selected.hold_3m_bars),
        "top_k_per_timestamp": int(selected.top_k_per_timestamp),
        "selection_rule": "three purged chronological development folds; current-timestamp ranking only",
        "development_selected": selected.to_dict(), "real_orders_allowed": False,
    }
    (RESULTS / "selection.json").write_text(json.dumps(output, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(output, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()

