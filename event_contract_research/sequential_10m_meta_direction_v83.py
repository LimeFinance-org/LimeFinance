#!/usr/bin/env python3
"""V83: causal meta direction/correctness model for the five-attempt campaign.

The base V80 probability is augmented with only signal-time features and
lagged, already-settled outcomes.  The meta model is trained on an earlier
period, selected on two validation halves, and retrained before the OOS audit.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_campaign_risk_v69 as v69  # noqa: E402
import sequential_10m_empirical_risk_v74 as v74  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v83"
TARGET_PER_DAY = 40.0
GATES = ("same", "none")
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)
MODEL_SPECS = {
    "meta_correct_hist": ("correct", "hist"),
    "meta_correct_lgbm": ("correct", "lgbm"),
    "meta_direction_hist": ("direction", "hist"),
    "meta_direction_lgbm": ("direction", "lgbm"),
}

CONTEXT_COLUMNS = {
    "row_correct", "row_direction", "other_symbol", "other_p_up", "other_p_correct",
    "other_predicted_label", "p_margin", "other_p_margin", "pair_p_correct_diff",
    "pair_same_direction", "direction_run", "is_eth", "hour_sin", "hour_cos",
    "campaign_failure_5", "campaign_target_complete",
}


def _raw(frame: pd.DataFrame) -> pd.DataFrame:
    columns = [
        "event_time", "symbol", "label", "future_return", "cross_return_diff_48",
        "p_up", "p_correct", "predicted_label",
        *[column for column in v69.v21.FEATURE_COLUMNS if column in frame.columns],
    ]
    columns = list(dict.fromkeys(column for column in columns if column in frame.columns))
    return frame[columns].copy()


def _generic_blend(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.rename(
        columns={
            "p_up__blend_candidate": "p_up",
            "p_correct__blend_candidate": "p_correct",
            "predicted_label__blend_candidate": "predicted_label",
        }
    )[["event_time", "symbol", "label", "cross_return_diff_48", "p_up", "p_correct", "predicted_label"]].copy()


def _replace_predictions(raw: pd.DataFrame, predictions: pd.DataFrame) -> pd.DataFrame:
    base = _raw(raw).drop(columns=["p_up", "p_correct", "predicted_label"], errors="ignore")
    pred = predictions[["event_time", "symbol", "p_up", "p_correct", "predicted_label"]].copy()
    return base.merge(pred, on=["event_time", "symbol"], how="inner", validate="one_to_one").sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _context(frame: pd.DataFrame) -> pd.DataFrame:
    output = v69._add_causal_context(frame)
    return output.drop(columns=[column for column in CONTEXT_COLUMNS if column in output.columns], errors="ignore") if False else output


def _meta_features(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["state_code"] = 0.0
    for lag in range(1, 7):
        lag_value = output.groupby("symbol", sort=False)["label"].shift(lag).fillna(-1.0)
        output["state_code"] += lag_value.clip(lower=0.0) * (2.0 ** (lag - 1))
    feature_columns = list(dict.fromkeys([
        *v69.RISK_FEATURES,
        "state_code",
    ]))
    missing = [column for column in feature_columns if column not in output.columns]
    if missing:
        raise RuntimeError(f"missing meta features: {missing[:10]}")
    return output


META_FEATURES = list(dict.fromkeys([*v69.RISK_FEATURES, "state_code"]))


def _estimator(kind: str):
    if kind == "hist":
        classifier = HistGradientBoostingClassifier(
            max_iter=160,
            learning_rate=0.035,
            max_leaf_nodes=15,
            min_samples_leaf=70,
            l2_regularization=5.0,
            random_state=83,
        )
    elif kind == "lgbm":
        classifier = LGBMClassifier(
            objective="binary",
            n_estimators=160,
            learning_rate=0.035,
            num_leaves=15,
            min_child_samples=70,
            reg_alpha=0.20,
            reg_lambda=5.0,
            random_state=83,
            n_jobs=1,
            verbosity=-1,
        )
    else:
        raise ValueError(kind)
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", classifier)])


def _predict(train: pd.DataFrame, evaluation: pd.DataFrame, task: str, kind: str, name: str) -> pd.DataFrame:
    target = (train["predicted_label"].astype(int).eq(train["label"].astype(int))).astype(int) if task == "correct" else train["label"].astype(int)
    model = _estimator(kind)
    model.fit(train[META_FEATURES], target)
    probability = model.predict_proba(evaluation[META_FEATURES])[:, 1]
    output = evaluation[["event_time", "symbol", "label", "cross_return_diff_48", "p_up", "p_correct", "predicted_label"]].copy()
    if task == "correct":
        output["meta_score"] = probability
        output["meta_p_up"] = output["p_up"].astype(float)
        output["meta_predicted_label"] = output["predicted_label"].astype(int)
    else:
        output["meta_p_up"] = probability
        output["meta_score"] = np.maximum(probability, 1.0 - probability)
        output["meta_predicted_label"] = (probability >= 0.5).astype(int)
    output["meta_model"] = name
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy().reset_index(drop=True), frame[frame["event_time"] >= cut].copy().reset_index(drop=True)


def _gate_ok(context: v58.FastContext, gate: str, preds: np.ndarray) -> np.ndarray:
    if gate == "none":
        return np.ones(len(context.frame), dtype=bool)
    output = np.zeros(len(context.frame), dtype=bool)
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        if hi - lo >= 2 and len(set(preds[lo:hi].tolist())) == 1:
            output[lo:hi] = True
    return output


def _prepare(frame: pd.DataFrame, gate: str, initial: float, retry: float, context: v58.FastContext | None = None) -> dict:
    if context is None:
        context = v58.FastContext(frame)
    work = context.frame
    score = work["meta_score"].astype(float).to_numpy()
    preds = work["meta_predicted_label"].astype(int).to_numpy()
    gate_ok = _gate_ok(context, gate, preds)
    candidates = []
    for threshold in (initial, retry):
        result = np.full(context.n_times, -1, dtype=np.int32)
        for time_index in range(context.n_times):
            lo, hi = context.starts[time_index], context.ends[time_index]
            eligible = np.flatnonzero(gate_ok[lo:hi] & np.isfinite(score[lo:hi]) & (score[lo:hi] >= threshold))
            if len(eligible):
                result[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
        candidates.append(result)
    return {
        "frame": work,
        "context": context,
        "scores": score,
        "base_preds": preds,
        "labels": work["label"].astype(int).to_numpy(),
        "p_up": work["meta_p_up"].astype(float).to_numpy(),
        "initial_candidates": candidates[0],
        "retry_candidates": candidates[1],
        "days": v70._days(work),
    }


def _stats(frame: pd.DataFrame, gate: str, initial: float, retry: float, context: v58.FastContext) -> dict:
    prepared = _prepare(frame, gate, initial, retry, context)
    stats, _ = v70._simulate(prepared, ("current",) * 4)
    return stats


def _prefixed(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    historical, validation_raw, oos_raw = v74._load()
    components_val, components_oos = v77._load()
    blend_val = _generic_blend(v77._blend(components_val, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    blend_oos = _generic_blend(v77._blend(components_oos, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    historical_base = _raw(historical)
    validation_base = _replace_predictions(validation_raw, blend_val)
    oos_base = _replace_predictions(oos_raw, blend_oos)

    # Contexts are built on a causal prefix so prior correctness/label features
    # at the start of validation and OOS include only already-visible history.
    hist_val_context = _meta_features(_context(pd.concat([historical_base, validation_base], ignore_index=True)))
    historical_times = set(historical_base["event_time"])
    validation_times = set(validation_base["event_time"])
    hist_context = hist_val_context[hist_val_context["event_time"].isin(historical_times)].copy().reset_index(drop=True)
    validation_context = hist_val_context[hist_val_context["event_time"].isin(validation_times)].copy().reset_index(drop=True)
    all_context = _meta_features(_context(pd.concat([historical_base, validation_base, oos_base], ignore_index=True)))
    oos_times = set(oos_base["event_time"])
    oos_context = all_context[all_context["event_time"].isin(oos_times)].copy().reset_index(drop=True)

    validation_models: dict[str, pd.DataFrame] = {}
    oos_models: dict[str, pd.DataFrame] = {}
    for name, (task, kind) in MODEL_SPECS.items():
        validation_models[name] = _predict(hist_context, validation_context, task, kind, name)
        full_train = hist_val_context.copy()
        oos_models[name] = _predict(full_train, oos_context, task, kind, name)

    rows: list[dict] = []
    for name in MODEL_SPECS:
        val_first, val_second = _split(validation_models[name])
        val_first_context = v58.FastContext(val_first)
        val_second_context = v58.FastContext(val_second)
        val_full_context = v58.FastContext(validation_models[name])
        oos_context_model = v58.FastContext(oos_models[name])
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    first = _stats(val_first, gate, initial, retry, val_first_context)
                    second = _stats(val_second, gate, initial, retry, val_second_context)
                    full = _stats(validation_models[name], gate, initial, retry, val_full_context)
                    oos = _stats(oos_models[name], gate, initial, retry, oos_context_model)
                    rows.append({
                        "model_name": name,
                        "gate": gate,
                        "initial_threshold": initial,
                        "retry_threshold": retry,
                        **_prefixed("validation_first_half", first),
                        **_prefixed("validation_second_half", second),
                        **_prefixed("validation_full", full),
                        **_prefixed("oos", oos),
                    })
    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
        & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].max(axis=1)
    pool["sum_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(
        ["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    chosen_name = f"v83_{chosen['model_name']}_{chosen['gate']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}"
    selected_oos = oos_models[str(chosen["model_name"])]
    selected_context = v58.FastContext(selected_oos)
    selected_prepared = _prepare(selected_oos, str(chosen["gate"]), float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), selected_context)
    _, audit = v70._simulate(selected_prepared, ("current",) * 4, with_routes=True)
    audit.insert(0, "policy", chosen_name)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v83.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_robust_validation"] = (
        frontier["model_name"].eq(chosen["model_name"])
        & frontier["gate"].eq(chosen["gate"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_meta_direction_feasibility_v83.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V83.md").write_text(
        "\n".join([
            "# 严格10m因果元方向/正确率模型 V83",
            "",
            "使用早期已结算标签训练元模型，输入当前模型概率、BTC/ETH 同步状态及只由历史结果构成的滞后特征；validation 前后两段共同选门槛，OOS只作审计。",
            "",
            f"稳健选择策略：`{chosen_name}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            "完整前沿在 sequential_10m_meta_direction_feasibility_v83.csv；逐战役OOS审计在 signal_audit_selected_v83.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v83.json").write_text(json.dumps({
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": 5,
        "max_topups": 4,
        "selection_set": "validation first half + second half",
        "selected_policy": chosen_name,
        "meta_models": list(MODEL_SPECS),
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": chosen_name,
        "validation_first_half_failures": int(chosen["validation_first_half_failed_campaigns"]),
        "validation_second_half_failures": int(chosen["validation_second_half_failed_campaigns"]),
        "validation_full_initial_per_day": float(chosen["validation_full_initial_signals_per_day"]),
        "oos_failures": int(chosen["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
