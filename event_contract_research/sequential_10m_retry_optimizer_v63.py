#!/usr/bin/env python3
"""V63: condition the retry direction on the known previous loss.

The earlier strict simulators reused an unconditional direction model for
every top-up.  V63 trains a separate next-direction model on historical
retry rows and feeds it only information available after the previous result:
attempt number, previous executed direction, previous actual label, first
direction, and previous symbol.  Retry probabilities are precomputed for all
finite state combinations so the policy frontier remains auditable and fast.

Execution is still one global 10m order at a time and has at most five total
attempts.  Validation selects the policy; OOS is an audit.
"""

from __future__ import annotations

import itertools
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
import sequential_10m_optimizer_v57 as v57  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v63"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
BASE_MODELS = (
    "lgbm_pooled",
    "lgbm_group",
    "histgb_pooled",
    "histgb_group",
    "blend_lgbm",
    "blend_all",
)
STATE_COLUMNS = (
    "state_attempt_index",
    "state_prev_pred",
    "state_prev_label",
    "state_first_pred",
    "state_prev_symbol_code",
)
STATE_KEYS = tuple(itertools.product(range(1, MAX_ATTEMPTS), (0, 1), (0, 1), (0, 1)))
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64)
GATES = ("none", "symbol_same_direction")


def _cols(name: str) -> dict[str, str]:
    return v57._prediction_columns(name)


