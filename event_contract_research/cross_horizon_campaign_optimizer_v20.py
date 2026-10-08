#!/usr/bin/env python3
"""V20: route a five-attempt campaign across the strongest live candidates.

The earlier recovery tests kept the same symbol, horizon, and direction for
all attempts.  V20 tests a more flexible execution rule: after a losing
settlement, the next attempt may use the strongest currently available
BTC/ETH 10m/30m/60m candidate.  Every candidate is scored only with features
available at its own event time, and the threshold is frozen from validation.

This is a campaign-routing experiment, not a claim that changing contracts
after a loss is economically equivalent to a same-contract martingale.  The
stake calculation uses the actual odds of every selected horizon, so mixed
10m/30m/60m exposure is audited rather than approximated with one odds value.
"""

from __future__ import annotations

import json
import sys
from bisect import bisect_left
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import intrabar_multires_optimizer_v17 as v17  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v20"
MODELS = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group"]
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))
ROUTE_VARIANTS = {"all": None, "top1": 1, "top2": 2}
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def select_candidates(
    frame: pd.DataFrame, threshold: float, max_per_timestamp: int | None
) -> pd.DataFrame:
    """Keep candidates meeting the frozen p_correct threshold.

    ``max_per_timestamp`` limits both initial entries and later retry choices.
    With ``None`` every qualifying candidate is retained as an initial signal,
    while the route itself still takes only the strongest candidate at a time.
    """
    candidates = frame[frame["p_correct"] >= threshold].copy()
    if candidates.empty:
        return candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    )
    if max_per_timestamp is not None:
        candidates = candidates.groupby("event_time", sort=False, group_keys=False).head(
            max_per_timestamp
        )
    return candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)


def _mixed_stake_schedule(attempts: list[pd.Series]) -> tuple[list[float], float]:
    """Return stakes and worst-case cumulative exposure for a route."""
    cumulative_loss = 0.0
    stakes: list[float] = []
    for index, attempt in enumerate(attempts):
        odds = float(base.ODDS[int(attempt["horizon_minutes"])])
        stake = 1.0 if index == 0 else (cumulative_loss + 1.0) / odds
        stakes.append(stake)
        cumulative_loss += stake
    return stakes, cumulative_loss


def route_campaign(
    initial: pd.Series,
    candidates: pd.DataFrame,
    by_time: dict[pd.Timestamp, pd.DataFrame],
    times: list[pd.Timestamp],
) -> dict:
    """Build a route without consulting any future label.

    After each wrong attempt, the next candidate begins at the settlement
    timestamp of the just-finished contract.  If several candidates are
    available at that time, the highest p_correct one wins the deterministic
    tie-break already used by ``select_candidates``.
    """
    attempts: list[pd.Series] = []
    current = initial
    for _ in range(MAX_ATTEMPTS):
        attempts.append(current)
        next_time = current["event_time"] + pd.Timedelta(
            minutes=int(current["horizon_minutes"])
        )
        if len(attempts) == MAX_ATTEMPTS:
            break
        next_position = bisect_left(times, next_time)
        if next_position >= len(times):
            break
        current_time = times[next_position]
        current = by_time[current_time].iloc[0]

    stakes, worst_exposure = _mixed_stake_schedule(attempts)
    correct_indexes = [
        index
        for index, attempt in enumerate(attempts)
        if int(attempt["predicted_label"]) == int(attempt["label"])
    ]
    success = bool(correct_indexes)
    complete = len(attempts) == MAX_ATTEMPTS
    attempts_used = (correct_indexes[0] + 1) if success else len(attempts)
    cumulative_loss_before_win = float(sum(stakes[: attempts_used - 1]))
    if complete:
        recovery_pnl = 1.0 if success else -worst_exposure
        loss_after_limit = int(not success)
    else:
        recovery_pnl = np.nan
        loss_after_limit = np.nan

    first = attempts[0]
    first_correct = int(int(first["predicted_label"]) == int(first["label"]))
    route_symbols = ";".join(str(a["symbol"]) for a in attempts)
    route_horizons = ";".join(str(int(a["horizon_minutes"])) for a in attempts)
    route_directions = ";".join(str(a["direction"]) for a in attempts)
    route_probabilities = ";".join(f"{float(a['p_correct']):.6f}" for a in attempts)
    return {
        "signal_id": f"{first['symbol']}_{int(first['horizon_minutes'])}_{first['event_time'].isoformat()}",
        "event_time": first["event_time"],
        "symbol": first["symbol"],
        "horizon_minutes": int(first["horizon_minutes"]),
        "odds_initial": float(base.ODDS[int(first["horizon_minutes"])]),
        "direction": first["direction"],
        "p_up": float(first["p_up"]),
        "p_correct": float(first["p_correct"]),
        "label": int(first["label"]),
        "first_correct": first_correct,
        "first_attempt_equal_stake_pnl": float(
            base.ODDS[int(first["horizon_minutes"])] if first_correct else -1.0
        ),
        "route_complete": int(complete),
        "available_attempts": len(attempts),
        "campaign_success_within_5_total_attempts": int(success) if complete else np.nan,
        "campaign_loss_after_5_total_attempts": loss_after_limit,
        "attempts_used": attempts_used,
        "topups_used": attempts_used - 1,
        "recovery_stake_campaign_pnl": recovery_pnl,
        "max_exposure_if_all_5_attempts_wrong": worst_exposure if complete else np.nan,
        "route_symbols": route_symbols,
        "route_horizons": route_horizons,
        "route_directions": route_directions,
        "route_p_corrects": route_probabilities,
        "route_attempt_stakes": ";".join(f"{stake:.6f}" for stake in stakes),
        "route_cumulative_loss_before_win": cumulative_loss_before_win if success else np.nan,
        "initial_future_return": float(first["future_return"]),
        "model_name": first.get("model_name", ""),
    }


