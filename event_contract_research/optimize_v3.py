#!/usr/bin/env python3
"""Strict five-total-attempt optimization and exposure audit.

The previous V2 convention was one initial attempt plus five top-ups
(six total attempts).  This pass uses one initial attempt plus at most four
top-ups (five total attempts), and selects probability thresholds using the
validation-period result of that capped recovery schedule.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
ROOT = MODULE_DIR.parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v2 as v2  # noqa: E402


base = v2.base
RESULTS_DIR = MODULE_DIR / "results_v3"
THRESHOLDS = v2.THRESHOLDS
VALIDATION_SIGNAL_BUFFER_PER_DAY = 60.0
MAX_TOPUPS = 4
MAX_ATTEMPTS = MAX_TOPUPS + 1


def recovery_schedule(odds: float, max_attempts: int = MAX_ATTEMPTS) -> list[dict]:
    """Return the equal-recovery stake schedule and worst-case exposure."""
    cumulative_loss = 0.0
    rows: list[dict] = []
    for attempt in range(1, max_attempts + 1):
        stake = 1.0 if attempt == 1 else (cumulative_loss + 1.0) / odds
        rows.append(
            {
                "attempt": attempt,
                "topups_before_attempt": attempt - 1,
                "stake_units": stake,
                "total_exposure_if_reached": cumulative_loss + stake,
                "net_if_win": -cumulative_loss + stake * odds,
            }
        )
        cumulative_loss += stake
    return rows


def max_exposure(odds: float, max_attempts: int = MAX_ATTEMPTS) -> float:
    return float(recovery_schedule(odds, max_attempts)[-1]["total_exposure_if_reached"])


def make_recovery_rows_limit(
    signals: pd.DataFrame,
    all_events: pd.DataFrame,
    max_attempts: int = MAX_ATTEMPTS,
) -> pd.DataFrame:
    """Expand each selected signal into at most ``max_attempts`` outcomes."""
    rows: list[dict] = []
    all_grouped = {
        (symbol, horizon): frame.sort_values("event_time").reset_index(drop=True)
        for (symbol, horizon), frame in all_events.groupby(
            ["symbol", "horizon_minutes"], sort=False
        )
    }
    signal_grouped = {
        (symbol, horizon): frame.sort_values("event_time").reset_index(drop=True)
        for (symbol, horizon), frame in signals.groupby(
            ["symbol", "horizon_minutes"], sort=False
        )
    }
    for (symbol, horizon), signal_frame in signal_grouped.items():
        frame = all_grouped[(symbol, horizon)]
        timestamps = frame["event_time"].tolist()
        position = {timestamp: i for i, timestamp in enumerate(timestamps)}
        odds = float(base.ODDS[horizon])
        worst_exposure = max_exposure(odds, max_attempts)
        for _, signal in signal_frame.iterrows():
            signal_position = position.get(signal["event_time"])
            if signal_position is None:
                continue
            direction_label = int(signal["predicted_label"])
            remaining_events = len(frame) - signal_position
            available_attempts = min(max_attempts, remaining_events)
            complete_window = remaining_events >= max_attempts
            success = False
            first_correct = False
            attempts_used = available_attempts
            equal_stake_pnl = 0.0
            for attempt_index in range(available_attempts):
                actual = int(frame.iloc[signal_position + attempt_index]["label"])
                correct = actual == direction_label
                equal_stake_pnl += odds if correct else -1.0
                if correct:
                    first_correct = attempt_index == 0
                    success = True
                    attempts_used = attempt_index + 1
                    break

            campaign_success = int(success) if complete_window else np.nan
            campaign_loss = int(not success) if complete_window else np.nan
            topups_used = attempts_used - 1 if complete_window or success else np.nan
            if complete_window:
                recovery_pnl = 1.0 if success else -worst_exposure
            else:
                recovery_pnl = np.nan
            rows.append(
                {
                    "signal_id": f"{symbol}_{horizon}_{signal['event_time'].isoformat()}",
                    "event_time": signal["event_time"],
                    "settlement_time_initial": signal["event_time"]
                    + pd.Timedelta(minutes=horizon),
                    "symbol": symbol,
                    "horizon_minutes": horizon,
                    "odds": odds,
                    "direction": signal["direction"],
                    "p_up": signal["p_up"],
                    "p_correct": signal["p_correct"],
                    "probability_bucket": signal["probability_bucket"],
                    "validation_bucket_accuracy": signal.get(
                        "validation_bucket_accuracy", np.nan
                    ),
                    "expected_edge": signal["p_correct"] * odds - (1.0 - signal["p_correct"]),
                    "first_correct": int(first_correct),
                    "first_attempt_equal_stake_pnl": odds if first_correct else -1.0,
                    "recovery_window_complete": int(complete_window),
                    "recovery_available_attempts": available_attempts,
                    "campaign_success_within_5_total_attempts": campaign_success,
                    "campaign_loss_after_5_total_attempts": campaign_loss,
                    "topups_used": topups_used,
                    "attempts_used": attempts_used,
                    "equal_stake_campaign_pnl": equal_stake_pnl if complete_window else np.nan,
                    "recovery_stake_campaign_pnl": recovery_pnl,
                    "max_exposure_if_all_5_attempts_wrong": worst_exposure,
                    "label": int(signal["label"]),
                    "future_return_initial": signal["future_return"],
                }
            )
    return pd.DataFrame(rows)


def completed_recovery(signals: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    rows = make_recovery_rows_limit(signals, all_events)
    return rows[rows["recovery_window_complete"].eq(1)].copy()


def non_overlapping_metrics_limit(recovery: pd.DataFrame) -> dict:
    """Audit capacity when only one campaign per symbol/horizon is active."""
    kept: list[pd.Series] = []
    for _, frame in recovery.sort_values("event_time").groupby(
        ["symbol", "horizon_minutes"], sort=False
    ):
        active_until = pd.Timestamp.min.tz_localize("UTC")
        for _, row in frame.sort_values("event_time").iterrows():
            if row["event_time"] >= active_until:
                kept.append(row)
                active_until = row["event_time"] + pd.Timedelta(
                    minutes=int(row["horizon_minutes"]) * int(row["attempts_used"])
                )
    if not kept:
        return {
            "signals": 0,
            "signals_per_day": 0.0,
            "first_accuracy": np.nan,
            "recovery_accuracy": np.nan,
            "recovery_stake_pnl": 0.0,
            "equal_stake_pnl": 0.0,
        }
    frame = pd.DataFrame(kept)
    days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
    return {
        "signals": int(len(frame)),
        "signals_per_day": float(len(frame) / max(days, 1)),
        "first_accuracy": float(frame["first_correct"].mean()),
        "recovery_accuracy": float(frame["campaign_success_within_5_total_attempts"].mean()),
        "recovery_stake_pnl": float(frame["recovery_stake_campaign_pnl"].sum()),
        "equal_stake_pnl": float(frame["equal_stake_campaign_pnl"].sum()),
    }


def recovery_stats(selected: pd.DataFrame, all_events: pd.DataFrame) -> dict:
    complete = completed_recovery(selected, all_events)
    if complete.empty:
        return {
            "complete_campaigns": 0,
            "recovery_success_rate": np.nan,
            "loss_rate": np.nan,
            "recovery_stake_pnl": 0.0,
            "equal_stake_pnl": 0.0,
            "all_loss_exposure": 0.0,
        }
    return {
        "complete_campaigns": int(len(complete)),
        "recovery_success_rate": float(complete["campaign_success_within_5_total_attempts"].mean()),
        "loss_rate": float(complete["campaign_loss_after_5_total_attempts"].mean()),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()),
        "equal_stake_pnl": float(complete["equal_stake_campaign_pnl"].sum()),
        "all_loss_exposure": float(complete["max_exposure_if_all_5_attempts_wrong"].sum()),
    }


def risk_group_threshold_options(
    validation: pd.DataFrame,
    common_days: int,
    validation_recovery: pd.DataFrame | None = None,
) -> dict[tuple[str, int], list[dict]]:
    """Measure each group threshold under the five-total-attempt schedule."""
    if validation_recovery is None:
        validation_recovery = make_recovery_rows_limit(validation, validation)
    options: dict[tuple[str, int], list[dict]] = {}
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        symbol, horizon = key
        group_recovery = validation_recovery[
            validation_recovery["symbol"].eq(symbol)
            & validation_recovery["horizon_minutes"].eq(horizon)
        ]
        rows = []
        for threshold in THRESHOLDS:
            selected = group[group["p_correct"] >= threshold].copy()
            first = v2.first_stats(selected, common_days)
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            if complete.empty:
                recovery = {
                    "complete_campaigns": 0,
                    "recovery_success_rate": np.nan,
                    "loss_rate": np.nan,
                    "recovery_stake_pnl": 0.0,
                    "equal_stake_pnl": 0.0,
                }
            else:
                recovery = {
                    "complete_campaigns": int(len(complete)),
                    "recovery_success_rate": float(
                        complete["campaign_success_within_5_total_attempts"].mean()
                    ),
                    "loss_rate": float(
                        complete["campaign_loss_after_5_total_attempts"].mean()
                    ),
                    "recovery_stake_pnl": float(
                        complete["recovery_stake_campaign_pnl"].sum()
                    ),
                    "equal_stake_pnl": float(complete["equal_stake_campaign_pnl"].sum()),
                }
            rows.append(
                {
                    "threshold": float(threshold),
                    **first,
                    "complete_campaigns": recovery["complete_campaigns"],
                    "recovery_success_rate": recovery["recovery_success_rate"],
                    "loss_rate": recovery["loss_rate"],
                    "recovery_stake_pnl": recovery["recovery_stake_pnl"],
                    "equal_stake_pnl": recovery["equal_stake_pnl"],
                }
            )
        options[key] = rows
    return options


def choose_risk_thresholds(
    validation: pd.DataFrame, common_days: int
) -> tuple[dict[tuple[str, int], float], dict]:
    """Keep the validated first-quality policy and re-score it under five attempts.

    The V2 threshold search already uses a validation-only first-attempt PnL
    objective.  Reusing that policy avoids selecting a huge number of weak
    signals merely because a multi-attempt recovery metric counts every hit.
    """
    choices, policy = v2.choose_group_thresholds(validation, common_days)
    selected = apply_policy(validation, choices)
    recovery = recovery_stats(selected, validation)
    policy = dict(policy)
    policy["validation_recovery_stake_pnl"] = recovery["recovery_stake_pnl"]
    policy["validation_recovery_loss_rate"] = recovery["loss_rate"]
    policy["max_total_attempts"] = MAX_ATTEMPTS
    return choices, policy


def apply_policy(predictions: pd.DataFrame, policy: dict[tuple[str, int], float]) -> pd.DataFrame:
    return v2.apply_group_policy(predictions, policy)


def score_candidate(
    model_name: str,
    validation: pd.DataFrame,
    oos: pd.DataFrame,
    validation_days: int,
    oos_days: int,
) -> tuple[dict, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    policy, policy_meta = choose_risk_thresholds(validation, validation_days)
    selected_val = apply_policy(validation, policy)
    selected_oos = apply_policy(oos, policy)
    val_stats = v2.first_stats(selected_val, validation_days)
    oos_stats = v2.first_stats(selected_oos, oos_days)
    val_recovery = recovery_stats(selected_val, validation)
    complete = completed_recovery(selected_oos, oos)
    oos_recovery = recovery_stats(selected_oos, oos)
    audit = non_overlapping_metrics_limit(complete)
    summary = {
        "model": model_name,
        **{f"validation_{k}": v for k, v in val_stats.items()},
        "validation_recovery_stake_pnl": val_recovery["recovery_stake_pnl"],
        "validation_recovery_loss_rate": val_recovery["loss_rate"],
        **{f"oos_{k}": v for k, v in oos_stats.items()},
        "oos_complete_campaigns": oos_recovery["complete_campaigns"],
        "oos_recovery_accuracy": oos_recovery["recovery_success_rate"],
        "oos_recovery_loss_rate": oos_recovery["loss_rate"],
        "oos_recovery_stake_pnl": oos_recovery["recovery_stake_pnl"],
        "oos_equal_stake_campaign_pnl": oos_recovery["equal_stake_pnl"],
        "oos_nonoverlap_signals": audit["signals"],
        "oos_nonoverlap_signals_per_day": audit["signals_per_day"],
        "oos_nonoverlap_first_accuracy": audit["first_accuracy"],
        "oos_nonoverlap_recovery_stake_pnl": audit["recovery_stake_pnl"],
        "policy": json.dumps(policy_meta, ensure_ascii=False, sort_keys=True),
        "thresholds": json.dumps(
            {f"{s}_{h}": t for (s, h), t in policy.items()}, sort_keys=True
        ),
    }
    return summary, selected_oos, complete, selected_val


def group_summary_v3(complete: pd.DataFrame, selected: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (symbol, horizon), frame in complete.groupby(["symbol", "horizon_minutes"], sort=True):
        selected_frame = selected[
            selected["symbol"].eq(symbol) & selected["horizon_minutes"].eq(horizon)
        ]
        days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
        rows.append(
            {
                "symbol": symbol,
                "horizon_minutes": int(horizon),
                "odds": base.ODDS[horizon],
                "breakeven_first_accuracy": 1.0 / (1.0 + base.ODDS[horizon]),
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_TOPUPS,
                "max_exposure_if_all_5_wrong": max_exposure(base.ODDS[horizon]),
                "complete_campaigns": len(frame),
                "complete_campaigns_per_day": len(frame) / max(days, 1),
                "selected_signals": len(selected_frame),
                "selected_signals_per_day": len(selected_frame) / max(days, 1),
                "first_accuracy": frame["first_correct"].mean(),
                "first_pnl_total": frame["first_attempt_equal_stake_pnl"].sum(),
                "recovery_accuracy_within_5_total_attempts": frame[
                    "campaign_success_within_5_total_attempts"
                ].mean(),
                "loss_rate_after_5_total_attempts": frame[
                    "campaign_loss_after_5_total_attempts"
                ].mean(),
                "recovery_stake_pnl_total": frame["recovery_stake_campaign_pnl"].sum(),
                "equal_stake_campaign_pnl_total": frame["equal_stake_campaign_pnl"].sum(),
                "avg_p_correct": frame["p_correct"].mean(),
                "avg_validation_bucket_accuracy": frame["validation_bucket_accuracy"].mean(),
                "mean_topups_used": frame["topups_used"].mean(),
                "max_topups_used": frame["topups_used"].max(),
            }
        )
    return pd.DataFrame(rows)


def pooled_summary_v3(complete: pd.DataFrame, selected: pd.DataFrame) -> pd.DataFrame:
    rows = []
    groups = [("ALL", complete)] + [
        (str(h), complete[complete["horizon_minutes"].eq(h)]) for h in base.HORIZONS
    ]
    for name, frame in groups:
        if frame.empty:
            continue
        days = (frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days + 1
        selected_frame = selected if name == "ALL" else selected[selected["horizon_minutes"].eq(int(name))]
        rows.append(
            {
                "group": name,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_TOPUPS,
                "complete_campaigns": len(frame),
                "complete_campaigns_per_day": len(frame) / max(days, 1),
                "selected_signals": len(selected_frame),
                "selected_signals_per_day": len(selected_frame) / max(days, 1),
                "first_accuracy": frame["first_correct"].mean(),
                "first_pnl_total": frame["first_attempt_equal_stake_pnl"].sum(),
                "recovery_accuracy_within_5_total_attempts": frame[
                    "campaign_success_within_5_total_attempts"
                ].mean(),
                "loss_rate_after_5_total_attempts": frame[
                    "campaign_loss_after_5_total_attempts"
                ].mean(),
                "recovery_stake_pnl_total": frame["recovery_stake_campaign_pnl"].sum(),
                "equal_stake_campaign_pnl_total": frame["equal_stake_campaign_pnl"].sum(),
                "avg_p_correct": frame["p_correct"].mean(),
                "mean_topups_used": frame["topups_used"].mean(),
                "max_topups_used": frame["topups_used"].max(),
            }
        )
    return pd.DataFrame(rows)


def daily_summary_v3(selected: pd.DataFrame, complete: pd.DataFrame) -> pd.DataFrame:
    selected = selected.copy()
    selected["date_utc"] = selected["event_time"].dt.strftime("%Y-%m-%d")
    selected["first_correct"] = (
        selected["predicted_label"].astype(int) == selected["label"].astype(int)
    ).astype(int)
    selected["first_pnl"] = np.where(
        selected["first_correct"].eq(1),
        selected["horizon_minutes"].map(base.ODDS).to_numpy(),
        -1.0,
    )
    daily = (
        selected.groupby("date_utc", sort=True)
        .agg(
            selected_signals=("event_time", "size"),
            first_accuracy=("first_correct", "mean"),
            first_pnl=("first_pnl", "sum"),
        )
        .reset_index()
    )
    if not complete.empty:
        complete = complete.copy()
        complete["date_utc"] = complete["event_time"].dt.strftime("%Y-%m-%d")
        daily = daily.merge(
            complete.groupby("date_utc", sort=True)
            .agg(
                complete_campaigns=("event_time", "size"),
                recovery_accuracy=("campaign_success_within_5_total_attempts", "mean"),
                loss_rate=("campaign_loss_after_5_total_attempts", "mean"),
                recovery_stake_pnl=("recovery_stake_campaign_pnl", "sum"),
            )
            .reset_index(),
            on="date_utc",
            how="left",
        )
    for column in ["complete_campaigns", "recovery_accuracy", "loss_rate", "recovery_stake_pnl"]:
        if column not in daily:
            daily[column] = np.nan
    daily["selected_signals_below_40"] = daily["selected_signals"] < base.MIN_TOTAL_SIGNALS_PER_DAY
    return daily


def bucket_summary_v3(complete: pd.DataFrame) -> pd.DataFrame:
    return (
        complete.groupby(["horizon_minutes", "probability_bucket"], observed=False)
        .agg(
            oos_complete_campaigns=("first_correct", "size"),
            oos_first_accuracy=("first_correct", "mean"),
            oos_avg_predicted_probability=("p_correct", "mean"),
            validation_bucket_accuracy=("validation_bucket_accuracy", "mean"),
            oos_recovery_accuracy=("campaign_success_within_5_total_attempts", "mean"),
            oos_loss_rate=("campaign_loss_after_5_total_attempts", "mean"),
        )
        .reset_index()
    )


def attempt_limit_comparison(selected: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for max_attempts in [5, 6]:
        complete = make_recovery_rows_limit(selected, all_events, max_attempts)
        complete = complete[complete["recovery_window_complete"].eq(1)].copy()
        if complete.empty:
            continue
        rows.append(
            {
                "total_attempts": max_attempts,
                "topups": max_attempts - 1,
                "complete_campaigns": len(complete),
                "recovery_accuracy": complete[
                    "campaign_success_within_5_total_attempts"
                ].mean(),
                "loss_rate": complete["campaign_loss_after_5_total_attempts"].mean(),
                "recovery_stake_pnl": complete["recovery_stake_campaign_pnl"].sum(),
                "equal_stake_campaign_pnl": complete["equal_stake_campaign_pnl"].sum(),
                "max_exposure_80pct": max_exposure(base.ODDS[10], max_attempts),
                "max_exposure_85pct": max_exposure(base.ODDS[30], max_attempts),
            }
        )
    return pd.DataFrame(rows)


def load_v2_reference() -> pd.DataFrame:
    path = MODULE_DIR / "results_v2" / "model_comparison.csv"
    if not path.exists():
        return pd.DataFrame()
    frame = pd.read_csv(path)
    row = frame[frame["model"].eq("histgb_pooled")]
    if row.empty:
        return pd.DataFrame()
    row = row.iloc[0]
    return pd.DataFrame(
        [
            {
                "version": "V2_histgb_pooled_6_total_attempts",
                "total_attempts": 6,
                "oos_signals": int(row["oos_signals"]),
                "oos_signals_per_day": float(row["oos_signals_per_day"]),
                "oos_first_accuracy": float(row["oos_accuracy"]),
                "oos_first_pnl": float(row["oos_pnl"]),
                "oos_recovery_accuracy": float(row["oos_recovery_accuracy"]),
                "oos_loss_rate": float(row["oos_recovery_loss_rate"]),
                "oos_nonoverlap_signals_per_day": float(row["oos_nonoverlap_signals_per_day"]),
                "oos_nonoverlap_pnl": float(row["oos_nonoverlap_pnl"]),
            }
        ]
    )


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    candidates = [
        "logistic_pooled",
        "logistic_group",
        "histgb_pooled",
        "histgb_group",
        "lgbm_pooled",
        "lgbm_group",
    ]
    summaries: list[dict] = []
    details: dict[str, dict] = {}
    for model_name in candidates:
        print(json.dumps({"model": model_name, "status": "fit"}, ensure_ascii=False), flush=True)
        validation = v2.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.train_end,
            eval_start=split.train_end,
            eval_end=split.validation_end,
        )
        oos = v2.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.validation_end,
            eval_start=split.validation_end,
            eval_end=None,
        )
        validation, oos = v2.add_buckets(validation, oos)
        summary, selected_oos, complete, selected_val = score_candidate(
            model_name, validation, oos, validation_days, oos_days
        )
        summaries.append(summary)
        details[model_name] = {
            "validation": selected_val,
            "oos": oos,
            "selected_oos": selected_oos,
            "complete": complete,
        }
        print(json.dumps({"model": model_name, **summary}, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(summaries).sort_values(
        ["validation_recovery_stake_pnl", "validation_pnl", "validation_signals"],
        ascending=[False, False, True],
    )
    chosen_model = str(comparison.iloc[0]["model"])
    selected_oos = details[chosen_model]["selected_oos"].copy()
    complete = details[chosen_model]["complete"].copy()
    selected_val = details[chosen_model]["validation"].copy()

    pooled = pooled_summary_v3(complete, selected_oos)
    groups = group_summary_v3(complete, selected_oos)
    daily = daily_summary_v3(selected_oos, complete)
    buckets = bucket_summary_v3(complete)
    limit_compare = attempt_limit_comparison(selected_oos, details[chosen_model]["oos"])
    selected_first_correct = (
        selected_oos["predicted_label"].astype(int) == selected_oos["label"].astype(int)
    ).astype(int)
    selected_first_pnl = np.where(
        selected_first_correct.eq(1),
        selected_oos["horizon_minutes"].map(base.ODDS).to_numpy(),
        -1.0,
    )
    before_after = pd.concat(
        [
            load_v2_reference(),
            pd.DataFrame(
                [
                    {
                        "version": "V3_strict_5_total_attempts",
                        "total_attempts": MAX_ATTEMPTS,
                        "oos_signals": len(selected_oos),
                        "oos_signals_per_day": len(selected_oos) / max(oos_days, 1),
                        "oos_first_accuracy": selected_first_correct.mean(),
                        "oos_first_pnl": selected_first_pnl.sum(),
                        "oos_recovery_accuracy": complete[
                            "campaign_success_within_5_total_attempts"
                        ].mean(),
                        "oos_loss_rate": complete["campaign_loss_after_5_total_attempts"].mean(),
                        "oos_nonoverlap_signals_per_day": non_overlapping_metrics_limit(complete)[
                            "signals_per_day"
                        ],
                        "oos_nonoverlap_pnl": non_overlapping_metrics_limit(complete)[
                            "recovery_stake_pnl"
                        ],
                    }
                ]
            ),
        ],
        ignore_index=True,
    )

    comparison.to_csv(RESULTS_DIR / "model_comparison_v3.csv", index=False, encoding="utf-8-sig")
    selected_oos.to_csv(RESULTS_DIR / "signals_oos_v3.csv", index=False, encoding="utf-8-sig")
    complete.to_csv(RESULTS_DIR / "complete_campaigns_oos_v3.csv", index=False, encoding="utf-8-sig")
    selected_val.to_csv(RESULTS_DIR / "signals_validation_v3.csv", index=False, encoding="utf-8-sig")
    pooled.to_csv(RESULTS_DIR / "oos_summary_v3.csv", index=False, encoding="utf-8-sig")
    groups.to_csv(RESULTS_DIR / "oos_summary_by_group_v3.csv", index=False, encoding="utf-8-sig")
    daily.to_csv(RESULTS_DIR / "oos_daily_v3.csv", index=False, encoding="utf-8-sig")
    buckets.to_csv(RESULTS_DIR / "oos_probability_bucket_v3.csv", index=False, encoding="utf-8-sig")
    limit_compare.to_csv(RESULTS_DIR / "attempt_limit_comparison_v3.csv", index=False, encoding="utf-8-sig")
    before_after.to_csv(RESULTS_DIR / "before_after_v2_v3.csv", index=False, encoding="utf-8-sig")

    schedule_rows = []
    for horizon in base.HORIZONS:
        for row in recovery_schedule(base.ODDS[horizon]):
            row["horizon_minutes"] = horizon
            row["odds"] = base.ODDS[horizon]
            schedule_rows.append(row)
    pd.DataFrame(schedule_rows).to_csv(
        RESULTS_DIR / "recovery_stake_schedule_v3.csv", index=False, encoding="utf-8-sig"
    )

    metadata = {
        "chosen_model": chosen_model,
        "models": candidates,
        "selection_set": "validation only",
        "validation_frequency_buffer_per_day": VALIDATION_SIGNAL_BUFFER_PER_DAY,
        "validation_start_utc": split.train_end.isoformat(),
        "validation_end_utc": split.validation_end.isoformat(),
        "oos_start_utc": split.validation_end.isoformat(),
        "oos_end_utc": events["event_time"].max().isoformat(),
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_TOPUPS,
        "comparison": comparison.to_dict(orient="records"),
        "chosen_summary": comparison.iloc[0].to_dict(),
    }
    (RESULTS_DIR / "run_metadata_v3.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )

    daily_below_40 = int(daily["selected_signals_below_40"].sum())
    report = [
        "# BTC/ETH 事件合约优化 V3：五次总尝试风险上限",
        "",
        f"最终模型：`{chosen_model}`。模型与分组阈值只在 validation 选择，OOS 未参与选择。",
        f"严格口径：总共最多 {MAX_ATTEMPTS} 次尝试 = 初始下注 1 次 + 最多 {MAX_TOPUPS} 次补仓；第 {MAX_ATTEMPTS} 次仍错误即停止。",
        "",
        "## 候选模型比较",
        "",
        comparison.drop(columns=["policy", "thresholds"], errors="ignore").to_markdown(
            index=False, floatfmt=".4f"
        ),
        "",
        "## V2 与 V3 对比",
        "",
        before_after.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 最终模型 OOS 分组",
        "",
        groups.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 单信号概率档位",
        "",
        buckets.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 尝试次数和资金暴露",
        "",
        limit_compare.to_markdown(index=False, floatfmt=".4f"),
        "",
        "在等额回收式补仓中，最后一次仍错误的最大累计暴露见 `recovery_stake_schedule_v3.csv`；80% 赔率和 85% 赔率分别单独计算。",
        "",
        f"最终模型 OOS 初始信号 {len(selected_oos)} 个，平均 {len(selected_oos) / max(oos_days, 1):.2f}/天；每日最低 {daily['selected_signals'].min()} 个，低于40个的天数为 {daily_below_40}。",
        "",
        "`signals_oos_v3.csv` 的 `p_correct` 是逐信号方向正确概率，`validation_bucket_accuracy` 是同标的/周期/概率档位在 validation 中的经验命中率；两者都不是单笔保证。",
        "",
        "研究只模拟收盘方向，不含手续费、滑点、限额、延迟、流动性和实际补仓成交风险；即使五次内命中，也不能把命中率视为无风险。",
    ]
    (RESULTS_DIR / "REPORT_V3.md").write_text("\n".join(report) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "status": "PASS",
                "chosen_model": chosen_model,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_TOPUPS,
                "oos_signals": int(len(selected_oos)),
                "oos_signals_per_day": float(len(selected_oos) / max(oos_days, 1)),
                "oos_complete_campaigns": int(len(complete)),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
