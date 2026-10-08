#!/usr/bin/env python3
"""Causal development/OOS comparison of long-only and short-only variants."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

import top_bottom_research as research


HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
AUDIT = research.AUDIT
EVENTS = OUT / "candidate_events.csv"
LABELS = OUT / "labels_and_exits.npz"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start_ms = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    study_end = int(audit["study_end_exclusive_ms"])
    events = pd.read_csv(EVENTS)
    cache = np.load(LABELS)
    labels, exits = cache["labels"], cache["exits"]
    structural = [
        f"{level}|{signal}|w{window}|none|rsi_{rsi}"
        for level in research.LEVEL_MODES
        for signal in research.SIGNALS
        for window in research.WINDOWS
        for rsi in research.RSI_MODES
    ]
    dev_span = dev_end - start_ms
    purge = (max(x["hold"] for x in research.EXIT_CONFIGS) + 1) * research.STEP_MS
    folds = [
        (start_ms + dev_span * 2 // 10 + purge, start_ms + dev_span * 4 // 10),
        (start_ms + dev_span * 4 // 10 + purge, start_ms + dev_span * 6 // 10),
        (start_ms + dev_span * 6 // 10 + purge, start_ms + dev_span * 8 // 10),
    ]
    rows: list[dict[str, object]] = []
    for strategy_id in structural:
        for side_name, side_value in (("long_only", 1), ("short_only", -1)):
            idx = events.index[(events.strategy_id == strategy_id) & (events.side == side_value)].to_numpy(np.int64)
            for config_index, config in enumerate(research.EXIT_CONFIGS):
                for fold, (left, right) in enumerate(folds, start=1):
                    rows.append({"split": "development", "fold": fold, "strategy_id": strategy_id, "side_mode": side_name, "exit_config": config["name"], "config_index": config_index, **research.metric_for_indices(events, labels, exits, idx, config_index, left, right)})
    detail = pd.DataFrame(rows)
    detail.to_csv(OUT / "side_only_development_folds.csv", index=False)
    summary = detail.groupby(["strategy_id", "side_mode", "exit_config", "config_index"], as_index=False).agg(
        fold_count=("fold", "count"), mean_win_rate_pct=("win_rate_pct", "mean"), min_win_rate_pct=("win_rate_pct", "min"),
        mean_net_sum_pct=("net_sum_pct", "mean"), min_net_sum_pct=("net_sum_pct", "min"), max_drawdown_pct=("max_drawdown_pct", "max"),
        mean_signals_per_day=("signals_per_day", "mean"), min_signals_per_day=("signals_min_day", "min"),
    )
    summary["frequency_ok"] = summary.min_signals_per_day >= 50
    pool = summary[summary.frequency_ok]
    selected = (pool if not pool.empty else summary).sort_values(
        ["min_net_sum_pct", "min_win_rate_pct", "mean_net_sum_pct"], ascending=[False, False, False], kind="stable",
    ).iloc[0]
    summary["selected_for_oos"] = (summary.strategy_id == selected.strategy_id) & (summary.side_mode == selected.side_mode) & (summary.config_index == selected.config_index)
    summary.to_csv(OUT / "side_only_development_summary.csv", index=False)
    idx = events.index[(events.strategy_id == str(selected.strategy_id)) & (events.side == (1 if selected.side_mode == "long_only" else -1))].to_numpy(np.int64)
    oos = research.metric_for_indices(events, labels, exits, idx, int(selected.config_index), dev_end, study_end)
    result = {"selected": selected.to_dict(), "frozen_oos": oos, "target_met": bool(oos["signals_min_day"] >= 50 and oos["win_rate_pct"] >= 70.0 and oos["net_sum_pct"] >= 100.0), "real_orders_allowed": False}
    (OUT / "side_only_selection.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=float) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, default=float))


if __name__ == "__main__":
    main()
