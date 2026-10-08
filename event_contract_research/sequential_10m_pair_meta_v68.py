#!/usr/bin/env python3
"""V68: pairwise BTC/ETH candidate-selection meta model.

At a shared 10m timestamp the execution layer may choose only one asset.
Most earlier models score BTC and ETH independently and take the larger
confidence.  V68 trains a causal meta model on historical walk-forward
predictions to estimate whether each candidate's direction will be correct,
while explicitly exposing the other asset's same-timestamp model state.

The direction remains the base model direction; only candidate ranking and
the confidence gate are changed.  The exact one-order / wait-for-settlement /
five-total-attempt state machine is reused for evaluation.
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
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v68"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
BASE_THRESHOLD = 0.50
META_WEIGHTS = (0.0, 0.25, 0.50, 0.75, 1.0)
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60, 0.62)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60)
GATES = ("none", "symbol_same_direction")


def _cols(name: str) -> dict[str, str]:
    return v58.v57._prediction_columns(name)


def _pair_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Attach same-time other-asset model and causal market state."""
    output = frame[frame["horizon_minutes"].eq(HORIZON)].copy()
    output = output.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    model_columns = ["p_up", "p_correct", "predicted_label"]
    other = output[["event_time", "symbol", *model_columns]].copy()
    other["symbol"] = other["symbol"].map({"BTCUSDT": "ETHUSDT", "ETHUSDT": "BTCUSDT"})
    other = other.rename(columns={column: f"other_{column}" for column in model_columns})
    output = output.merge(
        other[["event_time", "symbol", *[f"other_{column}" for column in model_columns]]],
        on=["event_time", "symbol"],
        how="left",
        validate="one_to_one",
    )
    output["pair_p_correct_diff"] = output["p_correct"] - output["other_p_correct"]
    output["pair_p_up_diff"] = output["p_up"] - output["other_p_up"]
    output["pair_same_direction"] = output["predicted_label"].eq(output["other_predicted_label"]).astype(float)
    output["pair_both_high"] = (
        (output["p_correct"] >= 0.54) & (output["other_p_correct"] >= 0.54)
    ).astype(float)
    output["pair_max_p_correct"] = output[["p_correct", "other_p_correct"]].max(axis=1)
    output["pair_min_p_correct"] = output[["p_correct", "other_p_correct"]].min(axis=1)
    hour = output["event_time"].dt.hour + output["event_time"].dt.minute / 60.0
    output["pair_hour_sin"] = np.sin(2.0 * np.pi * hour / 24.0)
    output["pair_hour_cos"] = np.cos(2.0 * np.pi * hour / 24.0)
    output["pair_symbol_is_btc"] = output["symbol"].eq("BTCUSDT").astype(float)
    output = output.replace([np.inf, -np.inf], np.nan)
    return output


PAIR_FEATURES = [
    "p_up",
    "p_correct",
    "predicted_label",
    "other_p_up",
    "other_p_correct",
    "other_predicted_label",
    "pair_p_correct_diff",
    "pair_p_up_diff",
    "pair_same_direction",
    "pair_both_high",
    "pair_max_p_correct",
    "pair_min_p_correct",
    "pair_hour_sin",
    "pair_hour_cos",
    "pair_symbol_is_btc",
    "cross_return_diff_48",
    *v21.FEATURE_COLUMNS,
]
PAIR_FEATURES = list(dict.fromkeys(PAIR_FEATURES))


def _make_meta_model(kind: str):
    if kind == "histgb":
        estimator = HistGradientBoostingClassifier(
            max_iter=220,
            learning_rate=0.03,
            max_leaf_nodes=15,
            min_samples_leaf=90,
            l2_regularization=6.0,
            random_state=68,
        )
    elif kind == "lgbm":
        estimator = LGBMClassifier(
            objective="binary",
            n_estimators=220,
            learning_rate=0.03,
            num_leaves=15,
            min_child_samples=90,
            reg_alpha=0.25,
            reg_lambda=6.0,
            random_state=68,
            n_jobs=1,
            verbosity=-1,
        )
    else:
        raise ValueError(kind)
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])


def _historical_predictions(events: pd.DataFrame, split: base.Split, features: list[str]) -> pd.DataFrame:
    starts = [
        pd.Timestamp("2026-03-15T00:00:00Z"),
        pd.Timestamp("2026-04-15T00:00:00Z"),
        pd.Timestamp("2026-05-15T00:00:00Z"),
    ]
    ends = [starts[1], starts[2], split.train_end]
    parts: list[pd.DataFrame] = []
    for start, end in zip(starts, ends):
        print(json.dumps({"status": "historical_predict", "start": str(start), "end": str(end)}), flush=True)
        parts.append(v35.predict_window(events, features, start, start, end))
    return pd.concat(parts, ignore_index=True).sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _fit_meta(train: pd.DataFrame, kind: str):
    train = train.dropna(subset=["other_p_correct"]).copy()
    train["meta_target"] = train["predicted_label"].astype(int).eq(train["label"].astype(int)).astype(int)
    model = _make_meta_model(kind)
    model.fit(train[PAIR_FEATURES], train["meta_target"].astype(int))
    return model, int(len(train)), float(train["meta_target"].mean())


