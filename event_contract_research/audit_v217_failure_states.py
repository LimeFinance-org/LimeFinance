#!/usr/bin/env python3
"""Read-only audit of causal candle-state features on V189 initial campaigns."""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v214_initial_cross_conflict_flip_v189 as v214  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402


def main() -> int:
    frames = v214._load_frames()
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    features = [
        "tech_range",
        "tech_return_vol_12",
        "tech_return_vol_24",
        "tech_return_vol_48",
        "tech_volume_rel_12",
        "tech_volume_rel_24",
        "tech_close_pos",
        "tech_body_to_range",
        "tech_bb_width_12",
        "tech_bb_width_24",
        "cross_return_diff_48",
    ]
    for name, frame in frames.items():
        audit_name = {
            "validation_first_early": "validation_first",
            "validation_first_late": "validation_first",
            "validation_second": "validation_second",
            "old_oos": "old_oos",
            "recent": "recent",
        }[name]
        path = MODULE_DIR / "results_v189" / f"signal_audit_{audit_name}_v189.csv"
        audit = pd.read_csv(path, parse_dates=["initial_time"])
        if name == "validation_first_early":
            # The stored audit is for the full validation-first half; restrict
            # by the event-time bounds used by V214.
            lo, hi = frame["event_time"].min(), frame["event_time"].max()
            audit = audit[(audit["initial_time"] >= lo) & (audit["initial_time"] <= hi)]
        elif name == "validation_first_late":
            lo, hi = frame["event_time"].min(), frame["event_time"].max()
            audit = audit[(audit["initial_time"] >= lo) & (audit["initial_time"] <= hi)]
        feature_rows = events[["event_time", "symbol", *features]].copy()
        joined = audit[["initial_time", "initial_symbol", "failure_after_5"]].merge(
            feature_rows,
            left_on=["initial_time", "initial_symbol"],
            right_on=["event_time", "symbol"],
            how="inner",
            validate="one_to_one",
        )
        if joined.empty:
            continue
        joined["failed"] = joined["failure_after_5"].fillna(0).astype(int)
        print(f"SEGMENT {name} n={len(joined)} failures={int(joined.failed.sum())}")
        rows = []
        for feature in features:
            group = joined.groupby("failed")[feature].agg(["count", "median", "mean"])
            if 0 in group.index and 1 in group.index:
                rows.append(
                    {
                        "feature": feature,
                        "success_median": group.loc[0, "median"],
                        "failure_median": group.loc[1, "median"],
                        "failure_minus_success": group.loc[1, "median"] - group.loc[0, "median"],
                    }
                )
        print(pd.DataFrame(rows).to_string(index=False, float_format=lambda x: f"{x:.6g}"))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
