#!/usr/bin/env python3
"""V57: strictly sequential 10-minute-only execution.

This version matches the revised execution requirement:

* only 10-minute BTCUSDT/ETHUSDT events are eligible;
* at most one order is placed in a 10-minute slot across both symbols;
* the next order is considered only after the previous order's result is
  known;
* a losing campaign may use at most four topups (five total attempts);
* a correct attempt resets the martingale stake and starts a new campaign on
  a later slot.

All model, gate, direction and threshold choices are selected on validation;
OOS is written only as an audit.  A missing candidate slot is a wait, not a
  fabricated loss or an extra order.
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
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v57"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0

MODEL_SPECS = {
    "lgbm_pooled": ("lgbm", False),
    "lgbm_group": ("lgbm", True),
    "histgb_pooled": ("histgb", False),
    "histgb_group": ("histgb", True),
}
MODEL_NAMES = tuple(MODEL_SPECS)
# The full model set is still fitted and saved.  This narrower frontier keeps
# the causal search practical while covering pooled/group, consensus and
# ensemble behavior.
SEARCH_MODEL_NAMES = ("lgbm_pooled", "lgbm_group", "blend_lgbm")
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54)
RETRY_THRESHOLDS = (0.50, 0.52)
ROUTE_RULES = ("model", "flip_prev_prediction")
TREND_VARIANTS = (
    ("none", None, None),
    ("cross48_up_only", 0.20, 0.62),
)


def _fit_predict(
    events: pd.DataFrame,
    features: list[str],
    model_kind: str,
    group_by_symbol: bool,
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    """Fit causal 10m models and return one prediction row per symbol/time."""
    frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    grouped = frame.groupby(["symbol"] if group_by_symbol else lambda _: True, sort=True)
    outputs: list[pd.DataFrame] = []
    for _, group in grouped:
        label_end = group["event_time"] + pd.Timedelta(minutes=HORIZON)
        train = group[group["event_time"].lt(train_cutoff) & label_end.le(train_cutoff)]
        evaluation = group[group["event_time"].ge(eval_start)].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=HORIZON) <= eval_end
            ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = v21.make_fast_estimator(model_kind)
        model.fit(train[features], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[features])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["direction"] = np.where(evaluation["predicted_label"].eq(1), "UP", "DOWN")
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_kind}, group={group_by_symbol}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _prediction_columns(name: str) -> dict[str, str]:
    return {
        "p_up": f"p_up__{name}",
        "p_correct": f"p_correct__{name}",
        "predicted_label": f"predicted_label__{name}",
    }


def build_predictions(
    events: pd.DataFrame,
    features: list[str],
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    """Build a common 10m frame containing all model scores and metadata."""
    base_frame = events[
        (events["horizon_minutes"].eq(HORIZON))
        & events["event_time"].ge(eval_start)
    ].copy()
    if eval_end is not None:
        base_frame = base_frame[
            base_frame["event_time"] + pd.Timedelta(minutes=HORIZON) <= eval_end
        ].copy()
    base_frame = base_frame[
        [
            "event_time",
            "symbol",
            "horizon_minutes",
            "label",
            "future_return",
            "cross_return_diff_48",
        ]
    ].drop_duplicates(["event_time", "symbol"])
    for name, (model_kind, group_by_symbol) in MODEL_SPECS.items():
        prediction = _fit_predict(
            events,
            features,
            model_kind,
            group_by_symbol,
            train_cutoff,
            eval_start,
            eval_end,
        )
        columns = _prediction_columns(name)
        keep = prediction[["event_time", "symbol", "p_up", "p_correct", "predicted_label"]].rename(
            columns={
                "p_up": columns["p_up"],
                "p_correct": columns["p_correct"],
                "predicted_label": columns["predicted_label"],
            }
        )
        base_frame = base_frame.merge(keep, on=["event_time", "symbol"], how="inner", validate="one_to_one")

    # Two simple ensembles are kept causal: they average predictions fitted
    # only on data before the relevant cutoff.
    for ensemble_name, components in {
        "blend_lgbm": ("lgbm_pooled", "lgbm_group"),
        "blend_all": MODEL_NAMES,
    }.items():
        p_up_columns = [_prediction_columns(name)["p_up"] for name in components]
        base_frame[f"p_up__{ensemble_name}"] = base_frame[p_up_columns].mean(axis=1)
        base_frame[f"p_correct__{ensemble_name}"] = np.maximum(
            base_frame[f"p_up__{ensemble_name}"], 1.0 - base_frame[f"p_up__{ensemble_name}"]
        )
        base_frame[f"predicted_label__{ensemble_name}"] = (
            base_frame[f"p_up__{ensemble_name}"] >= 0.5
        ).astype(int)
    return base_frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _gate_mask(frame: pd.DataFrame, pred_column: str, gate: str) -> np.ndarray:
    grouped = frame.groupby("event_time", sort=False)
    same_direction_by_time = grouped[pred_column].transform("nunique").eq(1) & grouped["symbol"].transform("nunique").ge(2)
    pooled_pred = frame["predicted_label__lgbm_pooled"]
    group_pred = frame["predicted_label__lgbm_group"]
    model_agree = pooled_pred.eq(group_pred)
    if gate == "none":
        return np.ones(len(frame), dtype=bool)
    if gate == "symbol_same_direction":
        return same_direction_by_time.to_numpy(dtype=bool)
    if gate == "model_agree":
        return model_agree.to_numpy(dtype=bool)
    if gate == "both":
        return (same_direction_by_time & model_agree).to_numpy(dtype=bool)
    raise ValueError(gate)


def _trend_flip(
    row: pd.Series,
    pred: int,
    score: float,
    trend_rule: str,
    cutoff: float | None,
    p_cap: float | None,
) -> tuple[int, int]:
    if trend_rule == "none" or cutoff is None or p_cap is None:
        return int(pred), 0
    value = float(row["cross_return_diff_48"])
    conflict = (2.0 * int(pred) - 1.0) * value
    allowed_direction = trend_rule == "cross48_all" or (trend_rule == "cross48_up_only" and int(pred) == 1)
    should_flip = np.isfinite(conflict) and conflict <= cutoff and score <= p_cap and allowed_direction
    return (1 - int(pred), 1) if should_flip else (int(pred), 0)


def _stake_schedule() -> tuple[list[float], float]:
    odds = float(base.ODDS[HORIZON])
    cumulative_loss = 0.0
    stakes: list[float] = []
    for attempt in range(MAX_ATTEMPTS):
        stake = 1.0 if attempt == 0 else (cumulative_loss + 1.0) / odds
        stakes.append(stake)
        cumulative_loss += stake
    return stakes, cumulative_loss


def simulate(
    frame: pd.DataFrame,
    model_name: str,
    gate: str,
    initial_threshold: float,
    retry_threshold: float,
    route_rule: str,
    trend_rule: str,
    trend_cutoff: float | None,
    trend_p_cap: float | None,
    days: int,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    score_column = _prediction_columns(model_name)["p_correct"]
    pred_column = _prediction_columns(model_name)["predicted_label"]
    working = frame.copy().sort_values(["event_time", "symbol"]).reset_index(drop=True)
    working["score"] = working[score_column].astype(float)
    working["base_pred"] = working[pred_column].astype(int)
    working["gate_ok"] = _gate_mask(working, pred_column, gate)
    by_time = {timestamp: group for timestamp, group in working.groupby("event_time", sort=True)}

    active: dict | None = None
    campaigns: list[dict] = []
    total_orders = 0
    for timestamp, group in by_time.items():
        threshold = retry_threshold if active is not None else initial_threshold
        eligible = group[group["gate_ok"] & group["score"].ge(threshold)]
        if eligible.empty:
            continue
        row = eligible.sort_values(["score", "symbol"], ascending=[False, True]).iloc[0]
        base_pred = int(row["base_pred"])
        executed_pred, flip_applied = _trend_flip(
            row, base_pred, float(row["score"]), trend_rule, trend_cutoff, trend_p_cap
        )
        if active is None:
            active = {
                "initial_time": timestamp,
                "initial_symbol": str(row["symbol"]),
                "initial_score": float(row["score"]),
                "initial_base_pred": base_pred,
                "initial_executed_pred": executed_pred,
                "initial_flip": flip_applied,
                "attempts": [],
            }
        attempt_index = len(active["attempts"])
        previous_prediction = active["attempts"][-1]["executed_pred"] if active["attempts"] else None
        previous_actual = active["attempts"][-1]["label"] if active["attempts"] else None
        first_prediction = active["initial_executed_pred"]
        if attempt_index > 0:
            if route_rule == "flip_prev_prediction":
                executed_pred = 1 - int(previous_prediction)
            elif route_rule == "follow_prev_actual":
                executed_pred = int(previous_actual)
        label = int(row["label"])
        odds = float(base.ODDS[HORIZON])
        cumulative_loss = sum(float(a["stake"]) for a in active["attempts"])
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
        attempt = {
            "event_time": timestamp,
            "symbol": str(row["symbol"]),
            "base_pred": base_pred,
            "executed_pred": int(executed_pred),
            "label": label,
            "score": float(row["score"]),
            "p_up": float(row[_prediction_columns(model_name)["p_up"]]),
            "stake": float(stake),
            "flip_applied": int(flip_applied),
            "correct": int(int(executed_pred) == label),
        }
        active["attempts"].append(attempt)
        total_orders += 1
        if attempt["correct"] or len(active["attempts"]) >= MAX_ATTEMPTS:
            success = bool(attempt["correct"])
            attempts = active["attempts"]
            campaigns.append(
                {
                    "initial_time": active["initial_time"],
                    "initial_symbol": active["initial_symbol"],
                    "initial_score": active["initial_score"],
                    "initial_base_pred": active["initial_base_pred"],
                    "initial_executed_pred": active["initial_executed_pred"],
                    "initial_flip": active["initial_flip"],
                    "first_correct": attempts[0]["correct"],
                    "success": int(success),
                    "failure_after_5": int(not success),
                    "attempts_used": len(attempts),
                    "topups_used": len(attempts) - 1,
                    "route_complete": 1,
                    "route_times": ";".join(str(a["event_time"]) for a in attempts),
                    "route_symbols": ";".join(a["symbol"] for a in attempts),
                    "route_base_directions": ";".join("UP" if a["base_pred"] else "DOWN" for a in attempts),
                    "route_directions": ";".join("UP" if a["executed_pred"] else "DOWN" for a in attempts),
                    "route_labels": ";".join("UP" if a["label"] else "DOWN" for a in attempts),
                    "route_scores": ";".join(f"{a['score']:.6f}" for a in attempts),
                    "route_stakes": ";".join(f"{a['stake']:.6f}" for a in attempts),
                    "route_flips": ";".join(str(a["flip_applied"]) for a in attempts),
                    "initial_p_correct": active["initial_score"],
                    "initial_p_up": attempts[0]["p_up"],
                    "recovery_stake_pnl": 1.0 if success else -sum(a["stake"] for a in attempts),
                }
            )
            active = None

    if active is not None:
        attempts = active["attempts"]
        if attempts:
            campaigns.append(
                {
                    "initial_time": active["initial_time"],
                    "initial_symbol": active["initial_symbol"],
                    "initial_score": active["initial_score"],
                    "initial_base_pred": active["initial_base_pred"],
                    "initial_executed_pred": active["initial_executed_pred"],
                    "initial_flip": active["initial_flip"],
                    "first_correct": attempts[0]["correct"],
                    "success": np.nan,
                    "failure_after_5": np.nan,
                    "attempts_used": len(attempts),
                    "topups_used": len(attempts) - 1,
                    "route_complete": 0,
                    "route_times": ";".join(str(a["event_time"]) for a in attempts),
                    "route_symbols": ";".join(a["symbol"] for a in attempts),
                    "route_base_directions": ";".join("UP" if a["base_pred"] else "DOWN" for a in attempts),
                    "route_directions": ";".join("UP" if a["executed_pred"] else "DOWN" for a in attempts),
                    "route_labels": ";".join("UP" if a["label"] else "DOWN" for a in attempts),
                    "route_scores": ";".join(f"{a['score']:.6f}" for a in attempts),
                    "route_stakes": ";".join(f"{a['stake']:.6f}" for a in attempts),
                    "route_flips": ";".join(str(a["flip_applied"]) for a in attempts),
                    "initial_p_correct": active["initial_score"],
                    "initial_p_up": attempts[0]["p_up"],
                    "recovery_stake_pnl": np.nan,
                }
            )

    routes = pd.DataFrame(campaigns)
    complete = routes[routes["route_complete"].eq(1)] if not routes.empty else routes
    failures = int(complete["failure_after_5"].sum()) if not complete.empty else 0
    successes = int(complete["success"].sum()) if not complete.empty else 0
    stats = {
        "initial_signals": int(len(routes)),
        "initial_signals_per_day": float(len(routes) / max(days, 1)),
        "orders": int(total_orders),
        "orders_per_day": float(total_orders / max(days, 1)),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "successes_within_5": successes,
        "failed_campaigns": failures,
        "recovery_accuracy": float(successes / max(len(complete), 1)),
        "first_accuracy": float(complete["first_correct"].mean()) if not complete.empty else np.nan,
        "average_attempts": float(complete["attempts_used"].mean()) if not complete.empty else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_pnl"].sum()) if not complete.empty else 0.0,
        "max_attempts": int(routes["attempts_used"].max()) if not routes.empty else 0,
        "max_topups": int(routes["topups_used"].max()) if not routes.empty else 0,
    }
    if with_routes:
        return stats, routes
    return stats, pd.DataFrame()


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_initial_signals_per_day", "validation_failures", "validation_first_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    validation_path = RESULTS_DIR / "predictions_validation_10m_v57.csv"
    oos_path = RESULTS_DIR / "predictions_oos_10m_v57.csv"
    if validation_path.exists() and oos_path.exists():
        print(json.dumps({"status": "load_cached_predictions", "models": list(MODEL_SPECS)}), flush=True)
        validation = pd.read_csv(validation_path, parse_dates=["event_time"])
        oos = pd.read_csv(oos_path, parse_dates=["event_time"])
        validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
        oos["event_time"] = pd.to_datetime(oos["event_time"], utc=True)
    else:
        print(json.dumps({"status": "predict_10m", "models": list(MODEL_SPECS)}), flush=True)
        validation = build_predictions(events, features, split.train_end, split.train_end, split.validation_end)
        oos = build_predictions(events, features, split.validation_end, split.validation_end, None)
        validation.to_csv(validation_path, index=False, encoding="utf-8-sig")
        oos.to_csv(oos_path, index=False, encoding="utf-8-sig")

    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for model_name in SEARCH_MODEL_NAMES:
        pred_column = _prediction_columns(model_name)["predicted_label"]
        conflict = (2.0 * validation[pred_column].astype(float) - 1.0) * validation["cross_return_diff_48"]
        trend_cutoffs = [None]
        if conflict.notna().any():
            trend_cutoffs.extend([float(conflict.dropna().quantile(q)) for _, q, _ in TREND_VARIANTS if q is not None])
        trend_cutoffs = list(dict.fromkeys(trend_cutoffs))
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        for trend_rule, quantile, p_cap in TREND_VARIANTS:
                            cutoff = None if trend_rule == "none" else float(conflict.dropna().quantile(quantile))
                            val_stats, _ = simulate(
                                validation,
                                model_name,
                                gate,
                                initial_threshold,
                                retry_threshold,
                                route_rule,
                                trend_rule,
                                cutoff,
                                p_cap,
                                validation_days,
                            )
                            oos_stats, _ = simulate(
                                oos,
                                model_name,
                                gate,
                                initial_threshold,
                                retry_threshold,
                                route_rule,
                                trend_rule,
                                cutoff,
                                p_cap,
                                oos_days,
                            )
                            name = (
                                f"v57_{model_name}_{gate}_i{initial_threshold:.2f}_r{retry_threshold:.2f}_"
                                f"{route_rule}_{trend_rule}_{'none' if cutoff is None else f'q{quantile:.2f}_pc{p_cap:.2f}'}"
                            )
                            row = {
                                "model": name,
                                "model_name": model_name,
                                "gate": gate,
                                "initial_threshold": initial_threshold,
                                "retry_threshold": retry_threshold,
                                "route_rule": route_rule,
                                "trend_rule": trend_rule,
                                "trend_quantile": quantile,
                                "trend_cutoff": cutoff,
                                "trend_p_cap": p_cap,
                                "validation_initial_signals_per_day": val_stats["initial_signals_per_day"],
                                "validation_orders_per_day": val_stats["orders_per_day"],
                                "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                                "validation_failures": val_stats["failed_campaigns"],
                                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                                "validation_first_accuracy": val_stats["first_accuracy"],
                                "validation_average_attempts": val_stats["average_attempts"],
                                "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                                "validation_max_attempts": val_stats["max_attempts"],
                                "validation_max_topups": val_stats["max_topups"],
                                "oos_initial_signals_per_day": oos_stats["initial_signals_per_day"],
                                "oos_orders_per_day": oos_stats["orders_per_day"],
                                "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                                "oos_failures": oos_stats["failed_campaigns"],
                                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                                "oos_first_accuracy": oos_stats["first_accuracy"],
                                "oos_average_attempts": oos_stats["average_attempts"],
                                "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                                "oos_max_attempts": oos_stats["max_attempts"],
                                "oos_max_topups": oos_stats["max_topups"],
                            }
                            rows.append(row)
                            policies[name] = {**row, "selection_set": "validation only", "horizon_minutes": HORIZON, "max_total_attempts": MAX_ATTEMPTS}

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos = simulate(
        oos,
        str(chosen["model_name"]),
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        str(chosen["route_rule"]),
        str(chosen["trend_rule"]),
        None if pd.isna(chosen["trend_cutoff"]) else float(chosen["trend_cutoff"]),
        None if pd.isna(chosen["trend_p_cap"]) else float(chosen["trend_p_cap"]),
        oos_days,
        with_routes=True,
    )
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v57.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_initial_signals_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "sequential_10m_feasibility_v57.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v57.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v57.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "single_order_per_10m_slot": True,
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
        "# 仅10m单线程顺序执行 V57",
        "",
        "只使用10m BTCUSDT/ETHUSDT；每个10m时间点最多一单，必须等上一单结果后才允许下一单。错误进入下一次补仓，正确后重置下注；总尝试严格为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐战役OOS审计保存在signal_audit_selected_v57.csv；预测明细保存在predictions_validation_10m_v57.csv和predictions_oos_10m_v57.csv。",
    ]
    (RESULTS_DIR / "REPORT_V57.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]), "oos_orders_per_day": float(chosen["oos_orders_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
