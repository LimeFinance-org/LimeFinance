#!/usr/bin/env python3
"""V137: causal, broad score-bin calibration for BTC/ETH candidate ranking.

V93's model probabilities, eligibility thresholds, same-direction gate, UTC
threshold schedule, current-direction retries, and exact five-attempt state
machine are frozen.  V137 changes only the ranking between BTCUSDT and ETHUSDT
when both are eligible in the same 10-minute slot.

The adjustment is intentionally low complexity: for each asset and one of
three broad V93 score bins, estimate a lagged rolling correctness rate from
previously settled base-model events.  A fixed Bayesian prior shrinks sparse
bins toward 50%, and a small predeclared blend moves the original score toward
that estimate.  The current event is excluded by shift(1); no result from a
future row can affect its rank.  Original p_correct is still used for all
eligibility thresholds, so the experiment cannot create extra signals by
lowering a gate.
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

import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v137"
TARGET_INITIAL_PER_DAY = 40.0
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
RETRY_THRESHOLD = 0.54

# Broad bins are fixed before reading any result.  They cover the eligible
# range without making a fine-grained reliability table that would overfit.
SCORE_BINS = (-np.inf, 0.56, 0.60, np.inf)
SCORE_BIN_NAMES = ("low", "mid", "high")
PRIOR_STRENGTH = 16.0
MIN_HISTORY = 12

# The only searched degrees of freedom are two long-ish causal windows and
# two small blend weights.  The baseline is always included as a control.
VARIANTS = (
    {"name": "baseline_v93", "window": None, "alpha": 0.0},
    {"name": "score_cal_w48_a025", "window": 48, "alpha": 0.25},
    {"name": "score_cal_w96_a025", "window": 96, "alpha": 0.25},
    {"name": "score_cal_w48_a050", "window": 48, "alpha": 0.50},
    {"name": "score_cal_w96_a050", "window": 96, "alpha": 0.50},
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
    keys = ["event_time", "symbol"]
    if combined.duplicated(keys).any():
        raise RuntimeError("duplicate base event keys")
    return validation, old_oos, recent, combined


def _history_table(combined: pd.DataFrame, window: int | None) -> pd.DataFrame:
    """Return lagged Bayesian reliability for each symbol and broad score bin."""

    keys = ["event_time", "symbol"]
    output = combined[keys + ["label", "predicted_label__blend_candidate", "p_correct__blend_candidate"]].copy()
    score = output["p_correct__blend_candidate"].astype(float)
    output["score_bin"] = pd.cut(
        score,
        bins=list(SCORE_BINS),
        labels=list(SCORE_BIN_NAMES),
        right=False,
    ).astype(object)
    correct = (
        output["predicted_label__blend_candidate"].astype(int)
        == output["label"].astype(int)
    ).astype(float)
    output["_correct"] = correct
    if window is None:
        output["calibrated_rate"] = np.nan
        output["history_count"] = np.nan
        return output[keys + ["score_bin", "calibrated_rate", "history_count"]]

    grouped = output.groupby(["symbol", "score_bin"], sort=False, observed=False)["_correct"]
    lagged_sum = grouped.transform(
        lambda series: series.shift(1).rolling(
            int(window), min_periods=1
        ).sum()
    )
    lagged_count = grouped.transform(
        lambda series: series.shift(1).rolling(
            int(window), min_periods=1
        ).count()
    )
    # The prior prevents sparse high-score bins from becoming extreme.  Do
    # not activate the correction until a fixed minimum number of prior rows
    # exists; otherwise the original model score is retained.
    posterior = (PRIOR_STRENGTH * 0.5 + lagged_sum) / (PRIOR_STRENGTH + lagged_count)
    output["calibrated_rate"] = posterior.where(lagged_count >= MIN_HISTORY, np.nan)
    output["history_count"] = lagged_count
    return output[keys + ["score_bin", "calibrated_rate", "history_count"]]


def _attach_variant_frame(
    frame: pd.DataFrame,
    history: pd.DataFrame,
    variant: dict,
) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = frame.merge(
        history[keys + ["score_bin", "calibrated_rate", "history_count"]],
        on=keys,
        how="left",
        validate="one_to_one",
    ).copy()
    base_score = output["p_correct__blend_candidate"].astype(float)
    calibrated_rate = output["calibrated_rate"].astype(float)
    alpha = float(variant["alpha"])
    output["rank_score__score_cal"] = np.where(
        np.isfinite(calibrated_rate),
        (1.0 - alpha) * base_score + alpha * calibrated_rate,
        base_score,
    )
    return output


def _candidate_indices(
    context: v92.v58.FastContext,
    score: np.ndarray,
    rank_score: np.ndarray,
    thresholds: np.ndarray,
) -> np.ndarray:
    gate = context.gate_mask(MODEL_NAME, GATE)
    result = np.full(context.n_times, -1, dtype=np.int32)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= thresholds[lo:hi])
            & np.isfinite(rank_score[lo:hi])
        )
        if len(eligible):
            result[time_index] = lo + int(
                eligible[np.argmax(rank_score[lo:hi][eligible])]
            )
    return result


def _initial_candidates_with_policy(prepared: dict) -> np.ndarray:
    context = prepared["context"]
    frame = prepared["frame"]
    score = prepared["scores"]
    rank_score = frame["rank_score__score_cal"].astype(float).to_numpy()
    symbols = context.symbols
    thresholds = np.asarray(
        [float(POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols],
        dtype=float,
    )
    for time_index, timestamp in enumerate(context.times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) != int(timestamp.hour // 4):
                continue
            row_mask = symbols[lo:hi] == str(adjustment["symbol"])
            thresholds[lo:hi][row_mask] += float(adjustment["delta"])
    return _candidate_indices(context, score, rank_score, thresholds)


def _prepare(frame: pd.DataFrame) -> dict:
    context = v92.v58.FastContext(frame)
    work = context.frame
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    rank_score = work["rank_score__score_cal"].astype(float).to_numpy()
    retry_thresholds = np.full(len(work), RETRY_THRESHOLD, dtype=float)
    prepared = {
        "frame": work,
        "context": context,
        "scores": score,
        "base_preds": work["predicted_label__blend_candidate"].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work["p_up__blend_candidate"].astype(float).to_numpy(),
        "retry_candidates": _candidate_indices(
            context, score, rank_score, retry_thresholds
        ),
        "days": v70._days(work),
    }
    prepared["initial_candidates"] = _initial_candidates_with_policy(prepared)
    return prepared


def _stats(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    prepared = _prepare(frame)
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
    keys = ["event_time", "symbol"]
    validation_first, validation_second = v92._split_validation(validation)
    rows: list[dict] = []
    audits: dict[str, dict[str, pd.DataFrame]] = {}
    histories = {
        variant["name"]: _history_table(combined, variant["window"])
        for variant in VARIANTS
    }

    for order, variant in enumerate(VARIANTS):
        history = histories[variant["name"]]
        variant_validation = _attach_variant_frame(validation, history, variant)
        variant_old = _attach_variant_frame(old_oos, history, variant)
        variant_recent = _attach_variant_frame(recent, history, variant)
        variant_first = variant_validation.merge(
            validation_first[keys], on=keys, how="inner", validate="one_to_one"
        )
        variant_second = variant_validation.merge(
            validation_second[keys], on=keys, how="inner", validate="one_to_one"
        )
        first, audit_first = _stats(variant_first)
        second, audit_second = _stats(variant_second)
        full, _ = _stats(variant_validation)
        old_stats, audit_old = _stats(variant_old)
        recent_stats, audit_recent = _stats(variant_recent)
        row = {
            "variant": variant["name"],
            "window": variant["window"],
            "alpha": variant["alpha"],
            "prior_strength": PRIOR_STRENGTH,
            "min_history": MIN_HISTORY,
            "score_bins": "[-inf,0.56),[0.56,0.60),[0.60,inf)",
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
    frontier.to_csv(
        RESULTS_DIR / "score_calibration_frontier_v137.csv",
        index=False,
        encoding="utf-8-sig",
    )
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[promoted][set_name].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{set_name}_v137.csv",
            index=False,
            encoding="utf-8-sig",
        )

    promoted_row = frontier[frontier["variant"].eq(promoted)].iloc[0]
    report = [
        "# 严格10m因果资产×分数档校准候选排序 V137",
        "",
        "V137冻结V93的原始p_correct资格门槛、同向门控、UTC门槛、当前方向补仓和最多5笔状态机；只用当前事件之前同资产、同宽分数档的基础模型结果，做带50%先验收缩的小幅排序校正。",
        "",
        f"验证选择：`{chosen['variant']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "分数档固定为 `<0.56`、`0.56–<0.60`、`>=0.60`；先验强度16、最低历史样本12；当前事件标签通过shift(1)排除。",
        "",
        "完整前沿：`score_calibration_frontier_v137.csv`；逐战役审计：`signal_audit_old_oos_v137.csv`、`signal_audit_recent_v137.csv`。",
        "",
        "只有两段容量均不低于40/天、旧OOS和最新窗口五连错均不增加且至少一个窗口严格减少时才替换V93；否则保留V93。",
    ]
    (RESULTS_DIR / "REPORT_V137.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v137.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "retry_threshold": RETRY_THRESHOLD,
                "score_bins": SCORE_BINS,
                "score_bin_names": SCORE_BIN_NAMES,
                "prior_strength": PRIOR_STRENGTH,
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
