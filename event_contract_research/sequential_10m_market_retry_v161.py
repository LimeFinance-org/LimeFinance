#!/usr/bin/env python3
"""V161: use the fixed market-common model only after a settled 10m loss.

V161 freezes V93 for initial selection.  After a loss, it keeps the same
10m/BTC/ETH retry candidate and replaces only that candidate's execution
probability with 80% V93 + 20% of the causal market-common-direction model
from V160.  The market model is a fixed 14-day HistGB over ten predeclared
completed-bar features.  No weight, threshold, feature, or route scan is
performed here.

The strict V156 simulator remains authoritative: one global order at a time,
settlement before the next order, and at most five total attempts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_cross_horizon_retry_v156 as v156  # noqa: E402
import sequential_10m_market_model_v160 as v160  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v161"
MODE = "retry_market_only_v161"
BASE_WEIGHT = 0.80
MARKET_WEIGHT = 0.20
TARGET_INITIAL_PER_DAY = 40.0
HORIZON = 10

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _empty_auxiliary() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "event_time",
            "symbol",
            "horizon_minutes",
            "label",
            "p_up",
            "p_correct",
            "predicted_label",
            "direction",
            "future_return",
        ]
    )


def _retry_market_map(market_predictions: pd.DataFrame) -> dict[pd.Timestamp, float]:
    frame = market_predictions[["event_time", "p_up_market"]].copy()
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    frame = frame.drop_duplicates("event_time", keep="last")
    return {
        pd.Timestamp(row.event_time): float(row.p_up_market)
        for row in frame.itertuples(index=False)
    }


def _strict_simulate(
    frame: pd.DataFrame,
    market_predictions: pd.DataFrame,
) -> tuple[dict, pd.DataFrame]:
    """Run V156's strict simulator with a retry-only probability overlay."""

    original_candidate_maps = v156._candidate_maps
    market_map = _retry_market_map(market_predictions)

    def candidate_maps(
        target: pd.DataFrame,
        aux: pd.DataFrame,
        policy: dict,
        aux_threshold: float,
        mode: str,
    ):
        initial, retry, times = original_candidate_maps(
            target, aux, policy, 0.54, "baseline_10m"
        )
        if mode != MODE:
            return initial, retry, times
        changed: dict[pd.Timestamp, pd.Series] = {}
        for event_time, row in retry.items():
            updated = row.copy()
            market_p = market_map.get(pd.Timestamp(event_time))
            if market_p is not None:
                p_up = BASE_WEIGHT * float(row["p_up"]) + MARKET_WEIGHT * market_p
                updated["p_up"] = p_up
                updated["p_correct"] = max(p_up, 1.0 - p_up)
                updated["predicted_label"] = int(p_up >= 0.5)
                updated["direction"] = "UP" if p_up >= 0.5 else "DOWN"
            changed[event_time] = updated
        return initial, changed, times

    v156._candidate_maps = candidate_maps
    try:
        v156._MAP_CACHE.clear()
        return v156._simulate(
            frame,
            _empty_auxiliary(),
            POLICY,
            0.54,
            MODE,
            with_routes=True,
        )
    finally:
        v156._candidate_maps = original_candidate_maps
        v156._MAP_CACHE.clear()


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _ranges(
    events: pd.DataFrame,
    baseline_old: pd.DataFrame,
    recent_manifest: dict,
) -> dict[str, tuple[pd.Timestamp, pd.Timestamp]]:
    base_events = events[
        events["event_time"].le(baseline_old["event_time"].max())
    ].copy()
    split = v35.base.make_split(base_events)
    return {
        "validation": (split.train_end, split.validation_end),
        "old": (
            split.validation_end,
            baseline_old["event_time"].max() + pd.Timedelta(minutes=10),
        ),
        "recent": (
            pd.Timestamp(recent_manifest["start_time_utc"]),
            pd.Timestamp(recent_manifest["end_time_utc"]),
        ),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, baseline_old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (validation, baseline_old, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)

    print(json.dumps({"status": "build_market_events"}), flush=True)
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    market = v160._market_rows(events)
    manifest = json.loads(
        (MODULE_DIR / "data_recent" / "manifest_recent.json").read_text(encoding="utf-8")
    )
    ranges = _ranges(events, baseline_old, manifest)
    bases = {"validation": validation, "old": baseline_old, "recent": recent}
    market_predictions: dict[str, pd.DataFrame] = {}
    for segment, (start, end) in ranges.items():
        market_predictions[segment] = v160._market_predictions(market, start, end)
        market_predictions[segment].to_csv(
            RESULTS_DIR / f"market_predictions_{segment}_v161.csv",
            index=False,
            encoding="utf-8-sig",
        )

    validation_first, validation_second = v92._split_validation(validation)
    base_segments = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old": baseline_old,
        "recent": recent,
    }
    validation_market_first, validation_market_second = v92._split_validation(
        market_predictions["validation"]
    )
    candidate_segments = {
        "validation_first": (validation_first, validation_market_first),
        "validation_second": (validation_second, validation_market_second),
        "old": (baseline_old, market_predictions["old"]),
        "recent": (recent, market_predictions["recent"]),
    }

    candidate_stats: dict[str, dict] = {}
    baseline_stats: dict[str, dict] = {}
    for segment, (frame, market_frame) in candidate_segments.items():
        stats, audit = _strict_simulate(frame, market_frame)
        candidate_stats[segment] = stats
        audit.insert(0, "configuration", "retry_market_only_v161")
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v161.csv",
            index=False,
            encoding="utf-8-sig",
        )
        baseline_stats[segment] = v160._strict_simulate(frame)[0]

    segment_names = ("validation_first", "validation_second", "old", "recent")
    capacity_ok = all(
        float(candidate_stats[segment]["initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in segment_names
    )
    no_worse = all(
        int(candidate_stats[segment]["failed_campaigns"])
        <= int(baseline_stats[segment]["failed_campaigns"])
        and int(candidate_stats[segment]["incomplete_campaigns"])
        <= int(baseline_stats[segment]["incomplete_campaigns"])
        for segment in segment_names
    )
    strict_improvement = any(
        int(candidate_stats[segment]["failed_campaigns"])
        < int(baseline_stats[segment]["failed_campaigns"])
        for segment in segment_names
    )
    promoted = (
        "retry_market_only_v161"
        if capacity_ok and no_worse and strict_improvement
        else "baseline_v93"
    )

    rows: list[dict] = []
    for segment in segment_names:
        rows.append(
            {
                "configuration": "retry_market_only_v161",
                "segment": segment,
                **_public(candidate_stats[segment]),
            }
        )
        rows.append(
            {
                "configuration": "baseline_v93",
                "segment": segment,
                **_public(baseline_stats[segment]),
            }
        )
    frontier = pd.DataFrame(rows)
    frontier.to_csv(
        RESULTS_DIR / "market_retry_frontier_v161.csv",
        index=False,
        encoding="utf-8-sig",
    )
    report = [
        "# 严格10m市场共同方向补仓消融 V161",
        "",
        "初始单完全冻结V93；只有上一笔10m结算为错误后，补仓概率才固定混入20%市场共同方向模型。市场模型为V160的14天因果HistGB，未扫描任何参数。",
        "",
        f"外层保护：`{'PASS' if capacity_ok and no_worse and strict_improvement else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "严格执行仍是一槽一单、等待结算、初始1笔+最多4笔补仓。",
    ]
    (RESULTS_DIR / "REPORT_V161.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v161.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "base_weight": BASE_WEIGHT,
                "market_weight": MARKET_WEIGHT,
                "capacity_ok": capacity_ok,
                "no_worse": no_worse,
                "strict_improvement": strict_improvement,
                "promoted": promoted,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "promoted": promoted,
                "capacity_ok": capacity_ok,
                "no_worse": no_worse,
                "strict_improvement": strict_improvement,
                "candidate": {key: _public(value) for key, value in candidate_stats.items()},
                "baseline": {key: _public(value) for key, value in baseline_stats.items()},
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
