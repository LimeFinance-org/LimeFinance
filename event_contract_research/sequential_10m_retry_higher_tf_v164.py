#!/usr/bin/env python3
"""V164: higher-timeframe probabilities only after a 10m loss.

Initial signals are exactly V93.  After a settled 10m loss, the selected 10m
retry candidate's probability is fixed to 80% 10m + 10% 30m + 10% 60m.  The
order is still a 10m order; longer horizons are never executed.  The strict
V156 controller supplies the one-order/settlement semantics.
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

import sequential_10m_cross_horizon_retry_v156 as v156  # noqa: E402
import sequential_10m_higher_tf_feature_v163 as v163  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v164"
BASE_WEIGHT = 0.80
AUX_WEIGHT = 0.10
HORIZON = 10
TARGET_INITIAL_PER_DAY = 40.0
POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _empty_auxiliary() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "event_time", "symbol", "horizon_minutes", "label", "p_up",
            "p_correct", "predicted_label", "direction", "future_return",
        ]
    )


def _auxiliary_map(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> dict[tuple[pd.Timestamp, str], tuple[float, float]]:
    parts = []
    for horizon in (30, 60):
        frame = v163._live_aux_predictions(events, horizon, start, end)
        frame = frame.rename(columns={"p_up": f"p_up_{horizon}"})
        parts.append(frame)
    aux = parts[0].merge(parts[1], on=["event_time", "symbol"], how="outer")
    aux = aux.sort_values(["symbol", "event_time"]).reset_index(drop=True)
    for column in ("p_up_30", "p_up_60"):
        aux[column] = aux.groupby("symbol", sort=False)[column].ffill()
    aux = aux.dropna(subset=["p_up_30", "p_up_60"])
    return {
        (pd.Timestamp(row.event_time), str(row.symbol)): (
            float(row.p_up_30), float(row.p_up_60)
        )
        for row in aux.itertuples(index=False)
    }


def _simulate(frame: pd.DataFrame, auxiliary: dict[tuple[pd.Timestamp, str], tuple[float, float]]):
    original_candidate_maps = v156._candidate_maps

    def candidate_maps(target, aux, policy, aux_threshold, mode):
        initial, retry, times = original_candidate_maps(
            target, aux, policy, 0.54, "baseline_10m"
        )
        if mode != "retry_higher_tf_v164":
            return initial, retry, times
        updated = {}
        for event_time, row in retry.items():
            item = row.copy()
            key = (pd.Timestamp(event_time), str(row["symbol"]))
            scores = auxiliary.get(key)
            if scores is not None:
                p30, p60 = scores
                p_up = BASE_WEIGHT * float(row["p_up"]) + AUX_WEIGHT * p30 + AUX_WEIGHT * p60
                item["p_up"] = p_up
                item["p_correct"] = max(p_up, 1.0 - p_up)
                item["predicted_label"] = int(p_up >= 0.5)
                item["direction"] = "UP" if p_up >= 0.5 else "DOWN"
            updated[event_time] = item
        return initial, updated, times

    v156._candidate_maps = candidate_maps
    try:
        v156._MAP_CACHE.clear()
        return v156._simulate(
            frame,
            _empty_auxiliary(),
            POLICY,
            0.54,
            "retry_higher_tf_v164",
            with_routes=True,
        )
    finally:
        v156._candidate_maps = original_candidate_maps
        v156._MAP_CACHE.clear()


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"])
    for frame in (validation, old_oos, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    events = v156._build_auxiliary_events()
    aux_map = _auxiliary_map(
        events,
        validation["event_time"].min(),
        pd.Timestamp(recent_meta["end_time_utc"]),
    )
    validation_first, validation_second = v92._split_validation(validation)
    segments = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old_oos": old_oos,
        "recent": recent,
    }
    rows = []
    audits = {}
    for segment, frame in segments.items():
        candidate_stats, audit = _simulate(frame, aux_map)
        baseline_stats, _ = v156._simulate(frame, _empty_auxiliary(), POLICY, 0.54, "baseline_10m")
        rows.append({
            "configuration": "retry_higher_tf_v164",
            "segment": segment,
            **_public(candidate_stats),
            **{f"baseline_{key}": value for key, value in _public(baseline_stats).items()},
        })
        audits[segment] = audit

    comparison = pd.DataFrame(rows)
    no_worse = all(
        row["failed_campaigns"] <= row["baseline_failed_campaigns"]
        and row["incomplete_campaigns"] <= row["baseline_incomplete_campaigns"]
        for _, row in comparison.iterrows()
    )
    strict_improvement = any(
        row["failed_campaigns"] < row["baseline_failed_campaigns"]
        for _, row in comparison.iterrows()
    )
    capacity_ok = bool(
        comparison["initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all()
    )
    promoted = "retry_higher_tf_v164" if capacity_ok and no_worse and strict_improvement else "baseline_v93"
    comparison.to_csv(RESULTS_DIR / "retry_higher_tf_frontier_v164.csv", index=False, encoding="utf-8-sig")
    for segment, audit in audits.items():
        audit.insert(0, "configuration", "retry_higher_tf_v164")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{segment}_v164.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m高周期补仓概率探针 V164",
        "",
        "初始信号完全冻结V93；只在上一笔10m结算错误后，将当前10m补仓概率固定混入10% 30m + 10% 60m模型概率。30m/60m不下单。",
        f"外层保护：容量={capacity_ok}；失败/未完成不变差={no_worse}；严格改善={strict_improvement}；实际保留：`{promoted}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "所有补仓仍为10m、一槽一单、等待结算、最多4次补仓。",
    ]
    (RESULTS_DIR / "REPORT_V164.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v164.json").write_text(
        json.dumps(
            {
                "horizon_minutes_executed": HORIZON,
                "auxiliary_horizons": [30, 60],
                "base_weight": BASE_WEIGHT,
                "aux_weight_each": AUX_WEIGHT,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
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
    print(json.dumps({"status": "PASS", "capacity_ok": capacity_ok, "no_worse": no_worse, "strict_improvement": strict_improvement, "promoted": promoted, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