def _add_ensembles(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    for ensemble_name, components in {
        "blend_lgbm": ("lgbm_pooled", "lgbm_group"),
        "blend_all": ("lgbm_pooled", "lgbm_group", "histgb_pooled", "histgb_group"),
    }.items():
        p_columns = [_cols(name)["p_up"] for name in components]
        if all(column in frame.columns for column in p_columns):
            p_up = frame[p_columns].mean(axis=1)
            frame[_cols(ensemble_name)["p_up"]] = p_up
            frame[_cols(ensemble_name)["p_correct"]] = np.maximum(p_up, 1.0 - p_up)
            frame[_cols(ensemble_name)["predicted_label"]] = (p_up >= 0.5).astype(int)
    return frame


def _attach_raw(frame: pd.DataFrame, events: pd.DataFrame, features: list[str]) -> pd.DataFrame:
    existing = set(frame.columns)
    source_columns = ["event_time", "symbol"]
    if "cross_return_diff_48" not in existing:
        source_columns.append("cross_return_diff_48")
    source_columns.extend(name for name in features if name not in existing)
    source = events[events["horizon_minutes"].eq(HORIZON)][source_columns].drop_duplicates(
        ["event_time", "symbol"]
    )
    return frame.merge(source, on=["event_time", "symbol"], how="inner", validate="one_to_one")


def _retry_rows(frame: pd.DataFrame, features: list[str], days: int) -> pd.DataFrame:
    """Extract causal retry training examples from a broad baseline route."""
    context = v58.FastContext(frame)
    source_stats, audit = v58.simulate(
        context,
        "blend_all",
        "none",
        0.50,
        0.50,
        "model",
        "none",
        None,
        None,
        days,
        with_routes=True,
    )
    print(json.dumps({"status": "retry_training_source", **source_stats}), flush=True)
    lookup = frame.set_index(["event_time", "symbol"])
    model_columns: list[str] = []
    for name in BASE_MODELS:
        columns = _cols(name)
        model_columns.extend([columns["p_up"], columns["p_correct"], columns["predicted_label"]])
    records: list[dict] = []
    for _, route in audit.iterrows():
        times = [pd.to_datetime(value, utc=True) for value in str(route.route_times).split(";")]
        symbols = str(route.route_symbols).split(";")
        directions = [1 if value == "UP" else 0 for value in str(route.route_directions).split(";")]
        labels = [1 if value == "UP" else 0 for value in str(route.route_labels).split(";")]
        for index in range(1, len(times)):
            key = (times[index], symbols[index])
            if key not in lookup.index:
                continue
            current = lookup.loc[key]
            record = {column: current[column] for column in model_columns + features}
            record.update(
                {
                    "state_attempt_index": index,
                    "state_prev_pred": directions[index - 1],
                    "state_prev_label": labels[index - 1],
                    "state_first_pred": directions[0],
                    "state_prev_symbol_code": int(symbols[index - 1] == "BTCUSDT"),
                    "target_label": labels[index],
                }
            )
            records.append(record)
    output = pd.DataFrame(records)
    print(
        json.dumps(
            {
                "status": "retry_training_rows",
                "rows": len(output),
                "target_mean": float(output["target_label"].mean()) if not output.empty else None,
            }
        ),
        flush=True,
    )
    return output


def _make_model(kind: str):
    if kind == "hist":
        classifier = HistGradientBoostingClassifier(
            max_iter=180,
            learning_rate=0.035,
            max_leaf_nodes=15,
            min_samples_leaf=70,
            l2_regularization=5.0,
            random_state=101,
        )
    else:
        classifier = LGBMClassifier(
            objective="binary",
            n_estimators=160,
            learning_rate=0.035,
            num_leaves=15,
            min_child_samples=70,
            subsample=0.9,
            colsample_bytree=0.85,
            reg_alpha=0.2,
            reg_lambda=5.0,
            random_state=103,
            n_jobs=1,
            verbosity=-1,
        )
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", classifier)])


def _model_features(features: list[str]) -> list[str]:
    columns: list[str] = []
    for name in BASE_MODELS:
        columns.extend([_cols(name)["p_up"], _cols(name)["p_correct"], _cols(name)["predicted_label"]])
    return columns + list(features) + list(STATE_COLUMNS)


def _precompute_retry_scores(
    frame: pd.DataFrame,
    model,
    model_features: list[str],
) -> dict[tuple[int, int, int, int], np.ndarray]:
    """Predict all retry states in batches, avoiding a model call per route."""
    scores: dict[tuple[int, int, int, int], np.ndarray] = {}
    base = frame.copy()
    for column in STATE_COLUMNS:
        base[column] = 0
    for key in STATE_KEYS:
        attempt_index, prev_pred, first_pred, prev_symbol = key
        state_frame = base[model_features].copy()
        state_frame["state_attempt_index"] = attempt_index
        state_frame["state_prev_pred"] = prev_pred
        # A retry is reached only after the previous prediction was wrong; the
        # actual previous label is therefore its opposite.
        state_frame["state_prev_label"] = 1 - prev_pred
        state_frame["state_first_pred"] = first_pred
        state_frame["state_prev_symbol_code"] = prev_symbol
        scores[key] = model.predict_proba(state_frame)[:, 1]
    return scores


class RetryContext:
    """Compact numeric view for the state machine with cached retry scores."""

    def __init__(self, frame: pd.DataFrame, retry_scores: dict[tuple[int, int, int, int], np.ndarray]):
        self.frame = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        self.retry_scores = retry_scores
        self.times = self.frame["event_time"].drop_duplicates().tolist()
        time_codes = pd.factorize(self.frame["event_time"], sort=True)[0]
        self.n_times = len(self.times)
        self.starts = np.searchsorted(time_codes, np.arange(self.n_times), side="left")
        self.ends = np.searchsorted(time_codes, np.arange(self.n_times), side="right")
        self.labels = self.frame["label"].astype(int).to_numpy()
        self.symbols = self.frame["symbol"].astype(str).to_numpy()
        self.base_p_up = self.frame[_cols("blend_all")["p_up"]].astype(float).to_numpy()
        self.base_score = np.maximum(self.base_p_up, 1.0 - self.base_p_up)
        self.base_pred = (self.base_p_up >= 0.5).astype(int)
        base_context = v58.FastContext(self.frame)
        self.gates = {
            gate: base_context.gate_mask("blend_all", gate)
            for gate in ("none", "symbol_same_direction")
        }


def simulate(
    context: RetryContext,
    gate: str,
    initial_threshold: float,
    retry_threshold: float,
    days: int,
    with_routes: bool = False,
) -> tuple[dict, pd.DataFrame]:
    frame = context.frame
    gate_ok = context.gates[gate]
    active: dict | None = None
    routes: list[dict] = []
    total_orders = 0
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        if active is None:
            eligible = np.flatnonzero(
                gate_ok[lo:hi]
                & np.isfinite(context.base_score[lo:hi])
                & (context.base_score[lo:hi] >= initial_threshold)
            )
            if len(eligible) == 0:
                continue
            row_index = lo + int(eligible[np.argmax(context.base_score[lo:hi][eligible])])
            executed_pred = int(context.base_pred[row_index])
            executed_score = float(context.base_score[row_index])
            p_up = float(context.base_p_up[row_index])
        else:
            attempts = active["attempts"]
            attempt_index = len(attempts)
            previous = attempts[-1]
            first = attempts[0]
            state_key = (
                attempt_index,
                int(previous["executed_pred"]),
                int(first["executed_pred"]),
                int(previous["symbol"] == "BTCUSDT"),
            )
            retry_p_up = context.retry_scores[state_key]
            retry_score = np.maximum(retry_p_up, 1.0 - retry_p_up)
            eligible = np.flatnonzero(
                gate_ok[lo:hi]
                & np.isfinite(retry_score[lo:hi])
                & (retry_score[lo:hi] >= retry_threshold)
            )
            if len(eligible) == 0:
                continue
            relative = eligible[np.argmax(retry_score[lo:hi][eligible])]
            row_index = lo + int(relative)
            p_up = float(retry_p_up[row_index])
            executed_pred = int(p_up >= 0.5)
            executed_score = float(retry_score[row_index])
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": context.symbols[row_index],
                "initial_score": executed_score,
                "initial_base_pred": int(context.base_pred[row_index]),
                "initial_executed_pred": executed_pred,
                "initial_flip": int(executed_pred != int(context.base_pred[row_index])),
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(attempt["stake"]) for attempt in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(base.ODDS[HORIZON])
        label = int(context.labels[row_index])
        base_pred = int(context.base_pred[row_index])
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": context.symbols[row_index],
                "base_pred": base_pred,
                "executed_pred": executed_pred,
                "label": label,
                "score": executed_score,
                "p_up": p_up,
                "stake": stake,
                "flip": int(executed_pred != base_pred),
                "correct": int(executed_pred == label),
            }
        )
        total_orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            routes.append(v58._route_record(active, bool(attempts[-1]["correct"]), True))
            active = None
    if active is not None and active["attempts"]:
        routes.append(v58._route_record(active, None, False))
    audit = pd.DataFrame(routes)
    complete = audit[audit["route_complete"].eq(1)] if not audit.empty else audit
    stats = {
        "initial_signals": int(len(audit)),
        "initial_signals_per_day": float(len(audit) / max(days, 1)),
        "orders": int(total_orders),
        "orders_per_day": float(total_orders / max(days, 1)),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "successes_within_5": int(complete["success"].sum()) if not complete.empty else 0,
        "failed_campaigns": int(complete["failure_after_5"].sum()) if not complete.empty else 0,
        "recovery_accuracy": float(complete["success"].mean()) if not complete.empty else np.nan,
        "first_accuracy": float(complete["first_correct"].mean()) if not complete.empty else np.nan,
        "average_attempts": float(complete["attempts_used"].mean()) if not complete.empty else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_pnl"].sum()) if not complete.empty else 0.0,
        "max_attempts": int(audit["attempts_used"].max()) if not audit.empty else 0,
        "max_topups": int(audit["topups_used"].max()) if not audit.empty else 0,
    }
    return stats, audit if with_routes else pd.DataFrame()


