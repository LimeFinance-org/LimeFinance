#!/usr/bin/env python3
"""V118: small causal 10m model-family probe.

The execution policy is frozen to V93: BTCUSDT/ETHUSDT, 10m only, one global
order per 10m slot, wait for settlement, and five total attempts.  This probe
tests a small predeclared set of model families (the existing HistGB/LGBM,
regularized logistic regression, ExtraTrees, and RandomForest) and only simple
convex blends with the frozen 75/25 baseline.  All models are retrained at
causal 14-day cutoffs and are screened on both validation halves before the
old OOS and newest independent extension are used as holdout guards.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import ExtraTreesClassifier, RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v118"
TARGET_INITIAL_PER_DAY = 40.0
STEP_DAYS = 14
HORIZON_MINUTES = 10
POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _make_estimator(name: str):
    if name == "logit_c005":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(
                        C=0.05,
                        max_iter=500,
                        solver="liblinear",
                        random_state=17,
                    ),
                ),
            ]
        )
    if name == "extra_trees":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    ExtraTreesClassifier(
                        n_estimators=180,
                        max_depth=7,
                        min_samples_leaf=60,
                        max_features=0.55,
                        random_state=17,
                        n_jobs=1,
                        class_weight=None,
                    ),
                ),
            ]
        )
    if name == "random_forest":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    RandomForestClassifier(
                        n_estimators=180,
                        max_depth=7,
                        min_samples_leaf=60,
                        max_features=0.55,
                        random_state=17,
                        n_jobs=1,
                        class_weight=None,
                    ),
                ),
            ]
        )
    raise ValueError(name)


def _dynamic_predictions(
    events: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    model_name: str,
) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    cursor = start
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        train = events[
            (events["event_time"] < cursor)
            & (events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= cursor)
        ].copy()
        train = train[train["event_time"] >= cursor - pd.Timedelta(days=14)]
        evaluation = events[
            (events["event_time"] >= cursor)
            & (events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= block_end)
        ].copy()
        estimator = _make_estimator(model_name)
        estimator.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        p_up = estimator.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        output = evaluation[
            ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
        ].copy()
        output["p_up"] = p_up
        output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
        output["predicted_label"] = (p_up >= 0.5).astype(int)
        parts.append(output)
        print(
            json.dumps(
                {
                    "status": "rolling_fit",
                    "model": model_name,
                    "cutoff": str(cursor),
                    "train_rows": len(train),
                    "evaluation_rows": len(evaluation),
                }
            ),
            flush=True,
        )
        cursor = block_end
    return pd.concat(parts, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _candidate_frame(base: pd.DataFrame, other: pd.DataFrame, weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    left = base[keys + ["label", "future_return", "cross_return_diff_48", "p_base"]]
    right = other[keys + ["p_up"]].rename(columns={"p_up": "p_other"})
    output = left.merge(right, on=keys, how="inner", validate="one_to_one")
    p_up = float(weight) * output["p_base"] + (1.0 - float(weight)) * output["p_other"]
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _simulate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    prepared = v92._prepare(frame, POLICY)
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _as_base(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        # V77's compact cache intentionally omits this audit-only field; the
        # state machine uses label and probabilities, so keep a neutral
        # placeholder rather than changing the cached baseline.
        output["future_return"] = np.nan
    output["p_base"] = output["p_up__blend_candidate"].astype(float)
    return output[
        ["event_time", "symbol", "label", "future_return", "cross_return_diff_48", "p_base"]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    recent_metadata = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_metadata["start_time_utc"])
    recent_end = pd.Timestamp(recent_metadata["end_time_utc"])

    validation_components, old_components = v77._load()
    validation_base = _as_base(v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    old_base = _as_base(v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    recent_base = _as_base(pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]))
    recent_base["event_time"] = pd.to_datetime(recent_base["event_time"], utc=True)

    val_start = validation_base["event_time"].min()
    old_start = old_base["event_time"].min()
    old_end = old_base["event_time"].max()
    prediction_end = max(old_end, recent_end)
    print(json.dumps({"status": "build_events", "prediction_start": str(val_start), "prediction_end": str(prediction_end)}, ensure_ascii=False), flush=True)
    events = v94._build_events()

    other_models: dict[str, pd.DataFrame] = {}
    for model_name in ("logit_c005", "extra_trees", "random_forest"):
        cache_path = RESULTS_DIR / f"predictions_{model_name}_v118.csv"
        if cache_path.exists():
            predictions = pd.read_csv(cache_path, parse_dates=["event_time"])
            predictions["event_time"] = pd.to_datetime(predictions["event_time"], utc=True)
            print(json.dumps({"status": "load_cache", "model": model_name}, ensure_ascii=False), flush=True)
        else:
            predictions = _dynamic_predictions(events, val_start, prediction_end, model_name)
            predictions.to_csv(cache_path, index=False, encoding="utf-8-sig")
        other_models[model_name] = predictions

    baseline = {
        "base": {
            "validation": validation_base,
            "old_oos": old_base,
            "recent": recent_base,
        }
    }
    for model_name, predictions in other_models.items():
        baseline[model_name] = {
            "validation": predictions[predictions["event_time"].between(val_start, old_start, inclusive="left")].reset_index(drop=True),
            "old_oos": predictions[predictions["event_time"].between(old_start, old_end, inclusive="both")].reset_index(drop=True),
            "recent": predictions[predictions["event_time"].between(recent_start, recent_end, inclusive="both")].reset_index(drop=True),
        }

    validation_first, validation_second = v92._split_validation(validation_base)
    rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    variants = [("base", None, 1.0)]
    for model_name in other_models:
        for weight in (0.0, 0.25, 0.5, 0.75, 1.0):
            variants.append((model_name, model_name, weight))

    for index, (name, model_name, weight) in enumerate(variants, start=1):
        if name == "base":
            candidate = {key: frame.copy() for key, frame in baseline["base"].items()}
            candidate["validation"] = candidate["validation"].copy()
            candidate["validation"]["p_up__blend_candidate"] = candidate["validation"]["p_base"]
            candidate["old_oos"]["p_up__blend_candidate"] = candidate["old_oos"]["p_base"]
            candidate["recent"]["p_up__blend_candidate"] = candidate["recent"]["p_base"]
            # Base frames already contain the exact V93 probability; add the
            # remaining columns required by v92._prepare.
            for frame in candidate.values():
                p = frame["p_base"].astype(float)
                frame["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
                frame["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
        else:
            candidate = {}
            for set_name in ("validation", "old_oos", "recent"):
                candidate[set_name] = _candidate_frame(
                    baseline["base"][set_name], baseline[model_name][set_name], weight
                )
        # Candidate validation halves use the frozen chronological split.
        candidate["validation_first"] = candidate["validation"][candidate["validation"]["event_time"].isin(validation_first["event_time"])].reset_index(drop=True)
        candidate["validation_second"] = candidate["validation"][candidate["validation"]["event_time"].isin(validation_second["event_time"])].reset_index(drop=True)
        row = {"variant": "fixed_hist075" if name == "base" else f"base_{weight:.2f}+{name}_{1.0-weight:.2f}", "model": name, "other_weight": 0.0 if name == "base" else 1.0-weight}
        for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
            stats, audit = _simulate(candidate[set_name].reset_index(drop=True))
            row.update(_prefix(set_name, stats))
            audits[(row["variant"], set_name)] = audit
        rows.append(row)
        print(json.dumps({"status": "variant", "index": index, "total": len(variants), "variant": row["variant"]}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(rows)
    baseline_row = frontier[frontier["variant"].eq("fixed_hist075")].iloc[0]
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    eligible["validation_worst_failures"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].max(axis=1)
    eligible["validation_sum_failures"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].sum(axis=1)
    chosen = (
        eligible.sort_values(["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"], ascending=[True, True, False]).iloc[0]
        if not eligible.empty else baseline_row
    )
    guard = frontier[
        frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(baseline_row["old_oos_failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(baseline_row["recent_failed_campaigns"]))
    ]
    chosen_variant = str(chosen["variant"])
    promoted = chosen_variant if chosen_variant in set(guard["variant"]) else "fixed_hist075"
    frontier["selected_on_validation"] = frontier["variant"].eq(chosen_variant).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "model_family_frontier_v118.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v118.csv", index=False, encoding="utf-8-sig")

    report = [
        "# 严格10m模型族探针 V118",
        "",
        "固定V93初始门槛、同向门控、当前方向补仓和五笔状态机；仅测试14天因果滚动的少量模型族及与冻结75/25基线的简单凸组合。",
        "",
        f"validation选择：`{chosen_variant}`；旧OOS/最新窗口保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["variant"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；冻结基线旧OOS五连错 {int(baseline_row['old_oos_failed_campaigns'])}，近期五连错 {int(baseline_row['recent_failed_campaigns'])}。",
        "",
        "未通过保护的模型族不进入推荐；模型概率仍是统计分数，不是100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V118.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v118.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "models": ["histgb", "lgbm", "logit_c005", "extra_trees", "random_forest"],
                "blend_weights_are_base_share": True,
                "selected_on_validation": chosen_variant,
                "promoted": promoted,
                "guard_count": int(len(guard)),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "selected": chosen_variant, "promoted": promoted}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
