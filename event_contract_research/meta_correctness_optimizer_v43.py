#!/usr/bin/env python3
"""V43: train a causal meta-model for individual direction correctness.

The primary rolling model supplies p(up) and p_correct, but its confidence is
not perfectly calibrated: some OOS failure routes sit in a mid-confidence
band. V43 creates historical walk-forward predictions, labels each candidate
by whether its own direction was correct, and trains a secondary model on
causal features plus primary-model metadata. It then ranks the current
global-5/6 candidate pool by a validation-selected blend of primary p_correct
and meta correctness probability.

Meta labels are generated only from completed historical folds before the
primary training cutoff. Validation chooses the blend/base threshold/route
ordering; OOS is frozen. Total attempts remain initial + at most four topups.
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

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import risk_rank_optimizer_v39 as v39  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v43"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
BASE_THRESHOLDS = (0.56, 0.58, 0.59, 0.60)
META_WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)
MODELS = ("meta_logistic", "meta_histgb")
ORDER_MODES = ("meta_initial_base_retry", "meta_all")
RULES = ("model", "flip_prev_prediction")


def candidate_frame(frame: pd.DataFrame, threshold: float) -> pd.DataFrame:
    # Do not reapply the global vote to an already-gated/scored candidate
    # pool; its global_n would otherwise shrink below six and erase almost all
    # candidates.
    eligible = frame.copy() if "signal_id" in frame.columns and "global_n" in frame.columns else v34.apply_mode(frame, "global_5of6")
    output = eligible[eligible["p_correct"].ge(threshold)].copy()
    if output.empty:
        return output
    output["signal_id"] = output.apply(v39.signal_id, axis=1)
    output["candidate_rank_at_time"] = output.groupby("event_time")["p_correct"].rank(method="first", ascending=False, pct=True)
    return output


def add_meta_target(frame: pd.DataFrame, threshold: float = 0.50) -> pd.DataFrame:
    output = candidate_frame(frame, threshold)
    if output.empty:
        return output
    output["meta_correct_target"] = (
        output["predicted_label"].astype(int) == output["label"].astype(int)
    ).astype(int)
    return output


def fit_meta_model(model_name: str, train: pd.DataFrame):
    if model_name == "meta_logistic":
        model = v39.make_risk_model("risk_logistic")
    elif model_name == "meta_histgb":
        model = v39.make_risk_model("risk_histgb")
    else:
        raise ValueError(model_name)
    x = v39.risk_features(train)
    y = train["meta_correct_target"].astype(int)
    model.fit(x, y, classifier__sample_weight=np.ones(len(y), dtype=float))
    return model


def score_meta(model, frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["meta_p_correct"] = model.predict_proba(v39.risk_features(output))[:, 1]
    return output


def context_from_candidates(candidates: pd.DataFrame, order_column: str) -> dict:
    if candidates.empty:
        return {"initials": [], "by_time": {}, "times": []}
    ordered = candidates.sort_values(
        ["event_time", order_column, "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, False, True],
    ).reset_index(drop=True)
    rows = [v40._row_dict(row) for _, row in ordered.iterrows()]
    by_time: dict[pd.Timestamp, list[dict]] = {}
    for row in rows:
        by_time.setdefault(row["event_time"], []).append(row)
    times = sorted(by_time)
    return {"initials": [by_time[timestamp][0] for timestamp in times], "by_time": by_time, "times": times}


def build_context(frame: pd.DataFrame, threshold: float, blend_weight: float, order_mode: str) -> dict:
    candidates = candidate_frame(frame, threshold)
    if candidates.empty:
        return {"initials": [], "by_time": {}, "times": []}
    candidates["meta_score"] = (
        blend_weight * candidates["meta_p_correct"]
        + (1.0 - blend_weight) * candidates["p_correct"].astype(float)
    )
    meta_context = context_from_candidates(candidates, "meta_score")
    if order_mode == "meta_initial_base_retry":
        retry_context = context_from_candidates(candidates, "p_correct")
        return {"initials": meta_context["initials"], "by_time": retry_context["by_time"], "times": retry_context["times"]}
    if order_mode == "meta_all":
        return meta_context
    raise ValueError(order_mode)


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_complete_campaigns_per_day", "validation_failures", "validation_recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_complete_campaigns_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1

    historical_frames = []
    starts = [
        pd.Timestamp("2026-03-15T00:00:00Z"),
        pd.Timestamp("2026-04-15T00:00:00Z"),
        pd.Timestamp("2026-05-15T00:00:00Z"),
    ]
    ends = [starts[1], starts[2], split.train_end]
    for start, end in zip(starts, ends):
        print(json.dumps({"status": "historical_predict", "start": str(start), "end": str(end)}), flush=True)
        historical_frames.append(v35.predict_window(events, features, start, start, end))
    historical = pd.concat(historical_frames, ignore_index=True)
    historical = add_meta_target(historical, 0.50)
    if historical.empty or historical["meta_correct_target"].nunique() < 2:
        raise RuntimeError("insufficient historical meta target")
    print(json.dumps({"status": "meta_train_rows", "rows": len(historical), "accuracy_base": float(historical.meta_correct_target.mean())}), flush=True)

    validation_raw = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos_raw = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"status": "fit_meta", "model": model_name}), flush=True)
        model = fit_meta_model(model_name, historical)
        validation_scored = score_meta(model, candidate_frame(validation_raw, 0.50))
        oos_scored = score_meta(model, candidate_frame(oos_raw, 0.50))
        for base_threshold in BASE_THRESHOLDS:
            for blend_weight in META_WEIGHTS:
                for order_mode in ORDER_MODES:
                    # The context builder needs the scored frame and uses the
                    # primary global 5/6 gate a second time only on raw rows;
                    # here pass the scored candidate pool directly by keeping
                    # the gate columns intact and using its p threshold.
                    val_context = build_context(validation_scored, base_threshold, blend_weight, order_mode)
                    oos_context = build_context(oos_scored, base_threshold, blend_weight, order_mode)
                    for rule in RULES:
                        val_stats, _ = v40.evaluate_contexts(val_context, val_context, rule, validation_days)
                        oos_stats, _ = v40.evaluate_contexts(oos_context, oos_context, rule, oos_days)
                        name = f"v43_{model_name}_p{base_threshold:.2f}_w{blend_weight:.2f}_{order_mode}_{rule}"
                        row = {
                            "model": name,
                            "meta_model": model_name,
                            "base_threshold": base_threshold,
                            "meta_weight": blend_weight,
                            "order_mode": order_mode,
                            "route_rule": rule,
                            "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                            "validation_selected_signals_per_day": val_stats["signals_per_day"],
                            "validation_failures": val_stats["failed_campaigns"],
                            "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                            "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                            "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                            "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                            "oos_failures": oos_stats["failed_campaigns"],
                            "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                            "oos_first_accuracy": oos_stats["first_accuracy"],
                            "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                        }
                        rows.append(row)
                        policies[name] = {**row, "selection_set": "validation only", "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1}

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    chosen_model = str(chosen["meta_model"])
    chosen_meta = fit_meta_model(chosen_model, historical)
    chosen_oos_scored = score_meta(chosen_meta, candidate_frame(oos_raw, 0.50))
    chosen_oos_context = build_context(chosen_oos_scored, float(chosen["base_threshold"]), float(chosen["meta_weight"]), str(chosen["order_mode"]))
    _, selected_routes = v40.evaluate_contexts(chosen_oos_context, chosen_oos_context, str(chosen["route_rule"]), oos_days, with_routes=True)
    audit = pd.DataFrame(selected_routes)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v43.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"], ascending=[False, True, False])
    comparison.to_csv(RESULTS_DIR / "meta_correctness_feasibility_v43.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v43.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v43.json").write_text(json.dumps({"models": list(MODELS), "base_thresholds": list(BASE_THRESHOLDS), "meta_weights": list(META_WEIGHTS), "order_modes": list(ORDER_MODES), "rules": list(RULES), "historical_rows": len(historical), "max_total_attempts": MAX_ATTEMPTS, "max_topups": MAX_ATTEMPTS - 1, "selection_set": "validation only", "selected_policy": chosen_name, "comparison": comparison.to_dict(orient="records")}, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 个体正确率Meta模型 V43",
        "",
        "用严格历史walk-forward预测训练个体方向是否正确的Meta模型；Meta模型和融合权重只在validation选择。候选首笔使用全局5/6一致性，补仓总数仍封顶4次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐信号OOS审计保存在signal_audit_selected_v43.csv；Meta概率是风险排序分数，不是单笔保证。",
    ]
    (RESULTS_DIR / "REPORT_V43.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_policy": chosen_name, "validation_failures": int(chosen["validation_failures"]), "oos_failures": int(chosen["oos_failures"]), "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]), "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
