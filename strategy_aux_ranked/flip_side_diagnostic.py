#!/usr/bin/env python3
"""Recompute opposite-direction labels for a new mean-reversion hypothesis."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "strategy_ranked_research"))
import ranked_research as base


ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results_flip"
RESULTS.mkdir(parents=True, exist_ok=True)
AUDIT = ROOT / "strategy_ema_mtf_research" / "results" / "data_audit.json"
UNIVERSE = ROOT / "strategy_ema_mtf_research" / "results" / "universe.csv"
EVENTS_PATH = ROOT / "strategy_ranked_mtf" / "results_micro" / "micro_candidate_events.csv"
DATA = ROOT / "kline_rolling_round5_day1"


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    start = int(audit["study_start_ms"])
    dev_end = int(audit["development_end_exclusive_ms"])
    end = int(audit["study_end_exclusive_ms"])
    symbols = pd.read_csv(UNIVERSE)["symbol"].astype(str).tolist()
    events = pd.read_csv(EVENTS_PATH)
    base.DATA = DATA
    raw, data = base.build_dataset(symbols, start, end)
    if len(raw) != len(events) or not raw[["symbol", "signal_time", "idx"]].reset_index(drop=True).equals(events[["symbol", "signal_time", "idx"]].reset_index(drop=True)):
        raise RuntimeError("candidate event order mismatch")
    flipped = events.copy()
    flipped["side"] = -flipped["side"].astype(int)
    _, labels, exits = base.label_all(flipped, data)
    np.savez_compressed(RESULTS / "flipped_labels.npz", labels=labels, exits=exits)
    original = np.load(ROOT / "strategy_ranked_research" / "results" / "labels_and_exits.npz")
    original_labels = original["labels"]
    masks = {
        "all": np.ones(len(events), bool),
        "pullback": events.pullback > 0,
        "cross": events.cross > 0,
        "false_break": events.false_break > 0,
        "rsi_reclaim": events.rsi_reclaim > 0,
        "range_extreme": events.range_extreme > 0,
        "reversal": (events.rsi_reclaim > 0) | (events.range_extreme > 0),
        "trend_trigger": (events.pullback > 0) | (events.cross > 0) | (events.false_break > 0),
    }
    rows: list[dict[str, object]] = []
    for config_index in range(15):
        for name, mask in masks.items():
            for period, time_mask in (("dev", events.signal_time < dev_end), ("oos", events.signal_time >= dev_end)):
                m = mask & time_mask
                y_flip = labels[m, config_index]
                y_orig = original_labels[m, config_index]
                rows.append({
                    "config_index": config_index, "risk_pct": (0.01, 0.03, 0.05, 0.10, 0.15)[config_index // 3] * 100,
                    "hold_3m_bars": (20, 60, 240)[config_index % 3], "trigger": name, "period": period,
                    "trades": int(len(y_flip)), "flip_win_rate_pct": float(100 * (y_flip > 0).mean()) if len(y_flip) else 0.0,
                    "flip_net_sum_pct": float(100 * y_flip.sum()), "original_win_rate_pct": float(100 * (y_orig > 0).mean()) if len(y_orig) else 0.0,
                    "original_net_sum_pct": float(100 * y_orig.sum()),
                })
    frame = pd.DataFrame(rows)
    frame.to_csv(RESULTS / "flip_trigger_summary.csv", index=False)
    print(frame[(frame.period == "oos") & (frame.trades >= 1000)].sort_values("flip_win_rate_pct", ascending=False).head(20).to_string(index=False))


if __name__ == "__main__":
    main()
