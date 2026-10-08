#!/usr/bin/env python3
"""V136: causal asset-reliability adjustment for candidate ranking.

V93's probability, eligibility thresholds, same-direction gate, current
direction, and five-attempt state machine are frozen.  This probe changes
only the tie-breaking/ranking score between BTCUSDT and ETHUSDT candidates.
For each asset, it computes a lagged rolling hit rate of the unmodified V93
model direction and adds a small predeclared reliability adjustment to
``p_correct``.  Eligibility still uses the original V93 score and thresholds,
so this experiment cannot manufacture extra signals by lowering a gate.

The rate is calculated on the combined chronological validation/old/recent
feature frames with a one-row per-symbol lag.  Therefore the current event's
label is never used to rank its candidate.  Only a tiny set of windows and
adjustment strengths is tested; old OOS and the recent window are guards.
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


RESULTS_DIR = MODULE_DIR / "results_v136"
TARGET_INITIAL_PER_DAY = 40.0
MODEL_NAME = "blend_candidate"
GATE = "symbol_same_direction"
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
RETRY_THRESHOLD = 0.54

# Predeclared before any result is loaded.  beta is an additive score shift:
# a 0.50/0.60 rolling hit-rate difference contributes only 0.005/0.010 when
# beta=0.10.  The original p_correct remains the eligibility score.
VARIANTS = (
    {"name": "baseline_v93", "window": None, "beta": 0.0},
    {"name": "asset_rate_w24_b010", "window": 24, "beta": 0.10},
    {"name": "asset_rate_w48_b010", "window": 48, "beta": 0.10},
    {"name": "asset_rate_w96_b010", "window": 96, "beta": 0.10},
    {"name": "asset_rate_w144_b010", "window": 144, "beta": 0.10},
    {"name": "asset_rate_w48_b020", "window": 48, "beta": 0.20},
    {"name": "asset_rate_w96_b020", "window": 96, "beta": 0.20},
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


def _with_lagged_rates(combined: pd.DataFrame, window: int | None) -> pd.DataFrame:
    output = combined[["event_time", "symbol", "label", "predicted_label__blend_candidate"]].copy()
    if window is None:
        output["asset_rate"] = np.nan
        return output
    correct = (
        output["predicted_label__blend_candidate"].astype(int)
        == output["label"].astype(int)
    ).astype(float)
    output["_base_correct"] = correct
    output["asset_rate"] = output.groupby("symbol", sort=False)["_base_correct"].transform(
        lambda series: series.shift(1).rolling(int(window), min_periods=max(12, int(window // 3))).mean()
    )
    return output.drop(columns=["_base_correct"])


def _attach_variant_frame(
    frame: pd.DataFrame,
    rates: pd.DataFrame,
    variant: dict,
) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = frame.merge(
        rates[keys + ["asset_rate"]],
        on=keys,
        how="left",
        validate="one_to_one",
    ).copy()
    base_score = output["p_correct__blend_candidate"].astype(float)
    rate = output["asset_rate"].astype(float)
    adjustment = float(variant["beta"]) * (rate - 0.5)
    output["rank_score__asset_rate"] = np.where(
        np.isfinite(adjustment), base_score + adjustment, base_score
    )
    return output


def _candidate_indices(
    context: v92.v58.FastContext,
    score: np.ndarray,
    rank_score: np.ndarray,
    threshold: float,
) -> np.ndarray:
    gate = context.gate_mask(MODEL_NAME, GATE)
    result = np.full(context.n_times, -1, dtype=np.int32)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= float(threshold))
            & np.isfinite(rank_score[lo:hi])
        )
        if len(eligible):
            result[time_index] = lo + int(np.argmax(rank_score[lo:hi][eligible]))
            # np.argmax above is relative to eligible; retain the row index.
            result[time_index] = lo + int(eligible[np.argmax(rank_score[lo:hi][eligible])])
    return result


def _prepare(frame: pd.DataFrame, variant: dict) -> dict:
    context = v92.v58.FastContext(frame)
    work = context.frame
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    rank_score = work["rank_score__asset_rate"].astype(float).to_numpy()
    return {
        "frame": work,
        "context": context,
        "scores": score,
        "base_preds": work["predicted_label__blend_candidate"].astype(int).to_numpy(),
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work["p_up__blend_candidate"].astype(float).to_numpy(),
        "initial_candidates": _candidate_indices(
            context, score, rank_score, float(POLICY["initial_thresholds"]["BTCUSDT"])
        ),
        "retry_candidates": _candidate_indices(context, score, rank_score, RETRY_THRESHOLD),
        "days": v70._days(work),
    }


def _initial_candidates_with_policy(prepared: dict, variant: dict) -> np.ndarray:
    context = prepared["context"]
    score = prepared["scores"]
    rank_score = prepared["frame"]["rank_score__asset_rate"].astype(float).to_numpy()
    symbols = context.symbols
    gate = context.gate_mask(MODEL_NAME, GATE)
    output = np.full(context.n_times, -1, dtype=np.int32)
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        thresholds = np.asarray(
            [float(POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= thresholds)
            & np.isfinite(rank_score[lo:hi])
        )
        if len(eligible):
            output[time_index] = lo + int(eligible[np.argmax(rank_score[lo:hi][eligible])])
    return output


def _stats(frame: pd.DataFrame, variant: dict) -> tuple[dict, pd.DataFrame]:
    prepared = _prepare(frame, variant)
    prepared["initial_candidates"] = _initial_candidates_with_policy(prepared, variant)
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
    rows: list[dict] = []
    audits: dict[str, dict[str, pd.DataFrame]] = {}

    validation_first, validation_second = v92._split_validation(validation)
    for order, variant in enumerate(VARIANTS):
        rates = _with_lagged_rates(combined, variant["window"])
        variant_validation = _attach_variant_frame(validation, rates, variant)
        variant_old = _attach_variant_frame(old_oos, rates, variant)
        variant_recent = _attach_variant_frame(recent, rates, variant)
        variant_first = variant_validation.merge(
            validation_first[keys], on=keys, how="inner", validate="one_to_one"
        )
        variant_second = variant_validation.merge(
            validation_second[keys], on=keys, how="inner", validate="one_to_one"
        )
        first, audit_first = _stats(variant_first, variant)
        second, audit_second = _stats(variant_second, variant)
        full, _ = _stats(variant_validation, variant)
        old_stats, audit_old = _stats(variant_old, variant)
        recent_stats, audit_recent = _stats(variant_recent, variant)
        row = {
            "variant": variant["name"],
            "window": variant["window"],
            "beta": variant["beta"],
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
    frontier.to_csv(RESULTS_DIR / "asset_rate_rank_frontier_v136.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[promoted][set_name].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v136.csv", index=False, encoding="utf-8-sig")

    promoted_row = frontier[frontier["variant"].eq(promoted)].iloc[0]
    report = [
        "# 严格10m因果资产命中率候选排序校正 V136",
        "",
        "V136冻结V93的原始p_correct资格门槛、同向门控、UTC门槛、当前方向补仓和最多5笔状态机；只用每个资产此前已完成事件的滞后滚动基础命中率，对BTC/ETH候选排序分数做小幅校正。该校正不降低原始门槛，因此不人为增加信号数量。",
        "",
        f"validation选择：`{chosen['variant']}`；旧OOS/最新窗口保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([promoted_row]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`asset_rate_rank_frontier_v136.csv`；逐战役审计：`signal_audit_old_oos_v136.csv`、`signal_audit_recent_v136.csv`。",
        "",
        "只有两段容量均不低于40/天、旧OOS和最新窗口五连错均不增加且至少一个窗口严格减少时才替换V93；否则保留V93。",
    ]
    (RESULTS_DIR / "REPORT_V136.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v136.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "retry_threshold": RETRY_THRESHOLD,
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
