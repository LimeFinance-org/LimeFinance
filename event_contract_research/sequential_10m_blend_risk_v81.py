#!/usr/bin/env python3
"""V81: causal campaign-risk ranking on the robust V80 blend."""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_campaign_risk_v69 as v69  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v81"
GATE = "symbol_same_direction"
BASE_INITIAL = (0.52, 0.54)
BASE_RETRY = (0.52, 0.54)
TARGET_PER_DAY = 40.0
FILTER_QUANTILES = (0.10, 0.20, 0.30, 0.50, 0.70, 1.00)
RANK_BETAS = (0.25, 0.50, 1.00, 2.00, 5.00)


def _generic(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output = output.rename(
        columns={
            "p_up__blend_candidate": "p_up",
            "p_correct__blend_candidate": "p_correct",
            "predicted_label__blend_candidate": "predicted_label",
        }
    )
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _add_features(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.sort_values(["symbol", "event_time"]).reset_index(drop=True).copy()
    output["row_correct"] = output["predicted_label"].astype(int).eq(output["label"].astype(int)).astype(float)
    output["row_direction"] = output["label"].astype(float)
    other = output[["event_time", "symbol", "p_up", "p_correct", "predicted_label"]].copy()
    other["symbol"] = other["symbol"].map({"BTCUSDT": "ETHUSDT", "ETHUSDT": "BTCUSDT"})
    other = other.rename(
        columns={
            "p_up": "other_p_up",
            "p_correct": "other_p_correct",
            "predicted_label": "other_predicted_label",
        }
    )
    output = output.merge(other, on=["event_time", "symbol"], how="left", validate="one_to_one")
    output["p_margin"] = output["p_correct"] - 0.5
    output["other_p_margin"] = output["other_p_correct"] - 0.5
    output["pair_p_correct_diff"] = output["p_correct"] - output["other_p_correct"]
    output["pair_same_direction"] = output["predicted_label"].eq(output["other_predicted_label"]).astype(float)
    for window in (3, 6, 12, 24, 72, 144):
        output[f"prior_label_rate_{window}"] = output.groupby("symbol", sort=False)["row_direction"].transform(
            lambda series, window=window: series.shift(1).rolling(window, min_periods=3).mean()
        )
        output[f"prior_correct_rate_{window}"] = output.groupby("symbol", sort=False)["row_correct"].transform(
            lambda series, window=window: series.shift(1).rolling(window, min_periods=3).mean()
        )
    output["direction_run"] = 1.0
    for symbol, group in output.groupby("symbol", sort=False):
        labels = group["row_direction"].to_numpy(dtype=float)
        run = np.ones(len(group), dtype=float)
        for index in range(1, len(group)):
            if labels[index] == labels[index - 1]:
                run[index] = run[index - 1] + 1.0
        shifted = np.roll(run, 1)
        shifted[0] = 1.0
        output.loc[group.index, "direction_run"] = shifted
    hour = output["event_time"].dt.hour + output["event_time"].dt.minute / 60.0
    output["hour_sin"] = np.sin(2.0 * np.pi * hour / 24.0)
    output["hour_cos"] = np.cos(2.0 * np.pi * hour / 24.0)
    output["is_eth"] = output["symbol"].eq("ETHUSDT").astype(float)
    output["state_code"] = 0.0
    for lag in range(1, 7):
        lag_value = output.groupby("symbol", sort=False)["label"].shift(lag).fillna(-1.0)
        output["state_code"] += lag_value.clip(lower=0.0) * (2.0 ** (lag - 1))
    return output.replace([np.inf, -np.inf], np.nan)


RISK_FEATURES = [
    "p_up", "p_correct", "predicted_label", "other_p_up", "other_p_correct",
    "other_predicted_label", "p_margin", "other_p_margin", "pair_p_correct_diff",
    "pair_same_direction", "cross_return_diff_48", "state_code", "direction_run",
    "hour_sin", "hour_cos", "is_eth",
    "prior_label_rate_3", "prior_label_rate_6", "prior_label_rate_12", "prior_label_rate_24",
    "prior_label_rate_72", "prior_label_rate_144", "prior_correct_rate_3", "prior_correct_rate_6",
    "prior_correct_rate_12", "prior_correct_rate_24", "prior_correct_rate_72", "prior_correct_rate_144",
]


def _fit_risk(train: pd.DataFrame, validation: pd.DataFrame, oos: pd.DataFrame):
    target = train[train["campaign_target_complete"].eq(1)].dropna(subset=["campaign_failure_5"]).copy()
    if target["campaign_failure_5"].nunique() < 2:
        raise RuntimeError("risk training has only one class")
    y = target["campaign_failure_5"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    weight = min(20.0, negative / positive)
    model = Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("classifier", HistGradientBoostingClassifier(
            max_iter=160,
            learning_rate=0.035,
            max_leaf_nodes=7,
            min_samples_leaf=35,
            l2_regularization=6.0,
            random_state=81,
        )),
    ])
    model.fit(target[RISK_FEATURES], y, classifier__sample_weight=np.where(y.to_numpy() == 1, weight, 1.0))
    val = validation.copy()
    test = oos.copy()
    val["risk_fail_prob"] = model.predict_proba(val[RISK_FEATURES])[:, 1]
    test["risk_fail_prob"] = model.predict_proba(test[RISK_FEATURES])[:, 1]
    return val, test, {"risk_train_rows": len(target), "risk_train_failures": int(y.sum())}


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy(), frame[frame["event_time"] >= cut].copy()


def _eval(frame: pd.DataFrame, initial: float, retry: float, mode: str, value: float) -> tuple[dict, pd.DataFrame]:
    context = v69.RiskContext(frame, GATE, initial, retry, mode, value)
    return v69._simulate(context, max(int((frame.event_time.max().normalize() - frame.event_time.min().normalize()).days) + 1, 1), with_routes=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    val_components, oos_components = v77._load()
    val_base = _generic(v77._blend(val_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    oos_base = _generic(v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    val_first, val_second = _split(val_base)

    # Build all causal context features before splitting; all label features are lagged.
    val_features = _add_features(val_base)
    combined_features = _add_features(pd.concat([val_base, oos_base], ignore_index=True))
    oos_features = combined_features[combined_features["event_time"].isin(oos_base["event_time"].unique())].copy()
    val_first_targets = v69._route_failure_targets(val_first, gate=GATE, retry_threshold=0.54)
    val_full_targets = v69._route_failure_targets(val_base, gate=GATE, retry_threshold=0.54)
    val_first_features = _add_features(val_first_targets)
    val_full_features = _add_features(val_full_targets)
    # Use the full validation feature history when scoring the second half.
    val_second_features = val_features[val_features["event_time"].isin(val_second["event_time"].unique())].copy()

    scored_second, _, meta_second = _fit_risk(val_first_features, val_second_features, oos_features)
    risk_values = tuple(sorted(set(float(np.quantile(scored_second["risk_fail_prob"], q)) for q in FILTER_QUANTILES)))
    candidates: list[dict] = []
    for initial in BASE_INITIAL:
        for retry in BASE_RETRY:
            for mode, values in (("none", (0.0,)), ("filter_initial", risk_values), ("filter_all", risk_values), ("rank", RANK_BETAS)):
                for value in values:
                    stats, _ = _eval(scored_second, initial, retry, mode, value)
                    candidates.append({
                        "initial_threshold": initial,
                        "retry_threshold": retry,
                        "mode": mode,
                        "risk_value": value,
                        **{f"validation_second_{key}": item for key, item in stats.items()},
                    })
    frontier_second = pd.DataFrame(candidates)
    eligible = frontier_second[frontier_second["validation_second_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier_second
    chosen = pool.sort_values(
        ["validation_second_failed_campaigns", "validation_second_first_accuracy", "validation_second_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]

    scored_oos, _, meta_full = _fit_risk(val_full_features, oos_features, oos_features)
    oos_stats, audit = _eval(
        scored_oos,
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        str(chosen["mode"]),
        float(chosen["risk_value"]),
    )
    policy = (
        f"v81_v80_blend_{chosen['mode']}_i{float(chosen['initial_threshold']):.2f}_"
        f"r{float(chosen['retry_threshold']):.2f}_v{float(chosen['risk_value']):.6g}"
    )
    audit.insert(0, "policy", policy)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v81.csv", index=False, encoding="utf-8-sig")
    frontier_second["selected_on_second_validation"] = (
        frontier_second["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier_second["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier_second["mode"].eq(chosen["mode"])
        & frontier_second["risk_value"].eq(chosen["risk_value"])
    ).astype(int)
    frontier_second.to_csv(RESULTS_DIR / "sequential_10m_blend_risk_feasibility_v81.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V81.md").write_text(
        "\n".join([
            "# 严格10m V80融合的战役风险过滤 V81",
            "",
            "先用 validation 前半段已完成战役训练风险模型，在后半段选择风险过滤/排序；随后用完整 validation 重训并审计 OOS。",
            "",
            f"二段验证选择策略：`{policy}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            pd.DataFrame([{f"oos_{key}": value for key, value in oos_stats.items()}]).to_markdown(index=False, floatfmt=".4f"),
            "",
            f"风险训练元数据：前半段 {meta_second}；完整 validation {meta_full}。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v81.json").write_text(
        json.dumps({
            "single_order_per_10m_slot": True,
            "wait_for_previous_result": True,
            "max_total_attempts": 5,
            "max_topups": 4,
            "selection_set": "validation first half -> validation second half; OOS audit",
            "selected_policy": policy,
            "risk_train_second": meta_second,
            "risk_train_full": meta_full,
        }, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "status": "PASS",
        "selected_policy": policy,
        "validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
        "validation_second_initial_per_day": float(chosen["validation_second_initial_signals_per_day"]),
        "oos_failures": int(oos_stats["failed_campaigns"]),
        "oos_initial_per_day": float(oos_stats["initial_signals_per_day"]),
        "oos_recovery_accuracy": float(oos_stats["recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
