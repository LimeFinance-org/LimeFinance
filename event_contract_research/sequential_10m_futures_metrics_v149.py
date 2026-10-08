#!/usr/bin/env python3
"""V149: fixed causal Binance Futures metrics increment probe.

The V93 execution policy is frozen.  This probe only asks whether a small,
predeclared set of exact-symbol Binance USD-M Futures metrics improves the
existing 10-minute direction model:

* ``sum_open_interest_value`` log changes over 30 minutes and 2 hours;
* top-trader, global-account and taker long/short-ratio log changes over
  30 minutes.

Metric snapshots are joined with ``event_time - 5 minutes`` using a backward
as-of join.  Therefore a metric snapshot at or after the event cannot enter a
signal.  The five-attempt, one-global-order state machine and V93 thresholds
are not changed, and no parameter is selected on old OOS or recent data.

The candidate is promoted only if every outer segment keeps >=40 initial
signals/day, does not increase five-wrong or incomplete campaigns, and has a
strict reduction somewhere.  Otherwise the baseline remains the operative
recommendation.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v149"
METRICS_DIR = MODULE_DIR / "data_futures_metrics" / "5m"
METRIC_SYMBOLS = ("BTCUSDT", "ETHUSDT")
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
WINDOW_DAYS = 14

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# This list is fixed before inspecting any V149 result.  It deliberately uses
# changes rather than a large collection of levels, so it is a narrow probe
# and not a new threshold/feature search.
METRIC_SPECS = (
    ("metrics_oi_value_log_delta_6", "sum_open_interest_value", 6),
    ("metrics_oi_value_log_delta_24", "sum_open_interest_value", 24),
    ("metrics_top_ls_log_delta_6", "count_toptrader_long_short_ratio", 6),
    ("metrics_global_ls_log_delta_6", "count_long_short_ratio", 6),
    ("metrics_taker_ls_log_delta_6", "sum_taker_long_short_vol_ratio", 6),
)
METRIC_FEATURES = tuple(spec[0] for spec in METRIC_SPECS)
BASE_FEATURES = tuple(v35.v21.FEATURE_COLUMNS)
FEATURES = list(dict.fromkeys([*BASE_FEATURES, *METRIC_FEATURES]))
RAW_METRIC_COLUMNS = tuple(spec[1] for spec in METRIC_SPECS)


def _read_metric_file(symbol: str) -> pd.DataFrame:
    """Read one exact USD-M symbol file; reject a ticker-mismatched file."""

    path = METRICS_DIR / f"{symbol}_metrics_5m.csv"
    if not path.exists():
        raise FileNotFoundError(path)
    usecols = ["create_time", "symbol", *dict.fromkeys(RAW_METRIC_COLUMNS)]
    frame = pd.read_csv(path, usecols=usecols)
    if frame["symbol"].astype(str).ne(symbol).any():
        raise RuntimeError(f"metrics symbol mismatch in {path}: expected {symbol}")
    frame["metrics_time"] = pd.to_datetime(frame.pop("create_time"), utc=True)
    frame = (
        frame.drop(columns=["symbol"])
        .sort_values("metrics_time")
        .drop_duplicates("metrics_time", keep="last")
        .reset_index(drop=True)
    )
    for column in RAW_METRIC_COLUMNS:
        values = pd.to_numeric(frame[column], errors="coerce")
        values = values.where(values > 0.0)
        log_values = np.log(values)
        for feature_name, source, lag in METRIC_SPECS:
            if source != column:
                continue
            frame[feature_name] = log_values - log_values.shift(lag)
    return frame[["metrics_time", *METRIC_FEATURES]]


def _attach_metrics(events: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """As-of join exact-symbol metric changes without forward information."""

    source = {symbol: _read_metric_file(symbol) for symbol in METRIC_SYMBOLS}
    pieces: list[pd.DataFrame] = []
    availability: dict[str, dict] = {}
    for symbol in METRIC_SYMBOLS:
        metric = source[symbol]
        availability[symbol] = {
            "rows": int(len(metric)),
            "start": metric["metrics_time"].min().isoformat(),
            "end": metric["metrics_time"].max().isoformat(),
        }
        part = events[events["symbol"].eq(symbol)].copy()
        part["event_time"] = pd.to_datetime(part["event_time"], utc=True)
        # The five-minute guard avoids treating a snapshot from the event's
        # own five-minute interval as already known to the signal.
        part["metrics_asof_time"] = part["event_time"] - pd.Timedelta(minutes=5)
        part = part.sort_values("metrics_asof_time")
        joined = pd.merge_asof(
            part,
            metric.sort_values("metrics_time"),
            left_on="metrics_asof_time",
            right_on="metrics_time",
            direction="backward",
            tolerance=pd.Timedelta(minutes=30),
        )
        joined["metrics_age_minutes"] = (
            joined["metrics_asof_time"] - joined["metrics_time"]
        ).dt.total_seconds() / 60.0
        pieces.append(joined)
    output = pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)
    missing = {
        feature: int(output[feature].isna().sum()) for feature in METRIC_FEATURES
    }
    availability["joined_events"] = int(len(output))
    availability["missing_feature_values"] = missing
    availability["latest_asof_time"] = output["metrics_asof_time"].max().isoformat()
    availability["latest_metric_time"] = output["metrics_time"].max().isoformat()
    return output, availability


def _dynamic_blend(
    events: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """Build the fixed 75% HistGB + 25% LGBM causal blend for one segment."""

    frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    hist = v62._dynamic_predictions(
        frame, FEATURES, start, end, "hist", WINDOW_DAYS
    )
    lgbm = v62._dynamic_predictions(
        frame, FEATURES, start, end, "lgbm", WINDOW_DAYS
    )
    keys = ["event_time", "symbol"]
    output = hist[keys + [
        "label", "future_return", "cross_return_diff_48", "p_up"
    ]].merge(
        lgbm[keys + ["p_up"]],
        on=keys,
        suffixes=("_hist", "_lgbm"),
        how="inner",
        validate="one_to_one",
    )
    p_up = 0.75 * output.pop("p_up_hist") + 0.25 * output.pop("p_up_lgbm")
    output["p_up__blend_candidate"] = p_up.astype(float)
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _public_stats(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _score_calibration(frame: pd.DataFrame, segment: str) -> pd.DataFrame:
    """Return simple, descriptive first-attempt score buckets."""

    score = pd.to_numeric(frame["p_correct__blend_candidate"], errors="coerce")
    work = frame.loc[score.notna(), ["event_time", "symbol", "label"]].copy()
    work["p_correct"] = score.loc[work.index].to_numpy()
    work["predicted_label"] = frame.loc[work.index, "predicted_label__blend_candidate"].astype(int).to_numpy()
    work["correct"] = work["predicted_label"].eq(work["label"].astype(int)).astype(int)
    bins = [0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 1.000001]
    work["p_correct_bucket"] = pd.cut(
        work["p_correct"], bins=bins, right=False, include_lowest=True
    ).astype(str)
    grouped = work.groupby("p_correct_bucket", observed=False)
    result = grouped.agg(
        signals=("correct", "size"),
        first_correct=("correct", "sum"),
        mean_p_correct=("p_correct", "mean"),
    ).reset_index()
    result["segment"] = segment
    result["first_accuracy"] = result["first_correct"] / result["signals"].clip(lower=1)
    return result[
        ["segment", "p_correct_bucket", "signals", "first_correct", "first_accuracy", "mean_p_correct"]
    ]


def _segment_ranges(
    validation: pd.DataFrame,
    old: pd.DataFrame,
    recent: pd.DataFrame,
    recent_manifest: dict,
    original_split,
) -> dict[str, tuple[pd.Timestamp, pd.Timestamp]]:
    """Use the original split and the independently downloaded recent range."""

    return {
        "validation": (
            original_split.train_end,
            original_split.validation_end,
        ),
        "old": (
            original_split.validation_end,
            old["event_time"].max() + pd.Timedelta(minutes=10),
        ),
        "recent": (
            pd.Timestamp(recent_manifest["start_time_utc"]),
            pd.Timestamp(recent_manifest["end_time_utc"]),
        ),
    }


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
    events, metric_meta = _attach_metrics(events)
    base_events = events[events["event_time"].le(baseline_old["event_time"].max())]
    original_split = v35.base.make_split(base_events)
    ranges = _segment_ranges(
        baseline_validation,
        baseline_old,
        baseline_recent,
        json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8")),
        original_split,
    )

    print(json.dumps({"status": "fit_validation"}), flush=True)
    metric_validation = _dynamic_blend(events, *ranges["validation"])
    print(json.dumps({"status": "fit_old"}), flush=True)
    metric_old = _dynamic_blend(events, *ranges["old"])
    print(json.dumps({"status": "fit_recent"}), flush=True)
    metric_recent = _dynamic_blend(events, *ranges["recent"])

    metric_validation_first, metric_validation_second = v92._split_validation(metric_validation)
    baseline_validation_first, baseline_validation_second = v92._split_validation(baseline_validation)
    metric_frames = {
        "validation_first": metric_validation_first,
        "validation_second": metric_validation_second,
        "old": metric_old,
        "recent": metric_recent,
    }
    baseline_frames = {
        "validation_first": baseline_validation_first,
        "validation_second": baseline_validation_second,
        "old": baseline_old,
        "recent": baseline_recent,
    }

    metric_stats: dict[str, dict] = {}
    baseline_stats: dict[str, dict] = {}
    calibration: list[pd.DataFrame] = []
    audits: dict[str, pd.DataFrame] = {}
    for segment in metric_frames:
        metric_stats[segment], audits[segment] = v92._simulate(
            metric_frames[segment], POLICY, with_routes=True
        )
        baseline_stats[segment], _ = v92._simulate(baseline_frames[segment], POLICY)
        calibration.append(_score_calibration(metric_frames[segment], segment))
        audits[segment].insert(0, "configuration", "futures_metrics_v149")
        audits[segment].to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v149.csv",
            index=False,
            encoding="utf-8-sig",
        )

    calibration_frame = pd.concat(calibration, ignore_index=True)
    calibration_frame.to_csv(
        RESULTS_DIR / "single_signal_calibration_v149.csv",
        index=False,
        encoding="utf-8-sig",
    )
    metric_validation.to_csv(
        RESULTS_DIR / "predictions_validation_v149.csv", index=False, encoding="utf-8-sig"
    )
    metric_old.to_csv(
        RESULTS_DIR / "predictions_old_v149.csv", index=False, encoding="utf-8-sig"
    )
    metric_recent.to_csv(
        RESULTS_DIR / "predictions_recent_v149.csv", index=False, encoding="utf-8-sig"
    )

    capacity_ok = all(
        metric_stats[segment]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for segment in metric_stats
    )
    no_worse = all(
        metric_stats[segment][key] <= baseline_stats[segment][key]
        for segment in metric_stats
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        metric_stats[segment][key] < baseline_stats[segment][key]
        for segment in metric_stats
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = "futures_metrics_v149" if guard else "baseline_v93"

    rows: list[dict] = []
    for configuration, values in (
        ("futures_metrics_v149", metric_stats),
        ("baseline_v93", baseline_stats),
    ):
        row = {
            "configuration": configuration,
            "selected_without_oos_tuning": int(configuration == "futures_metrics_v149"),
        }
        for segment, stats in values.items():
            row.update({f"{segment}_{key}": value for key, value in _public_stats(stats).items()})
        rows.append(row)
    frontier = pd.DataFrame(rows)
    frontier["promoted"] = frontier["configuration"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / "futures_metrics_frontier_v149.csv",
        index=False,
        encoding="utf-8-sig",
    )

    report_rows = pd.DataFrame(
        [
            {"configuration": config, "segment": segment, **_public_stats(values[segment])}
            for config, values in (
                ("futures_metrics_v149", metric_stats),
                ("baseline_v93", baseline_stats),
            )
            for segment in values
        ]
    )
    report = [
        "# Binance Futures 5分钟因果增量探针 V149",
        "",
        "仅加入 exact symbol 的 Binance USD-M Futures 5分钟归档指标；事件时间向前保留5分钟再 backward as-of 对齐。V93门槛、同向门控、补仓方向和最多5笔总尝试全部冻结。",
        "",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；当前保留：`{promoted}`。容量保护={capacity_ok}，五连错/未完成不变差={no_worse}，严格改善={strict}。",
        "",
        report_rows.to_markdown(index=False, floatfmt=".4f"),
        "",
        "单信号准确率按模型 p_correct 分桶的描述性审计：`single_signal_calibration_v149.csv`。逐战役审计：`signal_audit_*_v149.csv`。",
        "",
        "指标文件缺少 2026-08-17 日归档；该日期的缺失值由训练期中位数处理，未用未来数据补齐。",
        "",
        "该探针未在 OOS 或近期窗口调参；外层不同时通过时不升级，不能据此承诺未来五笔内100%命中。",
    ]
    (RESULTS_DIR / "REPORT_V149.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v149.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "target_initial_signals_per_day": TARGET_INITIAL_PER_DAY,
                "frozen_policy": POLICY,
                "base_feature_count": len(BASE_FEATURES),
                "metric_features": list(METRIC_FEATURES),
                "metric_specs": [list(spec) for spec in METRIC_SPECS],
                "asof_guard_minutes": 5,
                "asof_tolerance_minutes": 30,
                "retrain_step_days": v62.STEP_DAYS,
                "window_days": WINDOW_DAYS,
                "metric_source": str(METRICS_DIR),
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
                "metric_stats": {
                    name: _public_stats(stats) for name, stats in metric_stats.items()
                },
                "baseline_stats": {
                    name: _public_stats(stats) for name, stats in baseline_stats.items()
                },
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
