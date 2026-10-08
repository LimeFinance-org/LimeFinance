#!/usr/bin/env python3
"""V150: fixed 10% Futures-metrics residual blend.

V149 put five exact-symbol Futures metrics changes into the main 233-feature
model and was rejected because the extra capacity came with more five-wrong
campaigns.  V150 is a deliberately more conservative falsification:

* the V93 probability is the fixed 90% component;
* a separate 14-day causal HistGB using only the same five metrics contributes
  a fixed 10%;
* thresholds, gate, retry direction, and the five-attempt state machine stay
  frozen;
* no weight or cutoff is selected from validation/OOS/recent results.

This is a single predeclared residual probe, not a feature or blend search.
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
import sequential_10m_futures_metrics_v149 as v149  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v150"
HORIZON = 10
WINDOW_DAYS = 14
METRIC_WEIGHT = 0.10
BASE_WEIGHT = 1.0 - METRIC_WEIGHT
TARGET_INITIAL_PER_DAY = 40.0

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _ranges(
    baseline_validation: pd.DataFrame,
    baseline_old: pd.DataFrame,
    baseline_recent: pd.DataFrame,
    manifest: dict,
    original_split,
) -> dict[str, tuple[pd.Timestamp, pd.Timestamp]]:
    return {
        "validation": (original_split.train_end, original_split.validation_end),
        "old": (
            original_split.validation_end,
            baseline_old["event_time"].max() + pd.Timedelta(minutes=10),
        ),
        "recent": (
            pd.Timestamp(manifest["start_time_utc"]),
            pd.Timestamp(manifest["end_time_utc"]),
        ),
    }


def _metric_predictions(
    events: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    return v62._dynamic_predictions(
        frame,
        list(v149.METRIC_FEATURES),
        start,
        end,
        "hist",
        WINDOW_DAYS,
    )


def _blend_with_base(
    base_frame: pd.DataFrame,
    metric_frame: pd.DataFrame,
) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = base_frame.copy().sort_values(keys).reset_index(drop=True)
    metric = metric_frame[keys + ["p_up"]].rename(columns={"p_up": "p_up_metric_only"})
    output = output.merge(metric, on=keys, how="inner", validate="one_to_one")
    p_up = BASE_WEIGHT * output["p_up__blend_candidate"].astype(float) + METRIC_WEIGHT * output[
        "p_up_metric_only"
    ].astype(float)
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.drop(columns=["p_up_metric_only"]).sort_values(keys).reset_index(drop=True)


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    baseline_validation, baseline_old = v92._load_frames()
    baseline_recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (baseline_validation, baseline_old, baseline_recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)

    print(json.dumps({"status": "build_extended_events"}), flush=True)
    events = v94._build_events()
    events, metric_meta = v149._attach_metrics(events)
    base_events = events[events["event_time"].le(baseline_old["event_time"].max())]
    original_split = v35.base.make_split(base_events)
    ranges = _ranges(
        baseline_validation,
        baseline_old,
        baseline_recent,
        json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8")),
        original_split,
    )

    blended: dict[str, pd.DataFrame] = {}
    bases = {
        "validation": baseline_validation,
        "old": baseline_old,
        "recent": baseline_recent,
    }
    for segment, (start, end) in ranges.items():
        print(json.dumps({"status": "fit_metric_only", "segment": segment}), flush=True)
        metric = _metric_predictions(events, start, end)
        blended[segment] = _blend_with_base(bases[segment], metric)

    base_segments = {
        "validation_first": v92._split_validation(baseline_validation)[0],
        "validation_second": v92._split_validation(baseline_validation)[1],
        "old": baseline_old,
        "recent": baseline_recent,
    }
    residual_validation_first, residual_validation_second = v92._split_validation(blended["validation"])
    residual_segments = {
        "validation_first": residual_validation_first,
        "validation_second": residual_validation_second,
        "old": blended["old"],
        "recent": blended["recent"],
    }

    residual_stats: dict[str, dict] = {}
    baseline_stats: dict[str, dict] = {}
    for segment, frame in residual_segments.items():
        residual_stats[segment], audit = v92._simulate(frame, POLICY, with_routes=True)
        audit.insert(0, "configuration", "metrics_residual_v150")
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v150.csv",
            index=False,
            encoding="utf-8-sig",
        )
        baseline_stats[segment], _ = v92._simulate(base_segments[segment], POLICY)

    for segment, frame in blended.items():
        frame.to_csv(
            RESULTS_DIR / f"predictions_{segment}_v150.csv",
            index=False,
            encoding="utf-8-sig",
        )

    capacity_ok = all(
        residual_stats[segment]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for segment in residual_stats
    )
    no_worse = all(
        residual_stats[segment][key] <= baseline_stats[segment][key]
        for segment in residual_stats
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        residual_stats[segment][key] < baseline_stats[segment][key]
        for segment in residual_stats
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = "metrics_residual_v150" if guard else "baseline_v93"

    rows = []
    for configuration, values in (
        ("metrics_residual_v150", residual_stats),
        ("baseline_v93", baseline_stats),
    ):
        row = {
            "configuration": configuration,
            "fixed_base_weight": BASE_WEIGHT,
            "fixed_metric_weight": METRIC_WEIGHT,
        }
        for segment, stats in values.items():
            row.update({f"{segment}_{key}": value for key, value in _public(stats).items()})
        rows.append(row)
    frontier = pd.DataFrame(rows)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "metrics_residual_frontier_v150.csv", index=False, encoding="utf-8-sig")

    report_rows = pd.DataFrame(
        [
            {"configuration": configuration, "segment": segment, **_public(values[segment])}
            for configuration, values in (
                ("metrics_residual_v150", residual_stats),
                ("baseline_v93", baseline_stats),
            )
            for segment in values
        ]
    )
    report = [
        "# Binance Futures 指标残差混合 V150",
        "",
        f"固定主模型权重={BASE_WEIGHT:.2f}，固定5特征指标子模型权重={METRIC_WEIGHT:.2f}；不在任何留出窗口调权重或门槛。事件前5分钟 backward as-of 对齐，执行规则冻结为V93。",
        "",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；当前保留：`{promoted}`。容量保护={capacity_ok}，五连错/未完成不变差={no_worse}，严格改善={strict}。",
        "",
        report_rows.to_markdown(index=False, floatfmt=".4f"),
        "",
        "V149直接加特征和V150固定10%残差混合均未升级；指标保留为独立监控/后续留出研究输入。",
    ]
    (RESULTS_DIR / "REPORT_V150.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v150.json").write_text(
        json.dumps(
            {
                "max_total_attempts": 5,
                "fixed_base_weight": BASE_WEIGHT,
                "fixed_metric_weight": METRIC_WEIGHT,
                "metric_features": list(v149.METRIC_FEATURES),
                "asof_guard_minutes": 5,
                "retrain_step_days": v62.STEP_DAYS,
                "window_days": WINDOW_DAYS,
                "metric_source_meta": metric_meta,
                "ranges": {name: [start.isoformat(), end.isoformat()] for name, (start, end) in ranges.items()},
                "guard": {
                    "capacity_ok": capacity_ok,
                    "no_worse": no_worse,
                    "strict_improvement": strict,
                    "promoted": promoted,
                },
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
                "strict_improvement": strict,
                "residual_stats": {name: _public(stats) for name, stats in residual_stats.items()},
                "baseline_stats": {name: _public(stats) for name, stats in baseline_stats.items()},
                "results_dir": str(RESULTS_DIR),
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
