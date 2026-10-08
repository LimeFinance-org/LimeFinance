#!/usr/bin/env python3
"""V86: train campaign-risk models on older historical V80-style blends.

V81 trained its risk model on the validation period.  V86 moves the risk-model
training set strictly earlier: it builds the same 14-day rolling hist/lgbm
blend on the March--June historical segment, labels the exact five-attempt
route, and then applies the frozen risk model to validation and OOS.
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

import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_campaign_risk_v69 as v69  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v86"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
BLEND_WEIGHT = 0.75
GATE = "symbol_same_direction"
INITIAL_THRESHOLDS = (0.52, 0.54)
RETRY_THRESHOLDS = (0.52, 0.54)
FILTER_QUANTILES = (0.10, 0.30, 0.50, 1.00)
RANK_BETAS = (0.50, 2.00)
HISTORICAL_START = pd.Timestamp("2026-03-15T00:00:00Z")

RISK_FEATURES = list(dict.fromkeys([
    "p_up", "p_correct", "predicted_label", "other_p_up", "other_p_correct",
    "other_predicted_label", "p_margin", "other_p_margin", "pair_p_correct_diff",
    "pair_same_direction", "cross_return_diff_48", "direction_run", "hour_sin",
    "hour_cos", "is_eth", "prior_label_rate_3", "prior_label_rate_6",
    "prior_label_rate_12", "prior_label_rate_24", "prior_label_rate_72",
    "prior_label_rate_144", "prior_correct_rate_3", "prior_correct_rate_6",
    "prior_correct_rate_12", "prior_correct_rate_24", "prior_correct_rate_72",
    "prior_correct_rate_144", "prior_abs_return_mean_3", "prior_abs_return_mean_6",
    "prior_abs_return_mean_12", "prior_abs_return_mean_24", "prior_abs_return_mean_72",
    "prior_abs_return_mean_144", "ret_1", "ret_3", "ret_6", "ret_12", "ret_24",
    "ret_48", "ema_gap_3_9", "ema_gap_6_18", "ema_gap_12_36", "rsi_6", "rsi_14",
    "z_20", "atr_14", "body", "range", "vol_rel_24", "return_vol_12",
    "buy_imbalance_3", "buy_imbalance_6", "buy_imbalance_12", "buy_imbalance_24",
    "path_ret_1", "path_ret_3", "path_ret_5", "path_ret_10", "path_ret_30",
    "path_ret_60", "ctx_ret_10", "ctx_ret_30", "ctx_ret_60", "tech_ema_gap_5_13",
    "tech_ema_gap_13_34", "tech_adx_14", "tech_bb_pos_24", "tech_return_vol_24",
    "cross_return_diff_6", "cross_return_diff_12", "cross_return_diff_24",
    "cross_corr_24",
]))


def _blend_historical(hist: pd.DataFrame, lgbm: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    right = lgbm[keys + ["p_up"]].rename(columns={"p_up": "p_up_lgbm"})
    output = hist[keys + ["label", "future_return", "cross_return_diff_48", "p_up"]].merge(
        right, on=keys, how="inner", validate="one_to_one"
    )
    p_up = BLEND_WEIGHT * output["p_up"].astype(float) + (1.0 - BLEND_WEIGHT) * output["p_up_lgbm"].astype(float)
    output["p_up"] = p_up
    output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label"] = (p_up >= 0.5).astype(int)
    return output.drop(columns=["p_up_lgbm"]).sort_values(keys).reset_index(drop=True)


def _generic(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.rename(
        columns={
            "p_up__blend_candidate": "p_up",
            "p_correct__blend_candidate": "p_correct",
            "predicted_label__blend_candidate": "predicted_label",
        }
    ).copy()
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _raw_features() -> dict[str, pd.DataFrame]:
    """Load the already-built causal raw feature tables for each split."""
    out: dict[str, pd.DataFrame] = {}
    for name in ("historical", "validation", "oos"):
        table = pd.read_pickle(v69.RESULTS_DIR / f"campaign_risk_{name}_v69.pkl")
        keep = ["event_time", "symbol", "future_return", *v69.v21.FEATURE_COLUMNS]
        out[name] = table[keep].drop_duplicates(["event_time", "symbol"])
    return out


def _attach_raw(frame: pd.DataFrame, raw: pd.DataFrame) -> pd.DataFrame:
    base = frame.drop(columns=["future_return"], errors="ignore")
    keys = ["event_time", "symbol"]
    keep = [column for column in raw.columns if column in keys or column not in base.columns]
    return base.merge(raw[keep], on=keys, how="inner", validate="one_to_one").sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _make_model(kind: str):
    if kind == "histgb":
        estimator = HistGradientBoostingClassifier(
            max_iter=120,
            learning_rate=0.03,
            max_leaf_nodes=9,
            min_samples_leaf=100,
            l2_regularization=8.0,
            random_state=86,
        )
    elif kind == "lgbm":
        estimator = LGBMClassifier(
            objective="binary",
            n_estimators=260,
            learning_rate=0.03,
            num_leaves=15,
            min_child_samples=80,
            reg_alpha=0.30,
            reg_lambda=8.0,
            random_state=86,
            n_jobs=1,
            verbosity=-1,
        )
    else:
        raise ValueError(kind)
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])


def _fit_risk(train: pd.DataFrame, validation: pd.DataFrame, oos: pd.DataFrame, kind: str):
    target = train[train["campaign_target_complete"].eq(1)].dropna(subset=["campaign_failure_5"]).copy()
    y = target["campaign_failure_5"].astype(int)
    if y.nunique() < 2:
        raise RuntimeError("historical risk target has only one class")
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    positive_weight = min(30.0, negative / positive)
    model = _make_model(kind)
    model.fit(
        target[RISK_FEATURES],
        y,
        classifier__sample_weight=np.where(y.to_numpy() == 1, positive_weight, 1.0),
    )
    val = validation.copy()
    test = oos.copy()
    val["risk_fail_prob"] = model.predict_proba(val[RISK_FEATURES])[:, 1]
    test["risk_fail_prob"] = model.predict_proba(test[RISK_FEATURES])[:, 1]
    meta = {
        "risk_train_rows": len(target),
        "risk_train_failures": int(y.sum()),
        "risk_train_failure_rate": float(y.mean()),
        "risk_positive_weight": float(positive_weight),
    }
    return val, test, meta


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].copy(), frame[frame["event_time"] >= cut].copy()


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


class _CachedRiskContext(v69.RiskContext):
    """Cache the full score vector; the parent recomputes it per time slot."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cached_score: np.ndarray | None = None

    def _score(self) -> np.ndarray:
        if self._cached_score is None:
            self._cached_score = super()._score()
        return self._cached_score


