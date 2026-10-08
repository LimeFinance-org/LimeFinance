#!/usr/bin/env python3
"""V119: small predeclared hyperparameter/window probe for strict 10m models."""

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

import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v119"
TARGET_INITIAL_PER_DAY = 40.0
STEP_DAYS = 14
HORIZON_MINUTES = 10
POLICY = next(p for p in v92.POLICIES if p["name"] == "v92_eth_04_08_raise_btc_12_16_comp")

# Fixed before reading any results.  The families are deliberately few and
# differ only in smoothness/complexity or the causal training lookback.
MODEL_SPECS = {
    "hist14_conservative": {"kind": "hist", "window": 14, "max_iter": 180, "learning_rate": 0.03, "leaves": 7, "min_leaf": 100, "l2": 8.0},
    "hist14_deep": {"kind": "hist", "window": 14, "max_iter": 180, "learning_rate": 0.03, "leaves": 31, "min_leaf": 40, "l2": 2.0},
    "lgbm14_conservative": {"kind": "lgbm", "window": 14, "estimators": 180, "learning_rate": 0.03, "leaves": 7, "min_leaf": 100, "l2": 8.0},
    "lgbm14_deep": {"kind": "lgbm", "window": 14, "estimators": 180, "learning_rate": 0.03, "leaves": 31, "min_leaf": 40, "l2": 2.0},
    "hist28_base": {"kind": "hist", "window": 28, "max_iter": 120, "learning_rate": 0.04, "leaves": 15, "min_leaf": 70, "l2": 3.0},
    "hist56_base": {"kind": "hist", "window": 56, "max_iter": 120, "learning_rate": 0.04, "leaves": 15, "min_leaf": 70, "l2": 3.0},
    "lgbm28_base": {"kind": "lgbm", "window": 28, "estimators": 120, "learning_rate": 0.04, "leaves": 15, "min_leaf": 70, "l2": 3.0},
    "lgbm56_base": {"kind": "lgbm", "window": 56, "estimators": 120, "learning_rate": 0.04, "leaves": 15, "min_leaf": 70, "l2": 3.0},
}


def _estimator(spec: dict):
    if spec["kind"] == "hist":
        model = HistGradientBoostingClassifier(
            max_iter=int(spec["max_iter"]),
            learning_rate=float(spec["learning_rate"]),
            max_leaf_nodes=int(spec["leaves"]),
            min_samples_leaf=int(spec["min_leaf"]),
            l2_regularization=float(spec["l2"]),
            random_state=17,
        )
    else:
        model = LGBMClassifier(
            objective="binary",
            n_estimators=int(spec["estimators"]),
            learning_rate=float(spec["learning_rate"]),
            num_leaves=int(spec["leaves"]),
            min_child_samples=int(spec["min_leaf"]),
            subsample=0.9,
            colsample_bytree=0.85,
            reg_alpha=0.15,
            reg_lambda=float(spec["l2"]),
            random_state=17,
            n_jobs=1,
            verbosity=-1,
        )
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", model)])