def _scan(
    validation_contexts: dict[str, RetryContext],
    oos_contexts: dict[str, RetryContext],
    validation_days: int,
    oos_days: int,
) -> pd.DataFrame:
    rows: list[dict] = []
    for model_name, validation_context in validation_contexts.items():
        oos_context = oos_contexts[model_name]
        for gate in GATES:
            for initial_threshold in INITIAL_THRESHOLDS:
                for retry_threshold in RETRY_THRESHOLDS:
                    validation, _ = simulate(
                        validation_context, gate, initial_threshold, retry_threshold, validation_days
                    )
                    oos, _ = simulate(oos_context, gate, initial_threshold, retry_threshold, oos_days)
                    policy = (
                        f"v63_{model_name}_{gate}_i{initial_threshold:.2f}_"
                        f"r{retry_threshold:.2f}_conditional_retry"
                    )
                    rows.append(
                        {
                            "model": policy,
                            "model_name": model_name,
                            "gate": gate,
                            "initial_threshold": initial_threshold,
                            "retry_threshold": retry_threshold,
                            "validation_initial_signals_per_day": validation["initial_signals_per_day"],
                            "validation_orders_per_day": validation["orders_per_day"],
                            "validation_failures": validation["failed_campaigns"],
                            "validation_recovery_accuracy": validation["recovery_accuracy"],
                            "validation_first_accuracy": validation["first_accuracy"],
                            "validation_average_attempts": validation["average_attempts"],
                            "oos_initial_signals_per_day": oos["initial_signals_per_day"],
                            "oos_orders_per_day": oos["orders_per_day"],
                            "oos_failures": oos["failed_campaigns"],
                            "oos_recovery_accuracy": oos["recovery_accuracy"],
                            "oos_first_accuracy": oos["first_accuracy"],
                            "oos_average_attempts": oos["average_attempts"],
                            "oos_recovery_stake_pnl": oos["recovery_stake_pnl"],
                            "validation_max_attempts": validation["max_attempts"],
                            "validation_max_topups": validation["max_topups"],
                            "oos_max_attempts": oos["max_attempts"],
                            "oos_max_topups": oos["max_topups"],
                        }
                    )
    return pd.DataFrame(rows)


