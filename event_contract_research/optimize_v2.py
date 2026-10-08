#!/usr/bin/env python3
"""Second-pass optimization without changing the frozen baseline outputs.

This module reuses the verified data/feature construction from run_research.py
and compares pooled versus per-symbol/per-horizon models.  It also searches
group-specific probability thresholds on the validation period with a common
daily signal-frequency buffer.  The OOS period is only scored after the model
and thresholds are frozen.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from lightgbm import LGBMClassifier


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import run_research as base  # noqa: E402


RESULTS_DIR = Path(__file__).resolve().parent / "results_v2"
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.601, 0.005), 3))
VALIDATION_SIGNAL_BUFFER_PER_DAY = 60.0


def make_estimator(model_name: str):
    if model_name.startswith("logistic"):
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(
                        C=0.03,
                        max_iter=600,
                        solver="lbfgs",
                        random_state=7,
                    ),
                ),
            ]
        )
    if model_name.startswith("histgb"):
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=180,
                        learning_rate=0.035,
                        max_leaf_nodes=7,
                        min_samples_leaf=80,
                        l2_regularization=2.0,
                        random_state=7,
                    ),
                ),
            ]
        )
    if model_name.startswith("lgbm"):
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=180,
                        learning_rate=0.035,
                        num_leaves=7,
                        min_child_samples=80,
                        subsample=0.90,
                        colsample_bytree=0.90,
                        reg_alpha=0.10,
                        reg_lambda=3.0,
                        random_state=7,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    raise ValueError(f"unknown model {model_name}")


def model_is_grouped(model_name: str) -> bool:
    return model_name.endswith("_group")


def predict_window(
    events: pd.DataFrame,
    split: base.Split,
    model_name: str,
    *,
    train_cutoff: pd.Timestamp,
    eval_start: pd.Timestamp,
    eval_end: pd.Timestamp | None,
) -> pd.DataFrame:
    """Fit only on labels known by train_cutoff and score one time window."""
    outputs: list[pd.DataFrame] = []
    group_columns = ["horizon_minutes", "symbol"] if model_is_grouped(model_name) else ["horizon_minutes"]
    for group_key, group in events.groupby(group_columns, sort=True):
        if not isinstance(group_key, tuple):
            group_key = (group_key,)
        horizon = int(group["horizon_minutes"].iloc[0])
        label_end = group["event_time"] + pd.Timedelta(minutes=horizon)
        train = group[(group["event_time"] < train_cutoff) & (label_end <= train_cutoff)]
        evaluation = group[group["event_time"] >= eval_start].copy()
        if eval_end is not None:
            evaluation = evaluation[
                evaluation["event_time"] + pd.Timedelta(minutes=horizon) <= eval_end
            ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            continue
        model = make_estimator(model_name)
        model.fit(train[base.FEATURE_COLUMNS], train["label"].astype(int))
        evaluation["p_up"] = model.predict_proba(evaluation[base.FEATURE_COLUMNS])[:, 1]
        evaluation["p_correct"] = np.maximum(evaluation["p_up"], 1.0 - evaluation["p_up"])
        evaluation["direction"] = np.where(evaluation["p_up"] >= 0.5, "UP", "DOWN")
        evaluation["predicted_label"] = (evaluation["p_up"] >= 0.5).astype(int)
        evaluation["model_name"] = model_name
        outputs.append(evaluation)
    if not outputs:
        raise RuntimeError(f"no predictions for {model_name}")
    return pd.concat(outputs, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def first_stats(frame: pd.DataFrame, common_days: int) -> dict:
    if frame.empty:
        return {"signals": 0, "signals_per_day": 0.0, "accuracy": np.nan, "pnl": 0.0}
    correct = (frame["predicted_label"].astype(int) == frame["label"].astype(int)).astype(int)
    pnl = np.where(correct.eq(1), frame["horizon_minutes"].map(base.ODDS).to_numpy(), -1.0)
    return {
        "signals": int(len(frame)),
        "signals_per_day": float(len(frame) / max(common_days, 1)),
        "accuracy": float(correct.mean()),
        "pnl": float(pnl.sum()),
        "pnl_per_signal": float(pnl.mean()),
    }


def group_threshold_options(validation: pd.DataFrame, common_days: int) -> dict[tuple[str, int], list[dict]]:
    options: dict[tuple[str, int], list[dict]] = {}
    for key, group in validation.groupby(["symbol", "horizon_minutes"], sort=True):
        rows = []
        for threshold in THRESHOLDS:
            selected = group[group["p_correct"] >= threshold]
            stats = first_stats(selected, common_days)
            rows.append({"threshold": threshold, **stats})
        options[key] = rows
    return options


def choose_group_thresholds(validation: pd.DataFrame, common_days: int) -> tuple[dict[tuple[str, int], float], dict]:
    """Dynamic-programming threshold allocation with an aggregate frequency floor."""
    options = group_threshold_options(validation, common_days)
    target_count = int(np.ceil(VALIDATION_SIGNAL_BUFFER_PER_DAY * common_days))
    # state[count] = (pnl, accuracy_weighted_correct, choice_map)
    states: dict[int, tuple[float, float, dict[tuple[str, int], float]]] = {0: (0.0, 0.0, {})}
    for key in sorted(options):
        next_states: dict[int, tuple[float, float, dict[tuple[str, int], float]]] = {}
        for used_count, (used_pnl, used_correct, used_choices) in states.items():
            for option in options[key]:
                count = used_count + option["signals"]
                pnl = used_pnl + option["pnl"]
                correct = used_correct + option["accuracy"] * option["signals"] if option["signals"] else used_correct
                choices = dict(used_choices)
                choices[key] = float(option["threshold"])
                previous = next_states.get(count)
                if previous is None or (pnl, correct) > (previous[0], previous[1]):
                    next_states[count] = (pnl, correct, choices)
        # Keep every count: there are only a few groups and at most ~16k rows.
        states = next_states

    feasible = [(count, value) for count, value in states.items() if count >= target_count]
    if not feasible:
        raise RuntimeError("no group threshold policy meets validation frequency buffer")
    count, (pnl, correct, choices) = max(feasible, key=lambda item: (item[1][0], item[1][1], -item[0]))
    total_signals = count
    policy = {
        "thresholds": {f"{symbol}_{horizon}": threshold for (symbol, horizon), threshold in choices.items()},
        "validation_signals": int(total_signals),
        "validation_signals_per_day": float(total_signals / max(common_days, 1)),
        "validation_first_pnl": float(pnl),
        "validation_first_accuracy": float(correct / max(total_signals, 1)),
        "target_validation_signals_per_day": VALIDATION_SIGNAL_BUFFER_PER_DAY,
    }
    return choices, policy


def apply_group_policy(predictions: pd.DataFrame, policy: dict[tuple[str, int], float]) -> pd.DataFrame:
    masks = []
    for key, group in predictions.groupby(["symbol", "horizon_minutes"], sort=False):
        masks.append(group[group["p_correct"] >= policy[key]])
    if not masks:
        return predictions.iloc[0:0].copy()
    return pd.concat(masks, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    )


def add_buckets(validation: pd.DataFrame, oos: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    bins = [0.0, 0.52, 0.55, 0.60, 1.000001]
    labels = ["50-52%", "52-55%", "55-60%", "60%+"]
    validation = validation.copy()
    oos = oos.copy()
    validation["probability_bucket"] = pd.cut(
        validation["p_correct"], bins=bins, labels=labels, right=False, include_lowest=True
    )
    oos["probability_bucket"] = pd.cut(
        oos["p_correct"], bins=bins, labels=labels, right=False, include_lowest=True
    )
    validation["first_correct"] = (
        validation["predicted_label"].astype(int) == validation["label"].astype(int)
    ).astype(int)
    stats = (
        validation.groupby(["symbol", "horizon_minutes", "probability_bucket"], observed=False)
        .agg(bucket_accuracy=("first_correct", "mean"))
        .reset_index()
    )
    mapping = stats.set_index(["symbol", "horizon_minutes", "probability_bucket"])["bucket_accuracy"]
    oos["validation_bucket_accuracy"] = [
        float(mapping.get((row.symbol, int(row.horizon_minutes), row.probability_bucket), np.nan))
        for row in oos.itertuples()
    ]
    return validation, oos


def score_candidate(
    model_name: str,
    validation: pd.DataFrame,
    oos: pd.DataFrame,
    validation_days: int,
    oos_days: int,
) -> tuple[dict, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    policy, policy_meta = choose_group_thresholds(validation, validation_days)
    selected_val = apply_group_policy(validation, policy)
    selected_oos = apply_group_policy(oos, policy)
    complete = base.make_recovery_rows(selected_oos, oos)
    complete = complete[complete["recovery_window_complete"].eq(1)].copy()
    val_stats = first_stats(selected_val, validation_days)
    oos_stats = first_stats(selected_oos, oos_days)
    recovery_accuracy = float(complete["campaign_success_within_5_topups"].mean()) if not complete.empty else np.nan
    audit = base.non_overlapping_metrics(complete)
    summary = {
        "model": model_name,
        **{f"validation_{k}": v for k, v in val_stats.items()},
        **{f"oos_{k}": v for k, v in oos_stats.items()},
        "oos_complete_campaigns": int(len(complete)),
        "oos_recovery_accuracy": recovery_accuracy,
        "oos_recovery_loss_rate": 1.0 - recovery_accuracy if not np.isnan(recovery_accuracy) else np.nan,
        "oos_nonoverlap_signals": audit["signals"],
        "oos_nonoverlap_signals_per_day": audit["signals_per_day"],
        "oos_nonoverlap_first_accuracy": audit["first_accuracy"],
        "oos_nonoverlap_pnl": audit["equal_stake_campaign_pnl_total"],
        "policy": json.dumps(policy_meta, ensure_ascii=False, sort_keys=True),
        "thresholds": json.dumps({f"{s}_{h}": t for (s, h), t in policy.items()}, sort_keys=True),
    }
    return summary, selected_oos, complete, selected_val


def baseline_comparison_row() -> dict:
    """Load the already-frozen V1 OOS result for a direct before/after row."""
    summary_path = base.RESULTS_DIR / "oos_summary.csv"
    complete_path = base.RESULTS_DIR / "complete_campaigns_oos.csv"
    summary = pd.read_csv(summary_path)
    all_row = summary[summary["group"].eq("ALL")].iloc[0]
    complete = pd.read_csv(complete_path, parse_dates=["event_time"])
    audit = base.non_overlapping_metrics(complete)
    return {
        "model": "baseline_v1_global_logistic",
        "validation_signals": np.nan,
        "validation_signals_per_day": np.nan,
        "validation_accuracy": np.nan,
        "validation_pnl": np.nan,
        "validation_pnl_per_signal": np.nan,
        "oos_signals": int(all_row["selected_signals"]),
        "oos_signals_per_day": float(all_row["selected_signals_per_day"]),
        "oos_accuracy": float(all_row["first_accuracy"]),
        "oos_pnl": float(all_row["first_attempt_equal_stake_pnl_total"]),
        "oos_pnl_per_signal": float(all_row["first_attempt_equal_stake_pnl_per_signal"]),
        "oos_complete_campaigns": int(all_row["complete_campaigns"]),
        "oos_recovery_accuracy": float(all_row["recovery_accuracy_any_hit_within_5_topups"]),
        "oos_recovery_loss_rate": float(all_row["loss_rate_after_5_topups"]),
        "oos_nonoverlap_signals": int(audit["signals"]),
        "oos_nonoverlap_signals_per_day": float(audit["signals_per_day"]),
        "oos_nonoverlap_first_accuracy": float(audit["first_accuracy"]),
        "oos_nonoverlap_pnl": float(audit["equal_stake_campaign_pnl_total"]),
        "policy": "V1 global threshold p_correct >= 0.555",
        "thresholds": "global 0.555",
    }


def main() -> int:
    warnings.filterwarnings("ignore", category=FutureWarning)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = base.build_dataset()
    split = base.make_split(events)
    validation_days = (
        (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    )
    oos_end = events["event_time"].max().normalize()
    oos_days = (oos_end - split.validation_end.normalize()).days + 1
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
        validation = predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.train_end,
            eval_start=split.train_end,
            eval_end=split.validation_end,
        )
        oos = predict_window(
            events,
            split,
            model_name,
            train_cutoff=split.validation_end,
            eval_start=split.validation_end,
            eval_end=None,
        )
        validation, oos = add_buckets(validation, oos)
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

    comparison = pd.DataFrame(summaries)
    comparison = pd.concat([comparison, pd.DataFrame([baseline_comparison_row()])], ignore_index=True)
    comparison = comparison.sort_values(
        ["validation_pnl", "validation_accuracy", "validation_signals"],
        ascending=[False, False, True],
        na_position="last",
    )
    chosen_model = str(comparison.iloc[0]["model"])
    chosen_summary = comparison.iloc[0].to_dict()
    selected_oos = details[chosen_model]["selected_oos"].copy()
    complete = details[chosen_model]["complete"].copy()
    selected_val = details[chosen_model]["validation"].copy()

    pooled_summary = base.pooled_summary(complete, selected_oos)
    group_summary = base.group_summary(complete, selected_oos)
    daily_summary = base.daily_summary(selected_oos, complete)
    bucket_summary = base.oos_bucket_summary(complete)

    comparison.to_csv(RESULTS_DIR / "model_comparison.csv", index=False, encoding="utf-8-sig")
    selected_oos.to_csv(RESULTS_DIR / "signals_oos_v2.csv", index=False, encoding="utf-8-sig")
    complete.to_csv(RESULTS_DIR / "complete_campaigns_oos_v2.csv", index=False, encoding="utf-8-sig")
    selected_val.to_csv(RESULTS_DIR / "signals_validation_v2.csv", index=False, encoding="utf-8-sig")
    pooled_summary.to_csv(RESULTS_DIR / "oos_summary_v2.csv", index=False, encoding="utf-8-sig")
    group_summary.to_csv(RESULTS_DIR / "oos_summary_by_group_v2.csv", index=False, encoding="utf-8-sig")
    daily_summary.to_csv(RESULTS_DIR / "oos_daily_v2.csv", index=False, encoding="utf-8-sig")
    bucket_summary.to_csv(RESULTS_DIR / "oos_probability_bucket_v2.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "baseline_results": str(base.RESULTS_DIR),
        "models": candidates,
        "chosen_model": chosen_model,
        "selection_set": "validation only",
        "validation_frequency_buffer_per_day": VALIDATION_SIGNAL_BUFFER_PER_DAY,
        "validation_start_utc": split.train_end.isoformat(),
        "validation_end_utc": split.validation_end.isoformat(),
        "oos_start_utc": split.validation_end.isoformat(),
        "oos_end_utc": events["event_time"].max().isoformat(),
        "max_topups": base.MAX_TOPUPS,
        "comparison": comparison.to_dict(orient="records"),
        "chosen_summary": chosen_summary,
    }
    (RESULTS_DIR / "run_metadata_v2.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    report = [
        "# 事件合约优化 V2",
        "",
        f"选择规则：只使用 validation，开发集频率缓冲为 {VALIDATION_SIGNAL_BUFFER_PER_DAY:g}/天；OOS 未参与模型/阈值选择。",
        f"最终模型：`{chosen_model}`。",
        "",
        "## 模型比较",
        "",
        comparison.drop(columns=["policy", "thresholds"], errors="ignore").to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 最终模型样本外分组",
        "",
        group_summary.to_markdown(index=False, floatfmt=".4f"),
        "",
        "## 单信号概率档位",
        "",
        bucket_summary.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"最终模型 OOS 初始信号 {len(selected_oos)} 个，平均 {len(selected_oos) / max(oos_days, 1):.2f}/天；每日最低 {daily_summary['selected_signals'].min()} 个，低于 40 个的天数为 {int(daily_summary['selected_signals_below_40'].sum())}。",
        "",
        "## 口径",
        "",
        "每个标的/周期单独选择概率阈值；补仓按初始下注 + 最多 5 次补仓，共 6 次尝试。`signals_oos_v2.csv` 是 OOS 初始信号，`complete_campaigns_oos_v2.csv` 仅含完整补仓窗口。",
        "",
        "V2 的信号数量仍按独立初始信号统计；同时报告单活动战役容量，避免重叠信号把可执行仓位数量高估。",
        "",
        "## 限制",
        "",
        "模型和阈值仍是在一个开发验证段上选择，OOS 只有一个时间段；结果应继续用新数据滚动复核，不能视为收益承诺。",
    ]
    (RESULTS_DIR / "REPORT_V2.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "chosen_model": chosen_model,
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
