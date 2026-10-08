#!/usr/bin/env python3
"""V100: causal state-aware retry direction model for the strict 10m route.

The initial V93 candidate rule is frozen.  After a settled losing attempt, a
separate model chooses the next BTC/ETH 10m candidate and direction.  It sees
only information available at that timestamp: the current causal model
score, lagged model hit-rate/error state for the asset and the whole market,
clock state, and the already-settled route state.  There is still one global
order per 10m slot and at most five total attempts.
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
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v100"
MAX_ATTEMPTS = 5
ODDS = 0.8
TARGET_INITIAL_PER_DAY = 40.0
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
MODEL_KINDS = ("hist", "lgbm", "logistic")
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60)
RETRY_GATES = ("none", "symbol_same_direction")

BASE_FEATURES = (
    "p_up__blend_candidate",
    "p_correct__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "symbol_code",
    "hour_sin",
    "hour_cos",
)
STATE_FEATURES: list[str] = [
    "state_symbol_last_label",
    "state_symbol_last_correct",
    "state_symbol_last_error",
    "state_global_last_label",
    "state_global_last_correct",
    "state_global_last_error",
]
for _window in (3, 6, 12, 24, 48, 96):
    STATE_FEATURES.extend(
        [
            f"state_symbol_correct_{_window}",
            f"state_symbol_error_{_window}",
            f"state_symbol_label_{_window}",
            f"state_global_correct_{_window}",
            f"state_global_error_{_window}",
            f"state_global_label_{_window}",
        ]
    )
STATE_FEATURES.extend(
    [
        "state_symbol_direction_run",
        "state_global_direction_run",
    ]
)
RETRY_STATE_FEATURES = (
    "attempt_index",
    "previous_direction",
    "first_direction",
    "previous_symbol_code",
)
FEATURES = tuple(dict.fromkeys([*BASE_FEATURES, *STATE_FEATURES, *RETRY_STATE_FEATURES]))


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    return max(
        int(
            (
                frame["event_time"].max().normalize()
                - frame["event_time"].min().normalize()
            ).days
        )
        + 1,
        1,
    )


def _state_features(frame: pd.DataFrame) -> pd.DataFrame:
    """Add lagged state features; every label feature is shifted by time."""
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    output["symbol_code"] = output["symbol"].eq("BTCUSDT").astype(int)
    hour = output["event_time"].dt.hour + output["event_time"].dt.minute / 60.0
    phase = 2.0 * np.pi * hour / 24.0
    output["hour_sin"] = np.sin(phase)
    output["hour_cos"] = np.cos(phase)

    output["_base_pred"] = output["predicted_label__blend_candidate"].astype(int)
    output["_base_p_up"] = output["p_up__blend_candidate"].astype(float)
    output["_base_correct"] = (
        output["_base_pred"].to_numpy() == output["label"].astype(int).to_numpy()
    ).astype(float)
    output["_base_error"] = output["label"].astype(float) - output["_base_p_up"]

    grouped = output.groupby("symbol", sort=False)
    output["state_symbol_last_label"] = grouped["label"].shift(1)
    output["state_symbol_last_correct"] = grouped["_base_correct"].shift(1)
    output["state_symbol_last_error"] = grouped["_base_error"].shift(1)
    output["state_symbol_direction_run"] = np.nan
    for _, indices in output.groupby("symbol", sort=False).groups.items():
        indices = list(indices)
        directions = output.loc[indices, "_base_pred"].to_numpy(dtype=int)
        run = np.ones(len(indices), dtype=float)
        for index in range(1, len(indices)):
            if directions[index] == directions[index - 1]:
                run[index] = run[index - 1] + 1.0
        # The current run is causal because it only uses current model output,
        # not the current or future label.
        output.loc[indices, "state_symbol_direction_run"] = run

    for window in (3, 6, 12, 24, 48, 96):
        minimum = max(3, window // 3)
        output[f"state_symbol_correct_{window}"] = grouped["_base_correct"].transform(
            lambda values, window=window, minimum=minimum: values.shift(1).rolling(
                window, min_periods=minimum
            ).mean()
        )
        output[f"state_symbol_error_{window}"] = grouped["_base_error"].transform(
            lambda values, window=window, minimum=minimum: values.shift(1).rolling(
                window, min_periods=minimum
            ).mean()
        )
        output[f"state_symbol_label_{window}"] = grouped["label"].transform(
            lambda values, window=window, minimum=minimum: values.shift(1).rolling(
                window, min_periods=minimum
            ).mean()
        )

    # Aggregate at the previous event timestamp.  This avoids allowing the
    # other asset's same-timestamp outcome into the current row's features.
    time_state = (
        output.groupby("event_time", sort=True)
        .agg(
            _global_label=("label", "mean"),
            _global_correct=("_base_correct", "mean"),
            _global_error=("_base_error", "mean"),
        )
        .sort_index()
    )
    previous_global_label = time_state["_global_label"].shift(1)
    previous_global_correct = time_state["_global_correct"].shift(1)
    previous_global_error = time_state["_global_error"].shift(1)
    output["state_global_last_label"] = output["event_time"].map(previous_global_label)
    output["state_global_last_correct"] = output["event_time"].map(previous_global_correct)
    output["state_global_last_error"] = output["event_time"].map(previous_global_error)
    output["state_global_direction_run"] = np.nan
    global_direction = output.groupby("event_time", sort=True)["_base_pred"].mean()
    global_direction = (global_direction >= 0.5).astype(int)
    global_run = pd.Series(index=global_direction.index, dtype=float)
    previous = None
    length = 0.0
    for timestamp, direction in global_direction.items():
        length = length + 1.0 if previous is not None and direction == previous else 1.0
        global_run.loc[timestamp] = length
        previous = direction
    output["state_global_direction_run"] = output["event_time"].map(global_run)

    for window in (3, 6, 12, 24, 48, 96):
        minimum = max(3, window // 3)
        for source, target in (
            ("_global_correct", "correct"),
            ("_global_error", "error"),
            ("_global_label", "label"),
        ):
            rolling = time_state[source].shift(1).rolling(
                window, min_periods=minimum
            ).mean()
            output[f"state_global_{target}_{window}"] = output["event_time"].map(rolling)

    return output.drop(columns=["_base_pred", "_base_p_up", "_base_correct", "_base_error"])


def _prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _retry_rows(prepared: dict) -> pd.DataFrame:
    """Build causal retry examples from the frozen current-direction route."""
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    work = prepared["context"].frame.copy()
    lookup = work.set_index(["event_time", "symbol"])
    rows: list[dict] = []
    for route in audit.itertuples(index=False):
        times = [pd.to_datetime(value, utc=True) for value in str(route.route_times).split(";")]
        symbols = str(route.route_symbols).split(";")
        directions = [int(value == "UP") for value in str(route.route_directions).split(";")]
        for index in range(1, len(times)):
            key = (times[index], symbols[index])
            if key not in lookup.index:
                continue
            current = lookup.loc[key]
            if isinstance(current, pd.DataFrame):
                current = current.iloc[0]
            record = {column: current[column] for column in BASE_FEATURES + tuple(STATE_FEATURES)}
            record.update(
                {
                    "attempt_index": index,
                    "previous_direction": directions[index - 1],
                    "first_direction": directions[0],
                    "previous_symbol_code": int(symbols[index - 1] == "BTCUSDT"),
                    "target_label": int(current["label"]),
                }
            )
            rows.append(record)
    output = pd.DataFrame(rows)
    if output.empty:
        raise RuntimeError("no retry rows")
    return output


def _make_model(kind: str):
    if kind == "hist":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=180,
                        learning_rate=0.035,
                        max_leaf_nodes=15,
                        min_samples_leaf=50,
                        l2_regularization=6.0,
                        random_state=301,
                    ),
                ),
            ]
        )
    if kind == "lgbm":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    LGBMClassifier(
                        objective="binary",
                        n_estimators=180,
                        learning_rate=0.035,
                        num_leaves=15,
                        min_child_samples=50,
                        reg_alpha=0.25,
                        reg_lambda=6.0,
                        random_state=303,
                        n_jobs=1,
                        verbosity=-1,
                    ),
                ),
            ]
        )
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("classifier", LogisticRegression(C=0.20, max_iter=1400, random_state=307)),
        ]
    )


def _fit_model(train_frame: pd.DataFrame, kind: str):
    prepared = _prepare(train_frame)
    rows = _retry_rows(prepared)
    if rows["target_label"].nunique() < 2:
        raise RuntimeError("retry training has one label class")
    model = _make_model(kind)
    model.fit(rows[list(FEATURES)], rows["target_label"].astype(int))
    return model, {"training_rows": len(rows), "target_mean": float(rows.target_label.mean())}


class RetryContext:
    def __init__(self, prepared: dict, model, threshold: float, gate: str):
        self.prepared = prepared
        self.context = prepared["context"]
        self.frame = self.context.frame.copy()
        self.model = model
        self.threshold = float(threshold)
        self.gate = self.context.gate_mask("blend_candidate", gate)
        self.times = self.context.times
        self.starts = self.context.starts
        self.ends = self.context.ends
        self.labels = prepared["labels"]
        self.symbols = self.context.symbols
        self.state_scores: dict[tuple[int, int, int, int], np.ndarray] = {}
        self.base_features = self.frame[list(BASE_FEATURES + tuple(STATE_FEATURES))].copy()

    def scores_for_state(self, state: tuple[int, int, int, int]) -> np.ndarray:
        if state in self.state_scores:
            return self.state_scores[state]
        attempt_index, previous_direction, first_direction, previous_symbol = state
        state_frame = self.base_features.copy()
        state_frame["attempt_index"] = attempt_index
        state_frame["previous_direction"] = previous_direction
        state_frame["first_direction"] = first_direction
        state_frame["previous_symbol_code"] = previous_symbol
        values = self.model.predict_proba(state_frame[list(FEATURES)])[:, 1]
        self.state_scores[state] = values
        return values

    def retry_candidate(self, time_index: int, state: tuple[int, int, int, int]) -> tuple[int, float, float]:
        probabilities = self.scores_for_state(state)
        scores = np.maximum(probabilities, 1.0 - probabilities)
        lo, hi = int(self.starts[time_index]), int(self.ends[time_index])
        eligible = np.flatnonzero(
            self.gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= self.threshold)
        )
        if len(eligible) == 0:
            return -1, np.nan, np.nan
        relative = eligible[np.argmax(scores[lo:hi][eligible])]
        row_index = lo + int(relative)
        return row_index, float(probabilities[row_index]), float(scores[row_index])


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
        "route_p_corrects": ";".join(f"{item['score']:.6f}" for item in attempts),
        "route_model_p_ups": ";".join(f"{item['model_p_up']:.6f}" for item in attempts),
        "route_stakes": ";".join(f"{item['stake']:.6f}" for item in attempts),
        "recovery_stake_pnl": (1.0 if success else -sum(item["stake"] for item in attempts)) if complete else np.nan,
    }


def _simulate(context: RetryContext, with_routes: bool = False) -> tuple[dict, pd.DataFrame]:
    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    complete = 0
    successes = 0
    failures = 0
    first_correct = 0
    attempts_total = 0
    pnl = 0.0
    max_attempts = 0
    incomplete = 0

    for time_index in range(context.context.n_times):
        if active is None:
            row_index = int(context.prepared["initial_candidates"][time_index])
            model_p_up = np.nan
            score = float(context.prepared["scores"][row_index]) if row_index >= 0 else np.nan
            executed = int(context.prepared["base_preds"][row_index]) if row_index >= 0 else 0
        else:
            attempts = active["attempts"]
            state = (
                len(attempts),
                int(attempts[-1]["executed"]),
                int(active["initial_direction"]),
                int(attempts[-1]["symbol"] == "BTCUSDT"),
            )
            row_index, model_p_up, score = context.retry_candidate(time_index, state)
            if row_index < 0:
                continue
            executed = int(model_p_up >= 0.5)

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
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / ODDS
        label = int(context.labels[row_index])
        base_pred = int(context.prepared["base_preds"][row_index])
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "base": base_pred,
                "executed": executed,
                "label": label,
                "score": float(score),
                "model_p_up": float(model_p_up) if np.isfinite(model_p_up) else float(context.prepared["p_up"][row_index]),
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
        "initial_signals_per_day": float((complete + incomplete) / max(1, context.prepared["days"])),
        "orders": int(orders),
        "orders_per_day": float(orders / max(1, context.prepared["days"])),
        "complete_campaigns": int(complete),
        "complete_campaigns_per_day": float(complete / max(1, context.prepared["days"])),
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
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _score_set(train_frame: pd.DataFrame, test_frame: pd.DataFrame, kind: str) -> tuple[dict, pd.DataFrame]:
    model, meta = _fit_model(train_frame, kind)
    prepared = _prepare(test_frame)
    context = RetryContext(prepared, model, 0.50, "none")
    return meta, context


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation_raw, old_oos_raw = v92._load_frames()
    recent_raw = _load_recent()

    validation_all = _state_features(validation_raw)
    validation_first, validation_second = _split(validation_all)
    development_raw = pd.concat([validation_raw, old_oos_raw], ignore_index=True).sort_values(
        ["event_time", "symbol"]
    )
    development_all = _state_features(development_raw)
    development_train = development_all[development_all["event_time"] < old_oos_raw["event_time"].min()].copy()
    development_test = development_all[development_all["event_time"] >= old_oos_raw["event_time"].min()].copy()
    recent_all = _state_features(pd.concat([development_raw, recent_raw], ignore_index=True).sort_values(["event_time", "symbol"]))
    recent_test = recent_all[recent_all["event_time"] >= recent_raw["event_time"].min()].copy()

    rows: list[dict] = []
    fitted: dict[str, tuple[object, dict]] = {}
    test_contexts: dict[tuple[str, str, float, str], RetryContext] = {}
    for kind in MODEL_KINDS:
        model_val, meta_val = _fit_model(validation_first, kind)
        model_oos, meta_oos = _fit_model(development_train, kind)
        model_recent, meta_recent = _fit_model(development_all, kind)
        fitted[kind] = (model_val, meta_val)
        for threshold in RETRY_THRESHOLDS:
            for gate in RETRY_GATES:
                second_context = RetryContext(_prepare(validation_second), model_val, threshold, gate)
                old_context = RetryContext(_prepare(development_test), model_oos, threshold, gate)
                recent_context = RetryContext(_prepare(recent_test), model_recent, threshold, gate)
                second_stats, _ = _simulate(second_context)
                old_stats, _ = _simulate(old_context)
                recent_stats, _ = _simulate(recent_context)
                rows.append(
                    {
                        "model": kind,
                        "retry_threshold": threshold,
                        "retry_gate": gate,
                        **_prefix("validation_second", second_stats),
                        **_prefix("old_oos", old_stats),
                        **_prefix("recent", recent_stats),
                        "training_rows_second": meta_val["training_rows"],
                        "training_rows_old_oos": meta_oos["training_rows"],
                        "training_rows_recent": meta_recent["training_rows"],
                    }
                )

    # Baseline on the same three evaluation windows.
    baseline_rows = []
    for name, frame in (
        ("validation_second", validation_second),
        ("old_oos", development_test),
        ("recent", recent_test),
    ):
        stats, _ = v92._simulate(frame, POLICY)
        baseline_rows.append(_prefix(name, stats))
    baseline = {key: value for item in baseline_rows for key, value in item.items()}
    rows.append({"model": "baseline_v93_current", "retry_threshold": np.nan, "retry_gate": "current", **baseline})

    frontier = pd.DataFrame(rows)
    candidates = frontier[frontier["model"].ne("baseline_v93_current")].copy()
    eligible = candidates[candidates["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)]
    pool = eligible if not eligible.empty else candidates
    chosen = pool.sort_values(
        [
            "validation_second_failed_campaigns",
            "validation_second_first_accuracy",
            "validation_second_initial_signals_per_day",
            "validation_second_recovery_stake_pnl",
        ],
        ascending=[True, False, False, False],
    ).iloc[0]
    chosen_kind = str(chosen["model"])
    chosen_threshold = float(chosen["retry_threshold"])
    chosen_gate = str(chosen["retry_gate"])
    selected_model, _ = _fit_model(development_all, chosen_kind)
    selected_context = RetryContext(_prepare(recent_test), selected_model, chosen_threshold, chosen_gate)
    _, audit = _simulate(selected_context, with_routes=True)
    audit.insert(0, "policy", f"v100_{chosen_kind}_t{chosen_threshold:.2f}_{chosen_gate}")
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v100_recent.csv", index=False, encoding="utf-8-sig")

    frontier["selected_on_validation_second"] = (
        frontier["model"].eq(chosen_kind)
        & frontier["retry_threshold"].eq(chosen_threshold)
        & frontier["retry_gate"].eq(chosen_gate)
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "retry_state_model_frontier_v100.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V100.md").write_text(
        "\n".join(
            [
                "# 因果状态补仓模型 V100",
                "",
                "V93初始候选冻结；补仓只在上一笔结算错误后进行，模型使用当前因果方向概率、资产级/全局滞后命中率与误差状态，以及已结算的战役状态。实际执行仍只有10m、单线程、最多5笔总尝试。",
                "",
                f"按validation后半段选择：`v100_{chosen_kind}_t{chosen_threshold:.2f}_{chosen_gate}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "基线为V93当前方向补仓；完整比较见 `retry_state_model_frontier_v100.csv`，近期逐战役见 `signal_audit_selected_v100_recent.csv`。",
                "",
                "所有历史标签特征均按事件时间滞后；结果仍是回测审计，不构成未来五笔内100%命中的保证。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v100.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_policy": POLICY,
                "model_kinds": list(MODEL_KINDS),
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "retry_gates": list(RETRY_GATES),
                "feature_count": len(FEATURES),
                "selection_chronology": "validation first -> validation second; validation -> old OOS; validation+old OOS -> recent",
                "selected_model": chosen_kind,
                "selected_retry_threshold": chosen_threshold,
                "selected_retry_gate": chosen_gate,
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
                "selected_model": chosen_kind,
                "selected_retry_threshold": chosen_threshold,
                "selected_retry_gate": chosen_gate,
                "validation_second_failures": int(chosen["validation_second_failed_campaigns"]),
                "old_oos_failures": int(chosen["old_oos_failed_campaigns"]),
                "recent_failures": int(chosen["recent_failed_campaigns"]),
                "recent_initial_per_day": float(chosen["recent_initial_signals_per_day"]),
                "recent_recovery_accuracy": float(chosen["recent_recovery_accuracy"]),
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
