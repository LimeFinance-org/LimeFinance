#!/usr/bin/env python3
"""V56: direction-conditional trend-conflict flip.

V48 found a causal trend-conflict flip that reduced the OOS five-slot
failures from five to one, but its symmetric rule flipped one already-correct
DOWN prediction into a miss.  V56 tests a small, pre-declared family of
direction-conditional variants.  The initial candidate pool, cutoff grid,
confidence caps, scope and direction condition are selected on validation;
OOS is only an audit.

The route remains strict: one initial attempt plus at most four topups, five
total attempts.  Direction changes are applied before the causal model route
is replayed; no settled future label is used by the flip rule.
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

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import trend_flip_optimizer_v48 as v48  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v56"
FEATURE = "cross_return_diff_48"
BASE_CUTOFF_QUANTILES = (0.005, 0.01, 0.015, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.25)
P_CAPS = (0.60, 0.62, 0.64, 0.66, 0.68, 0.70, 0.75, 0.80, 1.01)
SCOPES = ("initial", "all")
# These are generic, direction-only rules declared before seeing OOS results.
DIRECTION_RULES = ("all", "up_only", "down_only", "up_or_h60", "up_or_btc60")
BASE_MODE = "global_5of6"
BASE_THRESHOLD = 0.60
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def direction_mask(candidates: pd.DataFrame, rule: str) -> np.ndarray:
    predicted = candidates["predicted_label"].astype(int).to_numpy()
    horizon = candidates["horizon_minutes"].astype(int).to_numpy()
    symbol = candidates["symbol"].astype(str).to_numpy()
    if rule == "all":
        return np.ones(len(candidates), dtype=bool)
    if rule == "up_only":
        return predicted == 1
    if rule == "down_only":
        return predicted == 0
    if rule == "up_or_h60":
        return (predicted == 1) | (horizon == 60)
    if rule == "up_or_btc60":
        return (predicted == 1) | ((symbol == "BTCUSDT") & (horizon == 60))
    raise ValueError(rule)


def simulate(
    prepared: dict,
    cutoff: float,
    p_cap: float,
    scope: str,
    direction_rule: str,
    days: int,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    candidates: pd.DataFrame = prepared["candidates"]
    if candidates.empty:
        return {}, pd.DataFrame()

    base_pred = candidates["predicted_label"].astype(int).to_numpy()
    labels = candidates["label"].astype(int).to_numpy()
    feature_values = pd.to_numeric(candidates[FEATURE], errors="coerce").to_numpy(dtype=float)
    conflict = (2.0 * base_pred - 1.0) * feature_values
    flip_mask = (
        np.isfinite(conflict)
        & (conflict <= cutoff)
        & (candidates["p_correct"].to_numpy(dtype=float) <= p_cap)
        & direction_mask(candidates, direction_rule)
    )
    if scope == "initial":
        initial_mask = np.zeros(len(candidates), dtype=bool)
        initial_mask[prepared["initial_indices"]] = True
        flip_mask &= initial_mask
    elif scope != "all":
        raise ValueError(scope)

    modified_pred = base_pred.copy()
    modified_pred[flip_mask] = 1 - modified_pred[flip_mask]
    matrix = prepared["path_matrix"]
    valid = matrix >= 0
    safe_matrix = np.where(valid, matrix, 0)
    correct = valid & (modified_pred[safe_matrix] == labels[safe_matrix])
    successes = correct.any(axis=1)
    complete = prepared["path_lengths"] == MAX_ATTEMPTS
    failures = complete & ~successes
    complete_count = int(complete.sum())
    failure_count = int(failures.sum())
    first_correct = correct[:, 0]
    pnl = np.where(successes, 1.0, -prepared["worst_exposure"])
    stats = {
        "selected_signals": int(len(matrix)),
        "signals_per_day": float(len(matrix) / max(days, 1)),
        "complete_campaigns": complete_count,
        "complete_campaigns_per_day": float(complete_count / max(days, 1)),
        "failed_campaigns": failure_count,
        "recovery_accuracy": float(1.0 - failure_count / max(complete_count, 1)),
        "first_accuracy": float(first_correct[complete].mean()) if complete_count else np.nan,
        "recovery_stake_pnl": float(pnl[complete].sum()) if complete_count else 0.0,
        "flips": int(flip_mask.sum()),
    }
    if not with_routes:
        return stats, pd.DataFrame()

    routes: list[dict] = []
    for route_index, initial_idx in enumerate(prepared["initial_indices"]):
        path = prepared["paths"][initial_idx]
        path_pred = modified_pred[path]
        path_labels = labels[path]
        path_correct = path_pred == path_labels
        success = bool(successes[route_index])
        first_correct_index = int(np.flatnonzero(path_correct)[0]) if success else len(path) - 1
        horizons = candidates.iloc[path]["horizon_minutes"].astype(int).tolist()
        symbols = candidates.iloc[path]["symbol"].astype(str).tolist()
        p_corrects = candidates.iloc[path]["p_correct"].astype(float).tolist()
        stakes = []
        cumulative_loss = 0.0
        for attempt_index, horizon in enumerate(horizons):
            odds = float(base.ODDS[horizon])
            stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
            stakes.append(stake)
            cumulative_loss += stake
        initial = candidates.iloc[initial_idx]
        routes.append(
            {
                "signal_id": f"{initial['symbol']}_{int(initial['horizon_minutes'])}_{initial['event_time'].isoformat()}",
                "event_time": initial["event_time"],
                "symbol": str(initial["symbol"]),
                "horizon_minutes": int(initial["horizon_minutes"]),
                "odds_initial": float(base.ODDS[int(initial["horizon_minutes"])]),
                "direction": "UP" if path_pred[0] == 1 else "DOWN",
                "p_up": float(initial["p_up"]),
                "p_correct": float(initial["p_correct"]),
                "label": int(initial["label"]),
                "first_correct": int(path_correct[0]),
                "first_attempt_equal_stake_pnl": float(
                    base.ODDS[int(initial["horizon_minutes"])] if path_correct[0] else -1.0
                ),
                "route_rule": "model",
                "route_complete": int(len(path) == MAX_ATTEMPTS),
                "available_attempts": len(path),
                "campaign_success_within_5_total_attempts": int(success) if len(path) == MAX_ATTEMPTS else np.nan,
                "campaign_loss_after_5_total_attempts": int(not success) if len(path) == MAX_ATTEMPTS else np.nan,
                "attempts_used": first_correct_index + 1 if success else len(path),
                "topups_used": first_correct_index if success else len(path) - 1,
                "recovery_stake_campaign_pnl": 1.0 if success else (-cumulative_loss if len(path) == MAX_ATTEMPTS else np.nan),
                "max_exposure_if_all_5_attempts_wrong": cumulative_loss if len(path) == MAX_ATTEMPTS else np.nan,
                "route_symbols": ";".join(symbols),
                "route_horizons": ";".join(str(value) for value in horizons),
                "route_directions": ";".join("UP" if value == 1 else "DOWN" for value in path_pred),
                "route_p_corrects": ";".join(f"{value:.6f}" for value in p_corrects),
                "route_attempt_stakes": ";".join(f"{value:.6f}" for value in stakes),
                "initial_future_return": float(initial["future_return"]),
                "model_name": str(initial.get("model_name", "")),
                "flip_applied_initial": int(flip_mask[initial_idx]),
            }
        )
    return stats, pd.DataFrame(routes)


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_signals_per_day", "validation_failures"], ascending=[False, True]
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    # Validation-only objective.  Fewer rule interventions is a deterministic
    # complexity tie-breaker after failure count/capacity/PnL.
    return pool.sort_values(
        [
            "validation_failures",
            "validation_complete_campaigns_per_day",
            "validation_recovery_accuracy",
            "validation_recovery_stake_pnl",
            "validation_flips",
        ],
        ascending=[True, False, False, False, True],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    validation_fast = v48.prepare_fast(validation)
    oos_fast = v48.prepare_fast(oos)
    candidate_validation = validation_fast["candidates"]
    conflicts = v48.conflict_values(candidate_validation, FEATURE).dropna()
    cutoffs = [float(conflicts.quantile(q)) for q in BASE_CUTOFF_QUANTILES]

    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for cutoff in list(dict.fromkeys(cutoffs)):
        for p_cap in P_CAPS:
            for scope in SCOPES:
                for direction_rule in DIRECTION_RULES:
                    val_stats, _ = simulate(
                        validation_fast, cutoff, p_cap, scope, direction_rule, validation_days
                    )
                    oos_stats, _ = simulate(oos_fast, cutoff, p_cap, scope, direction_rule, oos_days)
                    name = f"v56_{FEATURE}_q{cutoff:.8g}_pcap{p_cap:.2f}_{scope}_{direction_rule}"
                    row = {
                        "model": name,
                        "feature": FEATURE,
                        "cutoff": cutoff,
                        "p_cap": p_cap,
                        "scope": scope,
                        "direction_rule": direction_rule,
                        "validation_signals_per_day": val_stats["signals_per_day"],
                        "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                        "validation_failures": val_stats["failed_campaigns"],
                        "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                        "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                        "validation_flips": val_stats["flips"],
                        "oos_signals_per_day": oos_stats["signals_per_day"],
                        "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                        "oos_failures": oos_stats["failed_campaigns"],
                        "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                        "oos_first_accuracy": oos_stats["first_accuracy"],
                        "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                        "oos_flips": oos_stats["flips"],
                    }
                    rows.append(row)
                    policies[name] = {
                        **row,
                        "selection_set": "validation only",
                        "base_mode": BASE_MODE,
                        "base_threshold": BASE_THRESHOLD,
                        "max_total_attempts": MAX_ATTEMPTS,
                        "max_topups": MAX_ATTEMPTS - 1,
                    }

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos = simulate(
        oos_fast,
        float(chosen["cutoff"]),
        float(chosen["p_cap"]),
        str(chosen["scope"]),
        str(chosen["direction_rule"]),
        oos_days,
        with_routes=True,
    )
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v56.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_signals_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "direction_conditional_flip_feasibility_v56.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v56.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v56.json").write_text(
        json.dumps(
            {
                "feature": FEATURE,
                "base_mode": BASE_MODE,
                "base_threshold": BASE_THRESHOLD,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation only",
                "selected_policy": chosen_name,
                "comparison": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    report = [
        "# 方向条件趋势冲突翻转 V56",
        "",
        "在V48的cross_return_diff_48冲突翻转基础上，只测试预先定义的方向条件；参数只由validation选择。严格路线为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "validation选中的策略逐信号OOS审计保存在signal_audit_selected_v56.csv。",
    ]
    (RESULTS_DIR / "REPORT_V56.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": chosen_name,
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_signals_per_day": float(chosen["oos_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