def make_route_frame(initials: pd.DataFrame, candidates: pd.DataFrame) -> pd.DataFrame:
    if initials.empty or candidates.empty:
        return pd.DataFrame()
    ordered = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    by_time = {
        timestamp: group.sort_values(
            ["p_correct", "horizon_minutes", "symbol"],
            ascending=[False, False, True],
        ).reset_index(drop=True)
        for timestamp, group in ordered.groupby("event_time", sort=True)
    }
    times = list(by_time.keys())
    rows = [route_campaign(initial, ordered, by_time, times) for _, initial in initials.iterrows()]
    return pd.DataFrame(rows)


def route_stats(routes: pd.DataFrame, days: int) -> dict:
    if routes.empty:
        return {
            "selected_signals": 0,
            "signals_per_day": 0.0,
            "complete_campaigns": 0,
            "complete_campaigns_per_day": 0.0,
            "first_accuracy": np.nan,
            "first_pnl": 0.0,
            "failed_campaigns": 0,
            "recovery_accuracy": np.nan,
            "recovery_stake_pnl": 0.0,
            "max_route_exposure": np.nan,
            "mean_route_exposure": np.nan,
            "mean_p_correct": np.nan,
        }
    complete = routes[routes["route_complete"].eq(1)]
    if complete.empty:
        return {
            "selected_signals": int(len(routes)),
            "signals_per_day": len(routes) / max(days, 1),
            "complete_campaigns": 0,
            "complete_campaigns_per_day": 0.0,
            "first_accuracy": np.nan,
            "first_pnl": 0.0,
            "failed_campaigns": 0,
            "recovery_accuracy": np.nan,
            "recovery_stake_pnl": 0.0,
            "max_route_exposure": np.nan,
            "mean_route_exposure": np.nan,
            "mean_p_correct": float(routes["p_correct"].mean()),
        }
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum())
    return {
        "selected_signals": int(len(routes)),
        "signals_per_day": len(routes) / max(days, 1),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": len(complete) / max(days, 1),
        "first_accuracy": float(complete["first_correct"].mean()),
        "first_pnl": float(complete["first_attempt_equal_stake_pnl"].sum()),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()),
        "max_route_exposure": float(complete["max_exposure_if_all_5_attempts_wrong"].max()),
        "mean_route_exposure": float(complete["max_exposure_if_all_5_attempts_wrong"].mean()),
        "mean_p_correct": float(routes["p_correct"].mean()),
    }


def evaluate_threshold(
    frame: pd.DataFrame,
    threshold: float,
    max_per_timestamp: int | None,
    days: int,
) -> tuple[dict, pd.DataFrame]:
    candidates = select_candidates(frame, threshold, max_per_timestamp)
    routes = make_route_frame(candidates, candidates)
    stats = route_stats(routes, days)
    return {"threshold": float(threshold), **stats}, routes