def _predict(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, spec: dict, name: str) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    cursor = start
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        train = events[
            (events["event_time"] < cursor)
            & (events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= cursor)
            & (events["event_time"] >= cursor - pd.Timedelta(days=int(spec["window"])))
        ]
        evaluation = events[
            (events["event_time"] >= cursor)
            & (events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= block_end)
        ].copy()
        model = _estimator(spec)
        model.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
        p = model.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
        output = evaluation[["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]].copy()
        output["p_up"] = p
        output["p_correct"] = np.maximum(p, 1.0 - p)
        output["predicted_label"] = (p >= 0.5).astype(int)
        parts.append(output)
        print(json.dumps({"status": "rolling_fit", "model": name, "cutoff": str(cursor), "train_rows": len(train), "evaluation_rows": len(evaluation)}), flush=True)
        cursor = block_end
    return pd.concat(parts, ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _base(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        output["future_return"] = np.nan
    p = output["p_up__blend_candidate"].astype(float)
    output["p_base"] = p
    return output[["event_time", "symbol", "label", "future_return", "cross_return_diff_48", "p_base"]].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _blend(base: pd.DataFrame, model: pd.DataFrame, base_weight: float) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = base.merge(model[keys + ["p_up"]].rename(columns={"p_up": "p_model"}), on=keys, how="inner", validate="one_to_one")
    p = float(base_weight) * output["p_base"] + (1.0 - float(base_weight)) * output["p_model"]
    output["p_up__blend_candidate"] = p
    output["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
    output["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
    return output.sort_values(keys).reset_index(drop=True)


def _simulate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v70._simulate(v92._prepare(frame, POLICY), ("current",) * 4, with_routes=True)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_meta["start_time_utc"])
    recent_end = pd.Timestamp(recent_meta["end_time_utc"])
    validation_components, old_components = v77._load()
    val_base = _base(v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    old_base = _base(v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75))
    recent_base = _base(pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]))
    val_start, old_start, old_end = val_base["event_time"].min(), old_base["event_time"].min(), old_base["event_time"].max()
    prediction_end = max(old_end, recent_end)
    print(json.dumps({"status": "build_events", "prediction_start": str(val_start), "prediction_end": str(prediction_end), "models": len(MODEL_SPECS)}), flush=True)
    events = v94._build_events()

    model_frames: dict[str, dict[str, pd.DataFrame]] = {}
    for name, spec in MODEL_SPECS.items():
        cache = RESULTS_DIR / f"predictions_{name}_v119.csv"
        if cache.exists():
            pred = pd.read_csv(cache, parse_dates=["event_time"])
            pred["event_time"] = pd.to_datetime(pred["event_time"], utc=True)
            print(json.dumps({"status": "load_cache", "model": name}), flush=True)
        else:
            pred = _predict(events, val_start, prediction_end, spec, name)
            pred.to_csv(cache, index=False, encoding="utf-8-sig")
        model_frames[name] = {
            "validation": pred[pred["event_time"].between(val_start, old_start, inclusive="left")].reset_index(drop=True),
            "old_oos": pred[pred["event_time"].between(old_start, old_end, inclusive="both")].reset_index(drop=True),
            "recent": pred[pred["event_time"].between(recent_start, recent_end, inclusive="both")].reset_index(drop=True),
        }

    bases = {"validation": val_base, "old_oos": old_base, "recent": recent_base}
    vfirst, vsecond = v92._split_validation(val_base)
    variants: list[tuple[str, str | None, float]] = [("fixed_hist075", None, 1.0)]
    for name in MODEL_SPECS:
        variants.extend((f"base_{weight:.2f}+{name}_{1.0-weight:.2f}", name, weight) for weight in (0.0, 0.25, 0.5, 0.75, 1.0))
    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for index, (variant, model_name, base_weight) in enumerate(variants, start=1):
        if model_name is None:
            candidate = {set_name: frame.copy() for set_name, frame in bases.items()}
            for frame in candidate.values():
                p = frame["p_base"].astype(float)
                frame["p_up__blend_candidate"] = p
                frame["p_correct__blend_candidate"] = np.maximum(p, 1.0 - p)
                frame["predicted_label__blend_candidate"] = (p >= 0.5).astype(int)
        else:
            candidate = {set_name: _blend(bases[set_name], model_frames[model_name][set_name], base_weight) for set_name in bases}
        candidate["validation_first"] = candidate["validation"][candidate["validation"]["event_time"].isin(vfirst["event_time"])].reset_index(drop=True)
        candidate["validation_second"] = candidate["validation"][candidate["validation"]["event_time"].isin(vsecond["event_time"])].reset_index(drop=True)
        row = {"variant": variant, "model": model_name or "base", "base_weight": base_weight}
        for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
            stats, audit = _simulate(candidate[set_name])
            row.update(_prefix(set_name, stats))
            audits[(variant, set_name)] = audit
        rows.append(row)
        print(json.dumps({"status": "variant", "index": index, "total": len(variants), "variant": variant}), flush=True)

    frontier = pd.DataFrame(rows)
    base_row = frontier[frontier["variant"].eq("fixed_hist075")].iloc[0]
    eligible = frontier[frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    eligible["val_worst"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].max(axis=1)
    eligible["val_sum"] = eligible[["validation_first_failed_campaigns", "validation_second_failed_campaigns"]].sum(axis=1)
    chosen = eligible.sort_values(["val_worst", "val_sum", "validation_first_first_accuracy"], ascending=[True, True, False]).iloc[0] if not eligible.empty else base_row
    guard = frontier[frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY) & frontier["old_oos_failed_campaigns"].le(float(base_row["old_oos_failed_campaigns"])) & frontier["recent_failed_campaigns"].le(float(base_row["recent_failed_campaigns"]))]
    promoted = str(chosen["variant"]) if str(chosen["variant"]) in set(guard["variant"]) else "fixed_hist075"
    frontier["selected_on_validation"] = frontier["variant"].eq(str(chosen["variant"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["variant"].isin(set(guard["variant"])).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "hyperparam_frontier_v119.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "variant", promoted)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{set_name}_v119.csv", index=False, encoding="utf-8-sig")
    report = [
        "# 严格10m超参数/窗口探针 V119",
        "",
        "固定V93执行策略，只测试少量预先声明的HistGB/LGBM平滑度与14/28/56天因果训练窗口，并与固定75/25基线做简单组合。",
        "",
        f"validation选择：`{chosen['variant']}`；留出保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["variant"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；基线旧OOS五连错 {int(base_row['old_oos_failed_campaigns'])}，近期五连错 {int(base_row['recent_failed_campaigns'])}。",
    ]
    (RESULTS_DIR / "REPORT_V119.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v119.json").write_text(json.dumps({"model_specs": MODEL_SPECS, "policy": POLICY, "chosen": str(chosen["variant"]), "promoted": promoted, "guard_count": int(len(guard))}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": str(chosen["variant"]), "promoted": promoted}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
