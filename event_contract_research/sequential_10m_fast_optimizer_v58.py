#!/usr/bin/env python3
"""V58: fast frontier scan for the strict sequential 10m state machine.

V57 defines the execution semantics.  V58 keeps exactly those semantics but
precomputes one eligible candidate per time slot for each model/gate/threshold
so a broad causal policy frontier can be scanned without repeatedly filtering
Pandas groups.  It reads V57's saved walk-forward predictions when available.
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
import sequential_10m_optimizer_v57 as v57  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v58"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
MODEL_NAMES = ("lgbm_pooled", "lgbm_group", "blend_lgbm")
GATES = ("none", "symbol_same_direction")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54)
RETRY_THRESHOLDS = (0.50, 0.52)
ROUTE_RULES = ("model", "flip_prev_prediction")
TREND_VARIANTS = (
    ("none", None, None),
    ("cross48_up_only", 0.20, 0.60),
    ("cross48_up_only", 0.25, 0.62),
    ("cross48_all", 0.20, 0.60),
)


def score_col(model_name: str) -> str:
    return v57._prediction_columns(model_name)["p_correct"]


def pred_col(model_name: str) -> str:
    return v57._prediction_columns(model_name)["predicted_label"]


class FastContext:
    """Numeric time-slot view with cached candidate indices."""

    def __init__(self, frame: pd.DataFrame):
        self.frame = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        self.times = self.frame["event_time"].drop_duplicates().tolist()
        time_codes = pd.factorize(self.frame["event_time"], sort=True)[0]
        self.time_codes = time_codes
        self.n_times = len(self.times)
        self.starts = np.searchsorted(time_codes, np.arange(self.n_times), side="left")
        self.ends = np.searchsorted(time_codes, np.arange(self.n_times), side="right")
        self.labels = self.frame["label"].astype(int).to_numpy()
        self.symbols = self.frame["symbol"].astype(str).to_numpy()
        self.cross = pd.to_numeric(self.frame["cross_return_diff_48"], errors="coerce").to_numpy(float)
        self._candidate_cache: dict[tuple[str, str, float], np.ndarray] = {}
        self._gate_cache: dict[tuple[str, str], np.ndarray] = {}

    def gate_mask(self, model_name: str, gate: str) -> np.ndarray:
        key = (model_name, gate)
        if key in self._gate_cache:
            return self._gate_cache[key]
        selected_pred = self.frame[pred_col(model_name)].astype(int).to_numpy()
        # Standalone/dynamic contexts may contain only one model.  In that
        # case the model-agreement component is conservatively treated as
        # agreement with the selected model; the direction-consensus gate
        # still works without requiring unrelated model columns.
        pooled = (
            self.frame["predicted_label__lgbm_pooled"].astype(int).to_numpy()
            if "predicted_label__lgbm_pooled" in self.frame
            else selected_pred
        )
        grouped = (
            self.frame["predicted_label__lgbm_group"].astype(int).to_numpy()
            if "predicted_label__lgbm_group" in self.frame
            else selected_pred
        )
        mask = np.zeros(len(self.frame), dtype=bool)
        for t in range(self.n_times):
            lo, hi = self.starts[t], self.ends[t]
            same_symbol_direction = hi - lo >= 2 and len(set(selected_pred[lo:hi].tolist())) == 1
            model_agree = bool(np.all(pooled[lo:hi] == grouped[lo:hi]))
            ok = (
                gate == "none"
                or (gate == "symbol_same_direction" and same_symbol_direction)
                or (gate == "model_agree" and model_agree)
                or (gate == "both" and same_symbol_direction and model_agree)
            )
            if ok:
                mask[lo:hi] = True
        self._gate_cache[key] = mask
        return mask

    def candidate_indices(self, model_name: str, gate: str, threshold: float) -> np.ndarray:
        key = (model_name, gate, float(threshold))
        if key in self._candidate_cache:
            return self._candidate_cache[key]
        score = self.frame[score_col(model_name)].astype(float).to_numpy()
        gate_ok = self.gate_mask(model_name, gate)
        result = np.full(self.n_times, -1, dtype=np.int32)
        for t in range(self.n_times):
            lo, hi = self.starts[t], self.ends[t]
            eligible = np.flatnonzero(gate_ok[lo:hi] & np.isfinite(score[lo:hi]) & (score[lo:hi] >= threshold))
            if len(eligible):
                # Rows are symbol-sorted; argmax retains BTC before ETH on an exact tie.
                result[t] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
        self._candidate_cache[key] = result
        return result


def _trend_direction(base_pred: int, score: float, cross: float, rule: str, cutoff: float | None, p_cap: float | None) -> tuple[int, int]:
    if rule == "none" or cutoff is None or p_cap is None:
        return int(base_pred), 0
    conflict = (2.0 * int(base_pred) - 1.0) * cross
    allowed = rule == "cross48_all" or (rule == "cross48_up_only" and int(base_pred) == 1)
    flip = bool(np.isfinite(conflict) and conflict <= cutoff and score <= p_cap and allowed)
    return (1 - int(base_pred), 1) if flip else (int(base_pred), 0)


def simulate(
    context: FastContext,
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
    frame = context.frame
    score_values = frame[score_col(model_name)].astype(float).to_numpy()
    p_up_values = frame[v57._prediction_columns(model_name)["p_up"]].astype(float).to_numpy()
    base_pred_values = frame[pred_col(model_name)].astype(int).to_numpy()
    initial_candidates = context.candidate_indices(model_name, gate, initial_threshold)
    retry_candidates = context.candidate_indices(model_name, gate, retry_threshold)

    active: dict | None = None
    routes: list[dict] = []
    total_orders = 0
    for t in range(context.n_times):
        row_index = retry_candidates[t] if active is not None else initial_candidates[t]
        if row_index < 0:
            continue
        score = float(score_values[row_index])
        base_pred = int(base_pred_values[row_index])
        executed_pred, flip_applied = _trend_direction(
            base_pred,
            score,
            float(context.cross[row_index]),
            trend_rule,
            trend_cutoff,
            trend_p_cap,
        )
        if active is None:
            active = {
                "initial_time": context.times[t],
                "initial_symbol": context.symbols[row_index],
                "initial_score": score,
                "initial_base_pred": base_pred,
                "initial_executed_pred": executed_pred,
                "initial_flip": flip_applied,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        previous_prediction = attempts[-1]["executed_pred"] if attempts else None
        previous_actual = attempts[-1]["label"] if attempts else None
        if attempt_index > 0:
            if route_rule == "flip_prev_prediction":
                executed_pred = 1 - int(previous_prediction)
            elif route_rule == "follow_prev_prediction":
                executed_pred = int(previous_prediction)
            elif route_rule == "follow_prev_actual":
                executed_pred = int(previous_actual)
            elif route_rule == "flip_prev_actual":
                executed_pred = 1 - int(previous_actual)
            elif route_rule == "alternate_from_first":
                executed_pred = int(active["initial_executed_pred"]) if attempt_index % 2 == 0 else 1 - int(active["initial_executed_pred"])
            elif route_rule.startswith("flip_current_after_"):
                # Keep the model direction for the first N attempts, then
                # reverse the current candidate direction.  This is distinct
                # from flip_prev_prediction when the base model changes
                # symbols/directions between retry slots.
                try:
                    switch_after = int(route_rule.rsplit("_", 1)[-1])
                except ValueError:
                    switch_after = MAX_ATTEMPTS
                if attempt_index >= switch_after:
                    executed_pred = 1 - int(base_pred)
            elif route_rule.startswith("follow_current_after_"):
                try:
                    switch_after = int(route_rule.rsplit("_", 1)[-1])
                except ValueError:
                    switch_after = MAX_ATTEMPTS
                if attempt_index >= switch_after:
                    executed_pred = int(base_pred)
        label = int(context.labels[row_index])
        odds = float(base.ODDS[HORIZON])
        cumulative_loss = sum(float(a["stake"]) for a in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / odds
        attempts.append(
            {
                "time": context.times[t],
                "symbol": context.symbols[row_index],
                "base_pred": base_pred,
                "executed_pred": int(executed_pred),
                "label": label,
                "score": score,
                "p_up": float(p_up_values[row_index]),
                "stake": float(stake),
                "flip": int(flip_applied),
                "correct": int(int(executed_pred) == label),
            }
        )
        total_orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            success = bool(attempts[-1]["correct"])
            routes.append(_route_record(active, success, complete=True))
            active = None

    if active is not None and active["attempts"]:
        routes.append(_route_record(active, success=None, complete=False))

    audit = pd.DataFrame(routes)
    complete = audit[audit["route_complete"].eq(1)] if not audit.empty else audit
    failures = int(complete["failure_after_5"].sum()) if not complete.empty else 0
    successes = int(complete["success"].sum()) if not complete.empty else 0
    stats = {
        "initial_signals": int(len(audit)),
        "initial_signals_per_day": float(len(audit) / max(days, 1)),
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
        "max_attempts": int(audit["attempts_used"].max()) if not audit.empty else 0,
        "max_topups": int(audit["topups_used"].max()) if not audit.empty else 0,
    }
    return stats, audit if with_routes else pd.DataFrame()


def _route_record(active: dict, success: bool | None, complete: bool) -> dict:
    attempts = active["attempts"]
    return {
        "initial_time": active["initial_time"],
        "initial_symbol": active["initial_symbol"],
        "initial_p_correct": active["initial_score"],
        "initial_base_direction": "UP" if active["initial_base_pred"] else "DOWN",
        "initial_direction": "UP" if active["initial_executed_pred"] else "DOWN",
        "initial_flip_applied": active["initial_flip"],
        "first_correct": attempts[0]["correct"],
        "success": success,
        "failure_after_5": (int(not success) if success is not None else np.nan),
        "attempts_used": len(attempts),
        "topups_used": len(attempts) - 1,
        "route_complete": int(complete),
        "route_times": ";".join(str(a["time"]) for a in attempts),
        "route_symbols": ";".join(a["symbol"] for a in attempts),
        "route_base_directions": ";".join("UP" if a["base_pred"] else "DOWN" for a in attempts),
        "route_directions": ";".join("UP" if a["executed_pred"] else "DOWN" for a in attempts),
        "route_labels": ";".join("UP" if a["label"] else "DOWN" for a in attempts),
        "route_p_corrects": ";".join(f"{a['score']:.6f}" for a in attempts),
        "route_p_ups": ";".join(f"{a['p_up']:.6f}" for a in attempts),
        "route_stakes": ";".join(f"{a['stake']:.6f}" for a in attempts),
        "route_flips": ";".join(str(a["flip"]) for a in attempts),
        "recovery_stake_pnl": (1.0 if success else -sum(a["stake"] for a in attempts)) if complete else np.nan,
    }


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(["validation_initial_signals_per_day", "validation_failures", "validation_first_accuracy"], ascending=[False, True, False]).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def _load_predictions() -> tuple[pd.DataFrame, pd.DataFrame]:
    pred_dir = MODULE_DIR / "results_v57"
    val_path = pred_dir / "predictions_validation_10m_v57.csv"
    oos_path = pred_dir / "predictions_oos_10m_v57.csv"
    if not val_path.exists() or not oos_path.exists():
        raise FileNotFoundError("run sequential_10m_optimizer_v57.py once to build prediction caches")
    validation = pd.read_csv(val_path, parse_dates=["event_time"])
    oos = pd.read_csv(oos_path, parse_dates=["event_time"])
    validation["event_time"] = pd.to_datetime(validation["event_time"], utc=True)
    oos["event_time"] = pd.to_datetime(oos["event_time"], utc=True)
    return validation, oos


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, oos = _load_predictions()
    # Reconstruct the frozen time split from the original event data only for
    # day counts; predictions themselves remain the saved causal artifacts.
    events, _ = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    val_context = FastContext(validation)
    oos_context = FastContext(oos)
    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for model_name in MODEL_NAMES:
        pred = validation[pred_col(model_name)].astype(float)
        conflict = (2.0 * pred - 1.0) * validation["cross_return_diff_48"]
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    for route_rule in ROUTE_RULES:
                        for trend_rule, quantile, p_cap in TREND_VARIANTS:
                            cutoff = None if quantile is None else float(conflict.dropna().quantile(quantile))
                            val_stats, _ = simulate(val_context, model_name, gate, initial_threshold, retry_threshold, route_rule, trend_rule, cutoff, p_cap, validation_days)
                            oos_stats, _ = simulate(oos_context, model_name, gate, initial_threshold, retry_threshold, route_rule, trend_rule, cutoff, p_cap, oos_days)
                            name = f"v58_{model_name}_{gate}_i{initial_threshold:.2f}_r{retry_threshold:.2f}_{route_rule}_{trend_rule}_{'none' if quantile is None else f'q{quantile:.2f}_pc{p_cap:.2f}'}"
                            row = {
                                "model": name, "model_name": model_name, "gate": gate,
                                "initial_threshold": initial_threshold, "retry_threshold": retry_threshold,
                                "route_rule": route_rule, "trend_rule": trend_rule,
                                "trend_quantile": quantile, "trend_cutoff": cutoff, "trend_p_cap": p_cap,
                                **{f"validation_{k}": v for k, v in val_stats.items()},
                                **{f"oos_{k}": v for k, v in oos_stats.items()},
                                "validation_failures": val_stats["failed_campaigns"],
                                "oos_failures": oos_stats["failed_campaigns"],
                            }
                            rows.append(row)
                            policies[name] = {**row, "selection_set": "validation only", "horizon_minutes": HORIZON, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos = simulate(
        oos_context, str(chosen["model_name"]), str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), str(chosen["route_rule"]), str(chosen["trend_rule"]), None if pd.isna(chosen["trend_cutoff"]) else float(chosen["trend_cutoff"]), None if pd.isna(chosen["trend_p_cap"]) else float(chosen["trend_p_cap"]), oos_days, with_routes=True
    )
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v58.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_initial_signals_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "sequential_10m_feasibility_v58.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v58.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v58.json").write_text(json.dumps({"horizon_minutes": HORIZON, "single_order_per_10m_slot": True, "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 仅10m单线程顺序执行 V58",
        "",
        "V58 与 V57 使用相同的单线程执行语义；只优化了候选缓存以扫描更广策略前沿。每10m最多一单，上一单结果出来后才允许下一单，错误最多补仓4次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐战役OOS审计保存在signal_audit_selected_v58.csv。",
    ]
    (RESULTS_DIR / "REPORT_V58.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]), "oos_orders_per_day": float(chosen["oos_orders_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