def _eval(frame: pd.DataFrame, initial: float, retry: float, mode: str, value: float) -> tuple[dict, pd.DataFrame]:
    context = _CachedRiskContext(frame, GATE, initial, retry, mode, value)
    return v69._simulate(context, _days(frame), with_routes=True)


def _risk_values(frame: pd.DataFrame, mode: str) -> tuple[float, ...]:
    if mode.startswith("filter"):
        values = frame["risk_fail_prob"].dropna().to_numpy(dtype=float)
        return tuple(sorted(set(float(np.quantile(values, q)) for q in FILTER_QUANTILES)))
    return RANK_BETAS


def _row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    raw = _raw_features()
    events, features = v35.build_dataset()
    event_frame = events[events["horizon_minutes"].eq(HORIZON)].copy()
    split = v3.base.make_split(events)
    hist_cached = pd.read_pickle(v69.RESULTS_DIR / "campaign_risk_historical_v69.pkl")
    hist_base = hist_cached[["event_time", "symbol", "label", "future_return", "cross_return_diff_48", "p_up"]].copy()
    hist_lgbm = v62._dynamic_predictions(
        event_frame, features, HISTORICAL_START, split.train_end, "lgbm", 14
    )[["event_time", "symbol", "p_up"]].copy()
    historical = _blend_historical(hist_base, hist_lgbm)
    historical = _attach_raw(historical, raw["historical"])

    validation_components, oos_components = v77._load()
    validation = _generic(v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", BLEND_WEIGHT))
    oos = _generic(v77._blend(oos_components, "dyn_hist_exp14", "dyn_lgbm_exp14", BLEND_WEIGHT))
    validation = _attach_raw(validation, raw["validation"])
    oos = _attach_raw(oos, raw["oos"])

    # Route labels use the same V80 gate and retry threshold.  Each historical
    # row is a potential initial candidate; the policy frontier later applies
    # its own initial threshold and risk filter.
    historical = v69._route_failure_targets(historical, gate=GATE, retry_threshold=0.54)
    historical = v69._add_causal_context(historical)
    validation_features = v69._add_causal_context(validation)
    oos_features = v69._add_causal_context(oos)

    rows: list[dict] = []
    for kind in ("histgb",):
        scored_val, scored_oos, meta = _fit_risk(historical, validation_features, oos_features, kind)
        val_first, val_second = _split(scored_val)
        for initial in INITIAL_THRESHOLDS:
            for retry in RETRY_THRESHOLDS:
                for mode, values in (("none", (0.0,)), ("filter_initial", _risk_values(scored_val, "filter_initial")), ("filter_all", _risk_values(scored_val, "filter_all")), ("rank", RANK_BETAS)):
                    for value in values:
                        first, _ = _eval(val_first, initial, retry, mode, value)
                        second, _ = _eval(val_second, initial, retry, mode, value)
                        full, _ = _eval(scored_val, initial, retry, mode, value)
                        oos_stats, _ = _eval(scored_oos, initial, retry, mode, value)
                        rows.append({
                            "risk_model": kind,
                            "initial_threshold": initial,
                            "retry_threshold": retry,
                            "mode": mode,
                            "risk_value": value,
                            **meta,
                            **_row("validation_first_half", first),
                            **_row("validation_second_half", second),
                            **_row("validation_full", full),
                            **_row("oos", oos_stats),
                        })

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["validation_first_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
        & frontier["validation_second_half_initial_signals_per_day"].ge(TARGET_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    pool = pool.copy()
    pool["worst_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].max(axis=1)
    pool["sum_validation_failures"] = pool[["validation_first_half_failed_campaigns", "validation_second_half_failed_campaigns"]].sum(axis=1)
    chosen = pool.sort_values(
        ["worst_validation_failures", "sum_validation_failures", "validation_full_first_accuracy", "validation_full_initial_signals_per_day"],
        ascending=[True, True, False, False],
    ).iloc[0]
    policy = f"v86_hist_{chosen['risk_model']}_blend{BLEND_WEIGHT:.2f}_{chosen['mode']}_i{float(chosen['initial_threshold']):.2f}_r{float(chosen['retry_threshold']):.2f}_v{float(chosen['risk_value']):.6g}"

    # Refit the selected model on the same historical set and score OOS once;
    # the selected row already contains the frozen historical-model OOS stats.
    chosen_oos = frontier[
        frontier["risk_model"].eq(chosen["risk_model"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["mode"].eq(chosen["mode"])
        & frontier["risk_value"].eq(chosen["risk_value"])
    ].iloc[0]
    # Recompute audit from the selected scored frame to preserve all route rows.
    selected_kind = str(chosen["risk_model"])
    scored_val, scored_oos, meta = _fit_risk(historical, validation_features, oos_features, selected_kind)
    _, audit = _eval(scored_oos, float(chosen["initial_threshold"]), float(chosen["retry_threshold"]), str(chosen["mode"]), float(chosen["risk_value"]))
    audit.insert(0, "policy", policy)
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v86.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_robust_validation"] = (
        frontier["risk_model"].eq(chosen["risk_model"])
        & frontier["initial_threshold"].eq(chosen["initial_threshold"])
        & frontier["retry_threshold"].eq(chosen["retry_threshold"])
        & frontier["mode"].eq(chosen["mode"])
        & frontier["risk_value"].eq(chosen["risk_value"])
    ).astype(int)
    frontier = frontier.sort_values(["selected_on_robust_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_historical_blend_risk_feasibility_v86.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V86.md").write_text(
        "\n".join([
            "# 严格10m历史融合战役风险 V86",
            "",
            "风险模型只用 2026-03-15 至 validation 起点之前的历史 V80 风格 14 日滚动 hist/lgbm 融合数据训练；验证前后两段共同筛选，OOS只作审计。",
            "",
            f"稳健选择策略：`{policy}`。",
            "",
            pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
            "",
            f"历史风险训练：{meta}。",
            "",
            "完整前沿在 sequential_10m_historical_blend_risk_feasibility_v86.csv；逐战役 OOS 审计在 signal_audit_selected_v86.csv。",
        ])
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v86.json").write_text(json.dumps({
        "horizon_minutes": HORIZON,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "historical_start": str(HISTORICAL_START),
        "blend_weight_hist": BLEND_WEIGHT,
        "selection_set": "validation first half + second half",
        "selected_policy": policy,
        "risk_training": meta,
    }, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "PASS",
        "selected_policy": policy,
        "validation_first_half_failures": int(chosen["validation_first_half_failed_campaigns"]),
        "validation_second_half_failures": int(chosen["validation_second_half_failed_campaigns"]),
        "validation_full_initial_per_day": float(chosen["validation_full_initial_signals_per_day"]),
        "oos_failures": int(chosen_oos["oos_failed_campaigns"]),
        "oos_initial_per_day": float(chosen_oos["oos_initial_signals_per_day"]),
        "oos_recovery_accuracy": float(chosen_oos["oos_recovery_accuracy"]),
    }, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
