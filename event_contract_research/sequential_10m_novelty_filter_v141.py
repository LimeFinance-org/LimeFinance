#!/usr/bin/env python3
"""V141: unsupervised causal novelty filter for initial candidates.

V93's probabilities, eligibility thresholds, consensus gate, retry candidate,
retry direction, and five-attempt state machine are frozen.  This probe only
removes an initial candidate when several broad, current-bar regime features
are simultaneously outside their own asset's trailing 10th--90th percentile
range.  The ranges use only prior rows (shift(1)); no labels or failure flags
are used to construct the filter.

The feature set and percentile thresholds are fixed up front as a deliberately
small structural novelty check.  A signal is not removed because of one noisy
feature, and no feature-specific cutoff is fitted to the failure sample.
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

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v141"
TARGET_INITIAL_PER_DAY = 40.0
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# These are generic regime descriptors, not failure-selected cutoffs.
NOVELTY_FEATURES = (
    "tech_return_kurt_24",
    "tech_direction_run",
    "tech_vol_ratio_24_96",
    "cross_relative_vol_6",
)
LOW_QUANTILE = 0.10
HIGH_QUANTILE = 0.90
MIN_HISTORY = 72
VARIANTS = (
    {"name": "baseline_v93", "window": None, "max_extreme_features": None},
    {"name": "novelty_ge2_w288", "window": 288, "max_extreme_features": 1},
    {"name": "novelty_ge2_w576", "window": 576, "max_extreme_features": 1},
    {"name": "novelty_ge3_w288", "window": 288, "max_extreme_features": 2},
    {"name": "novelty_ge3_w576", "window": 576, "max_extreme_features": 2},
)


def _load_frames() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    validation, old_oos = v92._load_frames()
    recent = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    recent["event_time"] = pd.to_datetime(recent["event_time"], utc=True)
    combined = pd.concat([validation, old_oos, recent], ignore_index=True, sort=False)
    combined["event_time"] = pd.to_datetime(combined["event_time"], utc=True)
    combined = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    missing = [feature for feature in NOVELTY_FEATURES if feature not in events.columns]
    if missing:
        raise RuntimeError(f"missing novelty features: {missing}")
    features = events[["event_time", "symbol", *NOVELTY_FEATURES]].copy()
    combined = combined.merge(
        features,
        on=["event_time", "symbol"],
        how="left",
        validate="one_to_one",
    )
    if combined[list(NOVELTY_FEATURES)].isna().all(axis=None):
        raise RuntimeError("all novelty features are missing")
    return validation, old_oos, recent, combined


def _novelty_table(combined: pd.DataFrame, window: int | None) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = combined[keys].copy()
    if window is None:
        output["novelty_count"] = 0.0
        return output

    extreme_columns: list[pd.Series] = []
    for feature in NOVELTY_FEATURES:
        values = pd.to_numeric(combined[feature], errors="coerce")
        grouped = combined.assign(_value=values).groupby("symbol", sort=False)["_value"]
        low = grouped.transform(
            lambda series: series.shift(1).rolling(
                int(window), min_periods=MIN_HISTORY
            ).quantile(LOW_QUANTILE)
        )
        high = grouped.transform(
            lambda series: series.shift(1).rolling(
                int(window), min_periods=MIN_HISTORY
            ).quantile(HIGH_QUANTILE)
        )
        extreme_columns.append(
            values.notna() & low.notna() & high.notna() & ((values < low) | (values > high))
        )
    output["novelty_count"] = pd.concat(extreme_columns, axis=1).sum(axis=1).astype(float)
    return output


def _initial_candidates(prepared: dict, max_extreme_features: int | None) -> np.ndarray:
    context = prepared["context"]
    frame = context.frame
    scores = prepared["scores"]
    gate = context.gate_mask(MODEL_NAME, GATE)
    novelty = frame["novelty_count"].astype(float).to_numpy()
    symbols = context.symbols
    base_thresholds = np.asarray(
        [float(POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols],
        dtype=float,
    )
    output = np.full(context.n_times, -1, dtype=np.int32)
    for time_index, timestamp in enumerate(context.times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = base_thresholds[lo:hi].copy()
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) != int(timestamp.hour // 4):
                continue
            row_thresholds[
                symbols[lo:hi] == str(adjustment["symbol"])
            ] += float(adjustment["delta"])
        eligible = (
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= row_thresholds)
        )
        if max_extreme_features is not None:
            eligible &= np.isfinite(novelty[lo:hi]) & (
                novelty[lo:hi] <= float(max_extreme_features)
            )
        indices = np.flatnonzero(eligible)
        if len(indices):
            output[time_index] = lo + int(indices[np.argmax(scores[lo:hi][indices])])
    return output


def _stats(frame: pd.DataFrame, max_extreme_features: int | None) -> tuple[dict, pd.DataFrame]:
    context = v92.v58.FastContext(frame)
    work = context.frame
    scores = work["p_correct__blend_candidate"].astype(float).to_numpy()
    prepared = {
        "frame": work,
        "context": context,
        "scores": scores,
        "base_preds": work["predicted_label__blend_candidate"].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work["p_up__blend_candidate"].astype(float).to_numpy(),
        "initial_candidates": None,
        "retry_candidates": context.candidate_indices(MODEL_NAME, GATE, 0.54),
        "days": v70._days(work),
    }
    prepared["initial_candidates"] = _initial_candidates(prepared, max_extreme_features)
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _select(frontier: pd.DataFrame) -> pd.Series:
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool["validation_worst_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    pool["validation_sum_failures"] = pool[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    return pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_full_first_accuracy",
            "validation_full_recovery_stake_pnl",
            "variant_order",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos, recent, combined = _load_frames()
    validation_first, validation_second = v92._split_validation(validation)
    all_history = {
        variant["name"]: _novelty_table(combined, variant["window"])
        for variant in VARIANTS
    }
    keys = ["event_time", "symbol"]
    rows: list[dict] = []
    audits: dict[str, dict[str, pd.DataFrame]] = {}
    for order, variant in enumerate(VARIANTS):
        history = all_history[variant["name"]]
        attached = {}
        for name, frame in (
            ("validation", validation),
            ("old_oos", old_oos),
            ("recent", recent),
        ):
            attached[name] = frame.merge(
                history,
                on=keys,
                how="left",
                validate="one_to_one",
            )
        val = attached["validation"]
        val_first = val.merge(validation_first[keys], on=keys, how="inner", validate="one_to_one")
        val_second = val.merge(validation_second[keys], on=keys, how="inner", validate="one_to_one")
        first, audit_first = _stats(val_first, variant["max_extreme_features"])
        second, audit_second = _stats(val_second, variant["max_extreme_features"])
        full, _ = _stats(val, variant["max_extreme_features"])
        old_stats, audit_old = _stats(attached["old_oos"], variant["max_extreme_features"])
        recent_stats, audit_recent = _stats(attached["recent"], variant["max_extreme_features"])
        row = {
            "variant": variant["name"],
            "window": variant["window"],
            "max_extreme_features": variant["max_extreme_features"],
            "feature_count": len(NOVELTY_FEATURES),
            "low_quantile": LOW_QUANTILE,
            "high_quantile": HIGH_QUANTILE,
            "min_history": MIN_HISTORY,
            "novelty_features": ",".join(NOVELTY_FEATURES),
            "variant_order": order,
            **_prefix("validation_first", first),
            **_prefix("validation_second", second),
            **_prefix("validation_full", full),
            **_prefix("old_oos", old_stats),
            **_prefix("recent", recent_stats),
        }
        rows.append(row)
        audits[variant["name"]] = {
            "validation_first": audit_first,
            "validation_second": audit_second,
            "old_oos": audit_old,
            "recent": audit_recent,
        }
        print(
            json.dumps(
                {
                    "variant": variant["name"],
                    "old_per_day": row["old_oos_initial_signals_per_day"],
                    "old_failures": row["old_oos_failed_campaigns"],
                    "recent_per_day": row["recent_initial_signals_per_day"],
                    "recent_failures": row["recent_failed_campaigns"],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    chosen = _select(frontier)
    baseline = frontier[frontier["variant"].eq("baseline_v93")].iloc[0]
    guard = bool(
        float(chosen["old_oos_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and float(chosen["recent_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        and int(chosen["old_oos_failed_campaigns"]) <= int(baseline["old_oos_failed_campaigns"])
        and int(chosen["recent_failed_campaigns"]) <= int(baseline["recent_failed_campaigns"])
        and (
            int(chosen["old_oos_failed_campaigns"]) < int(baseline["old_oos_failed_campaigns"])
            or int(chosen["recent_failed_campaigns"]) < int(baseline["recent_failed_campaigns"])
        )
    )
    promoted = str(chosen["variant"]) if guard else "baseline_v93"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].eq(promoted).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "novelty_filter_frontier_v141.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[promoted][set_name].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v141.csv", index=False, encoding="utf-8-sig")

    promoted_row = frontier[frontier["variant"].eq(promoted)].iloc[0]
    report = [
        "# 严格10m无标签滚动新颖度首单过滤 V141",
        "",
        "V141冻结V93模型、原始门槛、同向门控、UTC门槛、补仓方向和最多5笔状态机；只对首单候选增加无标签滚动新颖度过滤。",
        "",
        f"验证选择：`{chosen['variant']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"固定特征：{', '.join(NOVELTY_FEATURES)}；每个资产使用过去窗口的10%/90%分位数，至少{MIN_HISTORY}个历史观测；只在至少2或3个特征同时越界时跳过首单。",
        "",
        "完整前沿：`novelty_filter_frontier_v141.csv`；逐战役审计：`signal_audit_old_oos_v141.csv`、`signal_audit_recent_v141.csv`。",
        "",
        "只有两段容量均不低于40/天、旧OOS和最新窗口五连错均不增加且至少一个窗口严格减少时才替换V93；否则保留V93。",
    ]
    (RESULTS_DIR / "REPORT_V141.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v141.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "novelty_features": NOVELTY_FEATURES,
                "low_quantile": LOW_QUANTILE,
                "high_quantile": HIGH_QUANTILE,
                "min_history": MIN_HISTORY,
                "variants": list(VARIANTS),
                "selected_on_validation": str(chosen["variant"]),
                "passed_holdout_guard": guard,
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
                "selected": str(chosen["variant"]),
                "guard_pass": guard,
                "promoted": promoted,
                "old_failures": int(promoted_row["old_oos_failed_campaigns"]),
                "recent_failures": int(promoted_row["recent_failed_campaigns"]),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