def _score(model, frame: pd.DataFrame, alias: str, blend_weight: float) -> pd.DataFrame:
    output = frame.copy()
    output["meta_p_correct"] = model.predict_proba(output[PAIR_FEATURES])[:, 1]
    combined = (
        blend_weight * output["meta_p_correct"].astype(float)
        + (1.0 - blend_weight) * output["p_correct"].astype(float)
    )
    columns = _cols(alias)
    output[columns["p_up"]] = output["p_up"].astype(float)
    output[columns["p_correct"]] = combined
    output[columns["predicted_label"]] = output["predicted_label"].astype(int)
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame["event_time"].max().normalize() - frame["event_time"].min().normalize()).days) + 1, 1)


def _scan(validation: pd.DataFrame, oos: pd.DataFrame, alias: str, meta_name: str, train_rows: int, train_accuracy: float) -> list[dict]:
    validation_context = v58.FastContext(validation)
    oos_context = v58.FastContext(oos)
    rows: list[dict] = []
    for gate in GATES:
        for initial in INITIAL_THRESHOLDS:
            for retry in RETRY_THRESHOLDS:
                val, _ = v58.simulate(
                    validation_context, alias, gate, initial, retry, "model", "none", None, None, _days(validation)
                )
                out, _ = v58.simulate(
                    oos_context, alias, gate, initial, retry, "model", "none", None, None, _days(oos)
                )
                rows.append(
                    {
                        "model": alias,
                        "meta_model": meta_name,
                        "gate": gate,
                        "initial_threshold": initial,
                        "retry_threshold": retry,
                        "risk_train_rows": train_rows,
                        "risk_train_accuracy": train_accuracy,
                        **{f"validation_{key}": value for key, value in val.items()},
                        **{f"oos_{key}": value for key, value in out.items()},
                    }
                )
    return rows


def _choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        target = frontier.copy()
    zero = target[target["validation_failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    cache_paths = {
        "historical": RESULTS_DIR / "pair_features_historical_v68.pkl",
        "validation": RESULTS_DIR / "pair_features_validation_v68.pkl",
        "oos": RESULTS_DIR / "pair_features_oos_v68.pkl",
    }
    if all(path.exists() for path in cache_paths.values()):
        historical = pd.read_pickle(cache_paths["historical"])
        validation = pd.read_pickle(cache_paths["validation"])
        oos = pd.read_pickle(cache_paths["oos"])
        print(json.dumps({"status": "pair_cache_loaded"}, ensure_ascii=False), flush=True)
    else:
        events, features = v35.build_dataset()
        split = base.make_split(events)
        historical_raw = _historical_predictions(events, split, features)
        validation_raw = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
        oos_raw = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
        historical = _pair_features(historical_raw)
        validation = _pair_features(validation_raw)
        oos = _pair_features(oos_raw)
        historical.to_pickle(cache_paths["historical"])
        validation.to_pickle(cache_paths["validation"])
        oos.to_pickle(cache_paths["oos"])
    print(json.dumps({"status": "pair_frames", "historical": len(historical), "validation": len(validation), "oos": len(oos)}, ensure_ascii=False), flush=True)

    all_rows: list[dict] = []
    selected_rows: list[pd.Series] = []
    for kind in ("histgb", "lgbm"):
        model, train_rows, train_accuracy = _fit_meta(historical, kind)
        for weight in META_WEIGHTS:
            alias = f"pair_{kind}_w{weight:.2f}".replace(".", "p")
            val_scored = _score(model, validation, alias, weight)
            oos_scored = _score(model, oos, alias, weight)
            rows = _scan(val_scored, oos_scored, alias, kind, train_rows, train_accuracy)
            all_rows.extend(rows)
            local = pd.DataFrame(rows)
            selected_rows.append(_choose(local))
            print(json.dumps({"status": "scanned", "alias": alias, "selected_validation_failures": int(selected_rows[-1]["validation_failed_campaigns"]), "selected_oos_failures": int(selected_rows[-1]["oos_failed_campaigns"]), "selected_oos_initial_per_day": float(selected_rows[-1]["oos_initial_signals_per_day"])}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(all_rows)
    selected = pd.DataFrame(selected_rows).reset_index(drop=True)
    selected_keys = {
        (row["model"], row["gate"], float(row["initial_threshold"]), float(row["retry_threshold"]))
        for row in selected.to_dict(orient="records")
    }
    frontier["selected_on_validation"] = frontier.apply(
        lambda row: int((row["model"], row["gate"], float(row["initial_threshold"]), float(row["retry_threshold"])) in selected_keys),
        axis=1,
    )
    frontier = frontier.sort_values(["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_pair_meta_feasibility_v68.csv", index=False, encoding="utf-8-sig")
    selected.to_csv(RESULTS_DIR / "sequential_10m_pair_meta_selected_v68.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V68 BTC/ETH配对Meta模型",
        "",
        "配对Meta模型显式使用同一10m时刻另一资产的模型状态，只预测当前候选方向是否正确；执行状态机不变。",
        "",
        selected.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V68.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "horizon_minutes": HORIZON,
        "single_order_per_10m_slot": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selection_set": "validation only",
        "meta_models": ["histgb", "lgbm"],
        "meta_weights": list(META_WEIGHTS),
        "selected": selected.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v68.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": selected.to_dict(orient="records"), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