def choose_candidate(candidate_frame: pd.DataFrame) -> pd.Series:
    target = candidate_frame[
        candidate_frame["complete_campaigns_per_day"] >= TARGET_PER_DAY
    ].copy()
    if target.empty:
        # Keep the most useful policy when the 40/day boundary is infeasible.
        return candidate_frame.sort_values(
            ["complete_campaigns_per_day", "failed_campaigns", "recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["failed_campaigns", "complete_campaigns_per_day", "recovery_accuracy", "recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v17.build_dataset_v17()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows: list[dict] = []
    policies: dict[str, dict] = {}

    for model_name in MODELS:
        print(json.dumps({"status": "fit", "model": model_name}, ensure_ascii=False), flush=True)
        validation = v17.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.train_end,
            eval_start=split.train_end,
            eval_end=split.validation_end,
        )
        oos = v17.predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.validation_end,
            eval_start=split.validation_end,
            eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)

        for variant, max_per_timestamp in ROUTE_VARIANTS.items():
            candidate_rows: list[dict] = []
            for threshold in THRESHOLDS:
                val_row, _ = evaluate_threshold(
                    validation, float(threshold), max_per_timestamp, validation_days
                )
                candidate_rows.append(val_row)
            candidate_frame = pd.DataFrame(candidate_rows)
            chosen = choose_candidate(candidate_frame)
            chosen_threshold = float(chosen["threshold"])
            val_stats, val_routes = evaluate_threshold(
                validation, chosen_threshold, max_per_timestamp, validation_days
            )
            oos_stats, oos_routes = evaluate_threshold(
                oos, chosen_threshold, max_per_timestamp, oos_days
            )
            selected_key = f"v20_{model_name}_{variant}"
            for candidate in candidate_rows:
                rows.append(
                    {
                        "model": f"v20_{model_name}",
                        "variant": variant,
                        "threshold": candidate["threshold"],
                        "is_chosen": int(candidate["threshold"] == chosen_threshold),
                        "validation_complete_campaigns_per_day": candidate[
                            "complete_campaigns_per_day"
                        ],
                        "validation_selected_signals_per_day": candidate["signals_per_day"],
                        "validation_failures": candidate["failed_campaigns"],
                        "validation_recovery_accuracy": candidate["recovery_accuracy"],
                        "validation_max_route_exposure": candidate["max_route_exposure"],
                        "oos_complete_campaigns_per_day": np.nan,
                        "oos_selected_signals_per_day": np.nan,
                        "oos_failures": np.nan,
                        "oos_recovery_accuracy": np.nan,
                    }
                )
            # Attach the selected OOS result to the chosen threshold row only.
            chosen_mask = [
                row["model"] == f"v20_{model_name}"
                and row["variant"] == variant
                and row["threshold"] == chosen_threshold
                for row in rows
            ]
            chosen_index = max(index for index, matched in enumerate(chosen_mask) if matched)
            rows[chosen_index].update(
                {
                    "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                    "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                    "oos_failures": oos_stats["failed_campaigns"],
                    "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                    "oos_first_accuracy": oos_stats["first_accuracy"],
                    "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                    "oos_max_route_exposure": oos_stats["max_route_exposure"],
                    "oos_mean_route_exposure": oos_stats["mean_route_exposure"],
                    "oos_mean_p_correct": oos_stats["mean_p_correct"],
                }
            )
            policies[selected_key] = {
                "threshold": chosen_threshold,
                "max_per_timestamp": max_per_timestamp,
                "validation": val_stats,
                "oos": oos_stats,
                "route_rule": "after a loss, choose highest p_correct candidate at or after prior settlement",
                "max_total_attempts": MAX_ATTEMPTS,
            }
            audit = oos_routes.copy()
            audit.insert(0, "policy", selected_key)
            audit.to_csv(
                RESULTS_DIR / f"signal_audit_{model_name}_{variant}_v20.csv",
                index=False,
                encoding="utf-8-sig",
            )
            print(
                json.dumps(
                    {
                        "policy": selected_key,
                        "threshold": chosen_threshold,
                        "validation": val_stats,
                        "oos": oos_stats,
                    },
                    ensure_ascii=False,
                    default=str,
                ),
                flush=True,
            )

    comparison = pd.DataFrame(rows)
    comparison.to_csv(
        RESULTS_DIR / "cross_horizon_campaign_feasibility_v20.csv",
        index=False,
        encoding="utf-8-sig",
    )
    (RESULTS_DIR / "policies_v20.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    metadata = {
        "models": MODELS,
        "route_variants": {key: value for key, value in ROUTE_VARIANTS.items()},
        "thresholds": list(THRESHOLDS),
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selection_set": "validation only",
        "lookahead_rule": "a retry can use only predictions whose event_time is at or after the previous contract settlement",
        "mixed_odds_stake_rule": "stake=(cumulative prior loss+1)/current contract odds",
        "comparison_rows": len(comparison),
    }
    (RESULTS_DIR / "run_metadata_v20.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    chosen_rows = comparison[comparison["is_chosen"].eq(1)].copy()
    report = [
        "# 跨品种跨周期五次内路由 V20",
        "",
        "严格定义为初始1次+最多4次补仓，共5次；补仓后可切换BTC/ETH与10m/30m/60m，但只能使用前一合约结算时刻之后已可形成的候选信号。混合周期的赔率按每一笔实际合约赔率计算。",
        "",
        "阈值只在validation选择并冻结，OOS仅用于检验。`complete_campaigns_per_day` 才是满足五次路由可完整执行的信号速率；`oos_selected_signals_per_day` 是所有入选初始信号速率。",
        "",
        chosen_rows.to_markdown(index=False, floatfmt=".4f"),
        "",
        "每个已选OOS初始信号的p_correct、首次是否正确、路由周期、补仓次数和混合赔率最坏暴露保存在signal_audit_*_v20.csv。",
    ]
    (RESULTS_DIR / "REPORT_V20.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
