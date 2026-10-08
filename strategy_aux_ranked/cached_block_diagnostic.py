#!/usr/bin/env python3
"""Exploratory block-ranking diagnostic using cached frozen model scores.

This intentionally reports the optimistic original-entry-label upper bound;
it is not a final result because a real block wait would require delayed-fill
labels.  It is used only to decide whether delayed execution is worth testing.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
EVENTS = ROOT / "strategy_ranked_mtf" / "results_micro" / "micro_candidate_events.csv"
CACHE = ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz"
OLD_SCORES = HERE / "results_variants" / "old_variant_scores.npy"
ROUND6_EVENTS = HERE / "results_variants" / "round6_variant_events.csv"
ROUND6_SCORES = HERE / "results_variants" / "round6_variant_scores.npy"
ROUND6_LABELS = HERE / "results_variants" / "round6_variant_labels.npz"
EXTENSION = ROOT / "strategy_ranked_research" / "results" / "round6_data_extension.json"
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
OUT = HERE / "results_variants" / "block_diagnostic.json"


def measure(frame: pd.DataFrame, scores: np.ndarray, labels: np.ndarray, exits: np.ndarray, start: int, end: int, per_block: int) -> dict[str, object]:
    current = frame[(frame.signal_time >= start) & (frame.signal_time < end)].copy()
    current["score"] = scores[current.index]
    current["label"] = labels[current.index]
    current["exit_idx"] = exits[current.index]
    current["day"] = pd.to_datetime(current.signal_time, unit="ms", utc=True).dt.strftime("%Y-%m-%d")
    current["block"] = (current.signal_time // 3_600_000).astype("int64")
    current = current.sort_values(["block", "score", "signal_time", "symbol"], ascending=[True, False, True, True], kind="stable")
    accepted: list[int] = []
    next_free: dict[str, int] = {}
    daily: dict[str, int] = {}
    for block, group in current.groupby("block", sort=True):
        count = 0
        for idx, row in group.iterrows():
            day = str(row.day)
            if daily.get(day, 0) >= 50 or count >= per_block:
                continue
            symbol = str(row.symbol)
            if int(row.entry_idx) <= next_free.get(symbol, -1):
                continue
            accepted.append(idx)
            next_free[symbol] = int(row.exit_idx)
            daily[day] = daily.get(day, 0) + 1
            count += 1
    picked = current.loc[accepted]
    all_days = pd.date_range(
        pd.to_datetime(start, unit="ms", utc=True).floor("D"),
        pd.to_datetime(end - 1, unit="ms", utc=True).floor("D"), freq="D",
    ).strftime("%Y-%m-%d")
    day_counts = pd.Series(daily, dtype=float).reindex(all_days, fill_value=0.0)
    return {
        "trades": int(len(picked)), "wins": int((picked.label > 0).sum()),
        "win_rate_pct": float(100 * (picked.label > 0).mean()) if len(picked) else 0.0,
        "net_sum_pct": float(100 * picked.label.sum()), "signals_per_day": float(day_counts.mean()),
        "signals_min_day": int(day_counts.min()), "signals_max_day": int(day_counts.max()),
    }


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    dev_end = int(audit["development_end_exclusive_ms"])
    old_end = int(audit["study_end_exclusive_ms"])
    fresh_extension = json.loads(EXTENSION.read_text(encoding="utf-8"))
    fresh_start = int(fresh_extension["old_end_ms"])
    fresh_end = int(fresh_extension["new_end_ms"])
    old = pd.read_csv(EVENTS)
    old_scores = np.load(OLD_SCORES)
    cache = np.load(CACHE)
    old_labels, old_exits = cache["labels"], cache["exits"]
    fresh = pd.read_csv(ROUND6_EVENTS)
    fresh_scores = np.load(ROUND6_SCORES)
    fresh_cache = np.load(ROUND6_LABELS)
    results: dict[str, object] = {}
    for config_index in (11,):
        for per_block in (2, 3):
            results[f"old_cfg{config_index}_top{per_block}"] = measure(old, old_scores, old_labels[:, config_index], old_exits[:, config_index], dev_end, old_end, per_block)
            results[f"fresh_cfg{config_index}_top{per_block}"] = measure(fresh, fresh_scores, fresh_cache["labels"][:, config_index], fresh_cache["exits"][:, config_index], fresh_start, fresh_end, per_block)
    OUT.write_text(json.dumps(results, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    for key, value in results.items():
        if key.startswith("old"):
            print(key, value)


if __name__ == "__main__":
    main()
