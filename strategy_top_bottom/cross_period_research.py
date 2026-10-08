#!/usr/bin/env python3
"""Train the ranked top/bottom filter on an earlier month and test forward.

The June data is used only for model/threshold selection.  The July-August
round6 data is a frozen forward period and is never used to choose a rule.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import ranked_top_bottom_research as r


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
HIST_DATA = ROOT / "kline_pretest_2026_06"
TEST_DATA = ROOT / "kline_rolling_round6_day1"
OUT = HERE / "results_cross_period"
OUT.mkdir(parents=True, exist_ok=True)
UNIVERSE = pd.read_csv(r.UNIVERSE).symbol.astype(str).tolist()


def end_time(data_root: Path, symbols: list[str]) -> int:
    frame = pd.read_csv(data_root / "3m" / f"{symbols[0]}_3m.csv", usecols=["close_time"])
    return int(frame.close_time.max()) + 1


def load_or_build_history(symbols: list[str]) -> tuple[pd.DataFrame, dict[str, dict[str, np.ndarray]]]:
    event_path = OUT / "history_events.csv"
    if event_path.exists():
        events = pd.read_csv(event_path)
        labels_cache = np.load(OUT / "history_labels_and_exits.npz")
        return events, labels_cache
    r.DATA = HIST_DATA
    events, arrays = r.build_events(symbols)
    events.to_csv(event_path, index=False)
    labels, exits = r.label_all(events, arrays)
    np.savez_compressed(OUT / "history_labels_and_exits.npz", labels=labels, exits=exits)
    return events, {"labels": labels, "exits": exits}


def evaluate_history(events: pd.DataFrame, labels: np.ndarray, exits: np.ndarray) -> tuple[pd.DataFrame, pd.Series, int, int]:
    start = int(events.signal_time.min())
    end = int(events.signal_time.max()) + r.STEP_MS
    span = end - start
    purge = r.PURGE_BARS * r.STEP_MS
    folds = [
        {"fold": 1, "train_start": start, "val_start": start + span * 2 // 10 + purge, "val_end": start + span * 4 // 10},
        {"fold": 2, "train_start": start, "val_start": start + span * 4 // 10 + purge, "val_end": start + span * 6 // 10},
        {"fold": 3, "train_start": start, "val_start": start + span * 6 // 10 + purge, "val_end": start + span * 8 // 10},
    ]
    r.exits_global = exits
    parts: list[pd.DataFrame] = []
    for config_index, config in enumerate(r.EXIT_CONFIGS):
        for fold in folds:
            table, _ = r.fit_and_score_fold(events, labels, fold, config_index, full_days=True)
            parts.append(table)
            print(f"history evaluated {config['name']} fold={fold['fold']} rows={len(table)}", flush=True)
    detail = pd.concat(parts, ignore_index=True)
    detail.to_csv(OUT / "history_development_folds.csv", index=False)
    summary, selected = r.choose_summary(detail)
    summary["selected_for_forward"] = (
        (summary.structure_id == selected.structure_id) & (summary.state_mode == selected.state_mode)
        & (summary.score_quantile == selected.score_quantile) & (summary.config_index == selected.config_index)
    )
    summary.to_csv(OUT / "history_development_summary.csv", index=False)
    return summary, selected, start, end


def main() -> None:
    history_symbols = [s for s in UNIVERSE if (HIST_DATA / "3m" / f"{s}_3m.csv").exists() and (TEST_DATA / "3m" / f"{s}_3m.csv").exists()]
    if len(history_symbols) < 90:
        raise RuntimeError(f"too few common historical symbols: {len(history_symbols)}")
    print(f"common symbols={len(history_symbols)}", flush=True)
    history_events, history_cache = load_or_build_history(history_symbols)
    history_labels = history_cache["labels"]
    history_exits = history_cache["exits"]
    summary, selected, history_start, history_end = evaluate_history(history_events, history_labels, history_exits)
    print("history selected", selected.to_dict(), flush=True)

    current_event_path = HERE / "results_ranked" / "ranked_candidate_events.csv"
    current_cache_path = HERE / "results_ranked" / "ranked_labels_and_exits.npz"
    current_events = pd.read_csv(current_event_path)
    current_cache = np.load(current_cache_path)
    current_labels = current_cache["labels"]
    current_exits = current_cache["exits"]
    current_start = int(json.loads(r.AUDIT.read_text(encoding="utf-8"))["study_start_ms"])
    current_end = end_time(TEST_DATA, UNIVERSE)
    selected_model, threshold = r.final_model(history_events, history_labels, selected, history_end)
    config = r.EXIT_CONFIGS[int(selected.config_index)]
    complete_test_end = current_end - int(config["hold"]) * r.STEP_MS
    forward = r.run_metric_with_model(
        current_events, current_labels, current_exits, selected, selected_model, threshold,
        current_start, complete_test_end, full_days=True,
    )
    # Also show the old round5 OOS interval by itself for an apples-to-apples
    # comparison with the prior research report, still without re-fitting.
    old_end = int(json.loads(r.AUDIT.read_text(encoding="utf-8"))["study_end_exclusive_ms"])
    old_complete_end = min(old_end, complete_test_end)
    old_forward = r.run_metric_with_model(current_events, current_labels, current_exits, selected, selected_model, threshold, current_start, old_complete_end, full_days=True)
    result = {
        "status": "PASS", "study": "top_bottom_train_early_test_forward", "history_data": str(HIST_DATA),
        "forward_data": str(TEST_DATA), "history_symbols": len(history_symbols),
        "history_start": pd.to_datetime(history_start, unit="ms", utc=True).isoformat(),
        "history_end": pd.to_datetime(history_end, unit="ms", utc=True).isoformat(),
        "forward_start": pd.to_datetime(current_start, unit="ms", utc=True).isoformat(),
        "forward_complete_end": pd.to_datetime(complete_test_end, unit="ms", utc=True).isoformat(),
        "selected": {**selected.to_dict(), "exit_name": config["name"], "score_threshold": threshold},
        "history_development": selected.to_dict(), "forward_frozen": forward,
        "old_round5_comparable_forward": old_forward,
        "target_met": bool(forward["signals_min_day"] >= 50 and forward["win_rate_pct"] >= 70.0 and forward["net_sum_pct"] > 0.0),
        "real_orders_allowed": False,
        "notes": [
            "The rule and threshold are selected only on the earlier June period.",
            "The July-August period is forward-only; no current-period outcomes are used for selection.",
            "Complete holding windows are required, so the final incomplete days are excluded from frequency metrics.",
        ],
    }
    (OUT / "cross_period_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float), flush=True)


if __name__ == "__main__":
    main()