def _choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    if not target.empty:
        return target.sort_values(
            ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day"],
            ascending=[True, False, False],
        ).iloc[0]
    zero = frontier[frontier["validation_failures"].eq(0)]
    if not zero.empty:
        return zero.sort_values(
            ["validation_initial_signals_per_day", "validation_first_accuracy"],
            ascending=[False, False],
        ).iloc[0]
    return frontier.sort_values(
        ["validation_failures", "validation_first_accuracy", "validation_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    historical = pd.read_csv(
        MODULE_DIR / "results_v61" / "historical_base_predictions_10m_v61.csv",
        parse_dates=["event_time"],
    )
    validation, oos = v58._load_predictions()
    for frame in (historical, validation, oos):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    historical = _attach_raw(_add_ensembles(historical), events, features)
    validation = _attach_raw(_add_ensembles(validation), events, features)
    oos = _attach_raw(_add_ensembles(oos), events, features)
    retry_train_historical = _retry_rows(historical, features, validation_days)
    retry_train_validation = _retry_rows(validation, features, validation_days)
    feature_columns = _model_features(features)

    validation_contexts: dict[str, RetryContext] = {}
    oos_contexts: dict[str, RetryContext] = {}
    for name, kind in (("retry_hist", "hist"), ("retry_lgbm", "lgbm")):
        model = _make_model(kind)
        model.fit(
            retry_train_historical[feature_columns],
            retry_train_historical["target_label"].astype(int),
        )
        oos_model = _make_model(kind)
        combined = pd.concat([retry_train_historical, retry_train_validation], ignore_index=True)
        oos_model.fit(combined[feature_columns], combined["target_label"].astype(int))
        validation_scores = _precompute_retry_scores(validation, model, feature_columns)
        oos_scores = _precompute_retry_scores(oos, oos_model, feature_columns)
        validation_contexts[name] = RetryContext(validation, validation_scores)
        oos_contexts[name] = RetryContext(oos, oos_scores)
        print(json.dumps({"status": "retry_scores_ready", "model": name}), flush=True)

    comparison = _scan(validation_contexts, oos_contexts, validation_days, oos_days)
    chosen = _choose(comparison)
    chosen_name = str(chosen["model"])
    chosen_model = str(chosen["model_name"])
    selected_oos, selected_audit = simulate(
        oos_contexts[chosen_model],
        str(chosen["gate"]),
        float(chosen["initial_threshold"]),
        float(chosen["retry_threshold"]),
        oos_days,
        with_routes=True,
    )
    selected_audit.insert(0, "policy", chosen_name)
    selected_audit.to_csv(RESULTS_DIR / "signal_audit_selected_v63.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison.to_csv(RESULTS_DIR / "sequential_10m_retry_feasibility_v63.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "run_metadata_v63.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "single_order_per_10m_slot": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "retry_model_training": "historical baseline retry rows; OOS adds validation retry rows",
                "selection_set": "validation only",
                "selected_policy": chosen_name,
                "comparison": comparison.to_dict(orient="records"),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    report = [
        "# 仅10m条件补仓模型 V63",
        "",
        "初始单使用 blend_all 方向；每次补仓使用在上一笔结果已知后才可构造的条件方向模型。总尝试仍严格为5笔，validation 选择，OOS 审计。",
        "",
        f"选中策略：`{chosen_name}`；validation 初始战役/天 {float(chosen['validation_initial_signals_per_day']):.4f}，失败 {int(chosen['validation_failures'])}；OOS 初始战役/天 {float(chosen['oos_initial_signals_per_day']):.4f}，下单/天 {float(chosen['oos_orders_per_day']):.4f}，五笔失败 {int(chosen['oos_failures'])}，恢复准确率 {float(chosen['oos_recovery_accuracy']):.6f}。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐战役审计见 signal_audit_selected_v63.csv。",
    ]
    (RESULTS_DIR / "REPORT_V63.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": chosen_name,
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_initial_signals_per_day": float(chosen["oos_initial_signals_per_day"]),
                "oos_orders_per_day": float(chosen["oos_orders_per_day"]),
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
