#!/usr/bin/env python3
"""V104: causal classifier for whether the current retry direction is wrong.

The V93 initial candidate and retry asset are frozen.  After a settled loss,
the classifier predicts whether the current candidate's causal model
direction should be flipped.  This isolates the direction decision from
asset selection and keeps one global 10m order at a time, with five attempts
maximum.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from sklearn.ensemble import HistGradientBoostingClassifier
from lightgbm import LGBMClassifier


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v104"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
MODEL_KINDS = ("hist", "lgbm", "logistic")
FLIP_THRESHOLDS = (0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
SCORE_CUTOFFS = (0.50, 0.54, 0.58, 0.62, 0.64, 0.66)
POLICY = v100.POLICY
FEATURES = v100.FEATURES
BASE_STATE = tuple(v100.BASE_FEATURES) + tuple(v100.STATE_FEATURES)


def _days(frame: pd.DataFrame) -> int:
    return v100._days(frame)


def _state_prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _fit_flip_model(train_frame: pd.DataFrame, kind: str):
    prepared = _state_prepare(train_frame)
    rows = v100._retry_rows(prepared)
    rows["target_flip"] = (
        rows["predicted_label__blend_candidate"].astype(int)
        != rows["target_label"].astype(int)
    ).astype(int)
    if rows["target_flip"].nunique() < 2:
        raise RuntimeError("flip target has one class")
    if kind == "hist":
        classifier = HistGradientBoostingClassifier(
            max_iter=180,
            learning_rate=0.035,
            max_leaf_nodes=15,
            min_samples_leaf=50,
            l2_regularization=6.0,
            random_state=501,
        )
        model = Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", classifier)])
    elif kind == "lgbm":
        classifier = LGBMClassifier(
            objective="binary",
            n_estimators=180,
            learning_rate=0.035,
            num_leaves=15,
            min_child_samples=50,
            reg_alpha=0.25,
            reg_lambda=6.0,
            random_state=503,
            n_jobs=1,
            verbosity=-1,
        )
        model = Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", classifier)])
    else:
        model = Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                ("classifier", LogisticRegression(C=0.20, max_iter=1400, random_state=507)),
            ]
        )
    y = rows["target_flip"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    weight = min(8.0, negative / positive)
    model.fit(rows[list(FEATURES)], y, classifier__sample_weight=np.where(y.to_numpy() == 1, weight, 1.0))
    return model, {"train_rows": len(rows), "train_flip_rows": int(y.sum()), "train_flip_rate": float(y.mean()), "positive_weight": float(weight)}


class FlipOracle:
    def __init__(self, prepared: dict, model):
        self.prepared = prepared
        self.context = prepared["context"]
        self.model = model
        self.base_features = self.context.frame[list(BASE_STATE)].copy()
        self.cache: dict[tuple[int, int, int, int], np.ndarray] = {}

    def p_flip(self, state: tuple[int, int, int, int]) -> np.ndarray:
        if state not in self.cache:
            attempt_index, previous_direction, first_direction, previous_symbol = state
            frame = self.base_features.copy()
            frame["attempt_index"] = attempt_index
            frame["previous_direction"] = previous_direction
            frame["first_direction"] = first_direction
            frame["previous_symbol_code"] = previous_symbol
            self.cache[state] = self.model.predict_proba(frame[list(FEATURES)])[:, 1]
        return self.cache[state]


def _route_record(active: dict, success: bool | None, complete: bool) -> dict:
    attempts = active["attempts"]
    return {
        "initial_time": active["initial_time"],
        "initial_symbol": active["initial_symbol"],
        "initial_p_correct": active["initial_score"],
        "initial_base_direction": "UP" if active["initial_direction"] else "DOWN",
        "initial_direction": "UP" if active["initial_direction"] else "DOWN",
        "first_correct": int(attempts[0]["correct"]),
        "success": success,
        "failure_after_5": int(not success) if success is not None else np.nan,
        "attempts_used": len(attempts),
        "topups_used": len(attempts) - 1,
        "route_complete": int(complete),
        "route_times": ";".join(str(item["time"]) for item in attempts),
        "route_symbols": ";".join(item["symbol"] for item in attempts),
        "route_base_directions": ";".join("UP" if item["base"] else "DOWN" for item in attempts),
        "route_directions": ";".join("UP" if item["executed"] else "DOWN" for item in attempts),
        "route_labels": ";".join("UP" if item["label"] else "DOWN" for item in attempts),
        "route_flips": ";".join(str(item["flip"]) for item in attempts),
        "route_flip_probs": ";".join(f"{item['flip_prob']:.6f}" for item in attempts),
        "route_p_corrects": ";".join(f"{item['score']:.6f}" for item in attempts),
        "route_stakes": ";".join(f"{item['stake']:.6f}" for item in attempts),
        "recovery_stake_pnl": (1.0 if success else -sum(item["stake"] for item in attempts)) if complete else np.nan,
    }


def _simulate(oracle: FlipOracle, flip_threshold: float, score_cutoff: float, with_routes: bool = False) -> tuple[dict, pd.DataFrame]:
    prepared = oracle.prepared
    context = oracle.context
    active: dict | None = None
    routes: list[dict] = []
    orders = complete = successes = failures = first_correct = attempts_total = 0
    pnl = 0.0
    max_attempts = 0
    incomplete = 0
    for time_index in range(context.n_times):
        if active is None:
            row_index = int(prepared["initial_candidates"][time_index])
            flip_prob = np.nan
            score = float(prepared["scores"][row_index]) if row_index >= 0 else np.nan
            executed = int(prepared["base_preds"][row_index]) if row_index >= 0 else 0
            flip = 0
        else:
            attempts = active["attempts"]
            row_index = int(prepared["retry_candidates"][time_index])
            if row_index < 0:
                continue
            state = (
                len(attempts),
                int(attempts[-1]["executed"]),
                int(active["initial_direction"]),
                int(attempts[-1]["symbol"] == "BTCUSDT"),
            )
            flip_prob = float(oracle.p_flip(state)[row_index])
            score = float(prepared["scores"][row_index])
            base = int(prepared["base_preds"][row_index])
            flip = int(flip_prob >= float(flip_threshold) and score >= float(score_cutoff))
            executed = 1 - base if flip else base
        if row_index < 0:
            continue
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": score,
                "initial_direction": executed,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / 0.8
        label = int(prepared["labels"][row_index])
        base = int(prepared["base_preds"][row_index])
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": base,
                "executed": int(executed),
                "label": label,
                "score": score,
                "flip": int(flip),
                "flip_prob": float(flip_prob) if np.isfinite(flip_prob) else 0.0,
                "stake": float(stake),
                "correct": int(executed == label),
            }
        )
        orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            success = bool(attempts[-1]["correct"])
            if with_routes:
                routes.append(_route_record(active, success, True))
            complete += 1
            successes += int(success)
            failures += int(not success)
            first_correct += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if success else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            active = None
    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(_route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
    audit = pd.DataFrame(routes) if with_routes else pd.DataFrame()
    stats = {
        "initial_signals": int(complete + incomplete),
        "initial_signals_per_day": float((complete + incomplete) / max(1, prepared["days"])),
        "orders": int(orders),
        "orders_per_day": float(orders / max(1, prepared["days"])),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / max(1, prepared["days"])),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(1, complete)),
        "first_accuracy": float(first_correct / complete) if complete else np.nan,
        "average_attempts": float(attempts_total / complete) if complete else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_attempts - 1) if max_attempts else 0,
        "incomplete_campaigns": int(incomplete),
    }
    return stats, audit


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    return v92._split_validation(frame)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation_raw, old_oos_raw = v92._load_frames()
    recent_raw = _load_recent()
    validation_all = v100._state_features(validation_raw)
    validation_first, validation_second = _split(validation_all)
    development_raw = pd.concat([validation_raw, old_oos_raw], ignore_index=True).sort_values(["event_time", "symbol"])
    development_all = v100._state_features(development_raw)
    recent_all = v100._state_features(pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(["event_time", "symbol"]))
    recent_test = recent_all[recent_all["event_time"] >= recent_raw["event_time"].min()].copy()
    old_test = development_all[development_all["event_time"] >= old_oos_raw["event_time"].min()].copy()

    rows: list[dict] = []
    for kind in MODEL_KINDS:
        model_val, meta_val = _fit_flip_model(validation_first, kind)
        model_old, meta_old = _fit_flip_model(validation_all, kind)
        model_recent, meta_recent = _fit_flip_model(development_all, kind)
        oracle_val = FlipOracle(_state_prepare(validation_second), model_val)
        oracle_old = FlipOracle(_state_prepare(old_test), model_old)
        oracle_recent = FlipOracle(_state_prepare(recent_test), model_recent)
        # Keep one baseline oracle route in the same output family.
        for flip_threshold in FLIP_THRESHOLDS:
            for score_cutoff in SCORE_CUTOFFS:
                second_stats, _ = _simulate(oracle_val, flip_threshold, score_cutoff)
                old_stats, _ = _simulate(oracle_old, flip_threshold, score_cutoff)
                recent_stats, _ = _simulate(oracle_recent, flip_threshold, score_cutoff)
                rows.append(
                    {
                        "model": kind,
                        "flip_threshold": flip_threshold,
                        "score_cutoff": score_cutoff,
                        **_prefix("validation_second", second_stats),
                        **_prefix("old_oos", old_stats),
                        **_prefix("recent", recent_stats),
                        "validation_train_rows": meta_val["train_rows"],
                        "validation_train_flip_rate": meta_val["train_flip_rate"],
                        "old_train_rows": meta_old["train_rows"],
                        "recent_train_rows": meta_recent["train_rows"],
                    }
                )

    baseline = {}
    for name, frame in (("validation_second", validation_second), ("old_oos", old_test), ("recent", recent_test)):
        stats, _ = v92._simulate(frame, POLICY)
        baseline.update(_prefix(name, stats))
    rows.append({"model": "baseline_v93_current", "flip_threshold": np.nan, "score_cutoff": np.nan, **baseline})
    frontier = pd.DataFrame(rows)
    candidates = frontier[frontier.model.ne("baseline_v93_current")]
    eligible = candidates[candidates.validation_second_initial_signals_per_day.ge(TARGET_INITIAL_PER_DAY)]
    pool = eligible if not eligible.empty else candidates
    chosen = pool.sort_values(
        ["validation_second_failed_campaigns", "validation_second_first_accuracy", "validation_second_initial_signals_per_day", "validation_second_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]
    selected_model, selected_meta = _fit_flip_model(development_all, str(chosen.model))
    selected_oracle = FlipOracle(_state_prepare(recent_test), selected_model)
    _, audit = _simulate(selected_oracle, float(chosen.flip_threshold), float(chosen.score_cutoff), with_routes=True)
    audit.insert(0, "policy", f"v104_{chosen.model}_flip{float(chosen.flip_threshold):.2f}_score{float(chosen.score_cutoff):.2f}")
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v104_recent.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation_second"] = (
        frontier.model.eq(chosen.model)
        & frontier.flip_threshold.eq(chosen.flip_threshold)
        & frontier.score_cutoff.eq(chosen.score_cutoff)
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "flip_classifier_frontier_v104.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V104.md").write_text(
        "\n".join(
            [
                "# 补仓方向反转分类器 V104",
                "",
                "V93初始候选和补仓资产冻结；分类器只判断当前补仓方向是否反转，训练标签是历史同类补仓候选的当前方向错误与否。特征中的历史标签全部滞后，执行仍是10m单线程、最多5笔。",
                "",
                f"按validation后半段选择：`v104_{chosen.model}_flip{float(chosen.flip_threshold):.2f}_score{float(chosen.score_cutoff):.2f}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `flip_classifier_frontier_v104.csv`；近期逐战役见 `signal_audit_selected_v104_recent.csv`。",
                "",
                "任何模型都不能把样本外五笔内100%命中保证化；最大五连错路径仍需按50.2578125单位风险准备。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v104.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "model_kinds": list(MODEL_KINDS),
                "flip_thresholds": list(FLIP_THRESHOLDS),
                "score_cutoffs": list(SCORE_CUTOFFS),
                "selected_model": str(chosen.model),
                "selected_flip_threshold": float(chosen.flip_threshold),
                "selected_score_cutoff": float(chosen.score_cutoff),
                "selected_recent_training": selected_meta,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_model": str(chosen.model),
                "selected_flip_threshold": float(chosen.flip_threshold),
                "selected_score_cutoff": float(chosen.score_cutoff),
                "validation_second_failures": int(chosen.validation_second_failed_campaigns),
                "old_oos_failures": int(chosen.old_oos_failed_campaigns),
                "recent_failures": int(chosen.recent_failed_campaigns),
                "recent_initial_per_day": float(chosen.recent_initial_signals_per_day),
                "recent_recovery_accuracy": float(chosen.recent_recovery_accuracy),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
