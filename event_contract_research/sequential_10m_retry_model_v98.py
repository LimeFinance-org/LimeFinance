#!/usr/bin/env python3
"""V98: train a causal next-attempt direction model after a settled loss.

The V93 initial route is frozen.  For attempts 2--5, a retry classifier is
trained only on earlier baseline retry rows and sees current model scores,
symbol/time state, and the already-settled previous attempt.  The retry model
selects the candidate asset and direction at the next available 10m slot.
Validation-second-half, historical OOS, and the independent recent extension
are evaluated chronologically; recent data is never used for selection.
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

import optimize_v3 as v3  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v98"
MAX_ATTEMPTS = 5
ODDS = float(v3.base.ODDS[10])
POLICY = next(
    policy
    for policy in v92.POLICIES
    if policy["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56)
MODEL_KINDS = ("hist", "lgbm", "logistic")
FEATURE_COLUMNS = (
    "p_up__blend_candidate",
    "p_correct__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "symbol_code",
    "hour_sin",
    "hour_cos",
    "attempt_index",
    "previous_direction",
    "first_direction",
    "previous_symbol_code",
)
STATE_COLUMNS = (
    "attempt_index",
    "previous_direction",
    "first_direction",
    "previous_symbol_code",
)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(
        MODULE_DIR / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _prepare(frame: pd.DataFrame) -> dict:
    return v92._prepare(frame, POLICY)


def _base_feature_frame(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["symbol_code"] = output["symbol"].eq("BTCUSDT").astype(int)
    hours = output["event_time"].dt.hour + output["event_time"].dt.minute / 60.0
    phase = 2.0 * np.pi * hours / 24.0
    output["hour_sin"] = np.sin(phase)
    output["hour_cos"] = np.cos(phase)
    return output


def _retry_rows(frame: pd.DataFrame) -> pd.DataFrame:
    """Build examples from a baseline route, using only post-loss state."""
    prepared = _prepare(frame)
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    work = _base_feature_frame(prepared["frame"])
    lookup = work.set_index(["event_time", "symbol"])
    rows: list[dict] = []
    for _, route in audit.iterrows():
        times = [pd.to_datetime(value, utc=True) for value in str(route.route_times).split(";")]
        symbols = str(route.route_symbols).split(";")
        directions = [int(value == "UP") for value in str(route.route_directions).split(";")]
        for index in range(1, len(times)):
            key = (times[index], symbols[index])
            if key not in lookup.index:
                continue
            current = lookup.loc[key]
            record = {column: current[column] for column in (
                "p_up__blend_candidate",
                "p_correct__blend_candidate",
                "predicted_label__blend_candidate",
                "cross_return_diff_48",
                "symbol_code",
                "hour_sin",
                "hour_cos",
            )}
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
        estimator = HistGradientBoostingClassifier(
            max_iter=180,
            learning_rate=0.035,
            max_leaf_nodes=15,
            min_samples_leaf=50,
            l2_regularization=5.0,
            random_state=101,
        )
        return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])
    if kind == "lgbm":
        estimator = LGBMClassifier(
            objective="binary",
            n_estimators=160,
            learning_rate=0.035,
            num_leaves=15,
            min_child_samples=50,
            reg_alpha=0.2,
            reg_lambda=5.0,
            random_state=103,
            n_jobs=1,
            verbosity=-1,
        )
        return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("classifier", LogisticRegression(C=0.25, max_iter=1200, random_state=107)),
        ]
    )


class RetryContext:
    def __init__(self, prepared: dict, model, retry_threshold: float):
        self.prepared = prepared
        self.frame = _base_feature_frame(prepared["frame"])
        self.context = prepared["context"]
        self.model = model
        self.retry_threshold = float(retry_threshold)
        self.times = self.context.times
        self.n_times = self.context.n_times
        self.starts = self.context.starts
        self.ends = self.context.ends
        self.labels = prepared["labels"]
        self.symbols = self.context.symbols
        self.initial_candidates = prepared["initial_candidates"]
        self.gate = self.context.gate_mask("blend_candidate", "symbol_same_direction")
        self.base_feature = self.frame[list(FEATURE_COLUMNS[:7])].copy()
        self.state_scores: dict[tuple[int, int, int, int], np.ndarray] = {}

    def scores_for_state(self, state: tuple[int, int, int, int]) -> np.ndarray:
        if state in self.state_scores:
            return self.state_scores[state]
        attempt_index, previous_direction, first_direction, previous_symbol = state
        state_frame = self.base_feature.copy()
        state_frame["attempt_index"] = attempt_index
        state_frame["previous_direction"] = previous_direction
        state_frame["first_direction"] = first_direction
        state_frame["previous_symbol_code"] = previous_symbol
        output = self.model.predict_proba(state_frame[list(FEATURE_COLUMNS)])[:, 1]
        self.state_scores[state] = output
        return output


def _simulate(context: RetryContext, with_routes: bool = False):
    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    complete_count = 0
    successes = 0
    failures = 0
    first_correct_total = 0
    attempts_total = 0
    pnl = 0.0
    max_attempts = 0
    max_topups = 0
    incomplete = 0

    for t in range(context.n_times):
        if active is None:
            row_index = int(context.initial_candidates[t])
            executed = None
            score = None
            p_up = None
        else:
            attempts = active["attempts"]
            state = (
                len(attempts),
                int(attempts[-1]["executed"]),
                int(active["initial_direction"]),
                int(attempts[-1]["symbol"] == "BTCUSDT"),
            )
            retry_p = context.scores_for_state(state)
            retry_score = np.maximum(retry_p, 1.0 - retry_p)
            lo, hi = int(context.starts[t]), int(context.ends[t])
            eligible = np.flatnonzero(
                context.gate[lo:hi]
                & np.isfinite(retry_score[lo:hi])
                & (retry_score[lo:hi] >= context.retry_threshold)
            )
            if len(eligible) == 0:
                continue
            relative = eligible[np.argmax(retry_score[lo:hi][eligible])]
            row_index = lo + int(relative)
            p_up = float(retry_p[row_index])
            score = float(retry_score[row_index])
            executed = int(p_up >= 0.5)

        if row_index < 0:
            continue
        if active is None:
            p_up = float(context.prepared["p_up"][row_index])
            score = float(context.prepared["scores"][row_index])
            executed = int(context.prepared["base_preds"][row_index])
            active = {
                "initial_time": context.times[t],
                "initial_symbol": str(context.symbols[row_index]),
                "initial_score": score,
                "initial_base": executed,
                "initial_direction": executed,
                "attempts": [],
            }

        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / ODDS
        label = int(context.labels[row_index])
        attempts.append(
            {
                "time": context.times[t],
                "symbol": str(context.symbols[row_index]),
                "base": int(context.prepared["base_preds"][row_index]),
                "executed": int(executed),
                "label": label,
                "score": float(score),
                "p_up": float(p_up),
                "stake": float(stake),
                "correct": int(executed == label),
            }
        )
        orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            if with_routes:
                routes.append(v70._route_record(active, bool(attempts[-1]["correct"]), True))
            complete_count += 1
            successes += int(bool(attempts[-1]["correct"]))
            failures += int(not bool(attempts[-1]["correct"]))
            first_correct_total += int(attempts[0]["correct"])
            attempts_total += len(attempts)
            pnl += 1.0 if attempts[-1]["correct"] else -sum(item["stake"] for item in attempts)
            max_attempts = max(max_attempts, len(attempts))
            max_topups = max(max_topups, len(attempts) - 1)
            active = None

    if active is not None and active["attempts"]:
        if with_routes:
            routes.append(v70._route_record(active, None, False))
        incomplete += 1
        max_attempts = max(max_attempts, len(active["attempts"]))
        max_topups = max(max_topups, len(active["attempts"]) - 1)

    audit = pd.DataFrame(routes) if with_routes else pd.DataFrame()
    stats = {
        "initial_signals": int(complete_count + incomplete),
        "initial_signals_per_day": float((complete_count + incomplete) / max(1, context.prepared["days"])),
        "orders": int(orders),
        "orders_per_day": float(orders / max(1, context.prepared["days"])),
        "complete_campaigns": int(complete_count),
        "complete_campaigns_per_day": float(complete_count / max(1, context.prepared["days"])),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(1, complete_count)),
        "first_accuracy": float(first_correct_total / complete_count) if complete_count else np.nan,
        "average_attempts": float(attempts_total / complete_count) if complete_count else np.nan,
        "recovery_stake_pnl": float(pnl),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
    }
    return stats, audit


def _train_context(train_frame: pd.DataFrame, test_frame: pd.DataFrame, kind: str, threshold: float) -> tuple[RetryContext, dict]:
    train_rows = _retry_rows(train_frame)
    if train_rows["target_label"].nunique() < 2:
        raise RuntimeError("retry training target has one class")
    model = _make_model(kind)
    model.fit(train_rows[list(FEATURE_COLUMNS)], train_rows["target_label"].astype(int))
    return RetryContext(_prepare(test_frame), model, threshold), {"training_rows": len(train_rows), "target_mean": float(train_rows.target_label.mean())}


def _pref(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old_oos = v92._load_frames()
    validation_first, validation_second = _split(validation)
    recent = _load_recent()
    rows: list[dict] = []
    for kind in MODEL_KINDS:
        for threshold in RETRY_THRESHOLDS:
            # Chronological replay: each test frame is scored by a model fit
            # only on rows strictly before that frame.
            retry_second, train_second = _train_context(validation_first, validation_second, kind, threshold)
            retry_oos, train_oos = _train_context(validation, old_oos, kind, threshold)
            development = pd.concat([validation, old_oos], ignore_index=True).sort_values(["event_time", "symbol"])
            retry_recent, train_recent = _train_context(development, recent, kind, threshold)
            second_stats, _ = _simulate(retry_second)
            oos_stats, _ = _simulate(retry_oos)
            recent_stats, _ = _simulate(retry_recent)
            rows.append(
                {
                    "model": kind,
                    "retry_threshold": threshold,
                    **_pref("validation_second", second_stats),
                    **_pref("old_oos", oos_stats),
                    **_pref("recent", recent_stats),
                    "training_rows_second": train_second["training_rows"],
                    "training_rows_oos": train_oos["training_rows"],
                    "training_rows_recent": train_recent["training_rows"],
                }
            )

    frontier = pd.DataFrame(rows)
    baseline = {}
    for name, frame in (("validation_second", validation_second), ("old_oos", old_oos), ("recent", recent)):
        stats, _ = v70._simulate(_prepare(frame), ("current",) * 4)
        baseline.update(_pref(name, stats))
    baseline_row = {"model": "baseline_current", "retry_threshold": np.nan, **baseline}
    frontier = pd.concat([frontier, pd.DataFrame([baseline_row])], ignore_index=True)

    candidates = frontier[frontier.model.ne("baseline_current")].copy()
    chosen = candidates.sort_values(
        ["validation_second_failed_campaigns", "validation_second_first_accuracy", "validation_second_initial_signals_per_day"],
        ascending=[True, False, False],
    ).iloc[0]
    selected_kind = str(chosen["model"])
    selected_threshold = float(chosen["retry_threshold"])
    development = pd.concat([validation, old_oos], ignore_index=True).sort_values(["event_time", "symbol"])
    selected_context, _ = _train_context(development, recent, selected_kind, selected_threshold)
    _, audit = _simulate(selected_context, with_routes=True)
    audit.insert(0, "policy", f"v98_{selected_kind}_retry{selected_threshold:.2f}")
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v98_recent.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation_second"] = (
        frontier.model.eq(selected_kind) & frontier.retry_threshold.eq(selected_threshold)
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "retry_model_frontier_v98.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V98.md").write_text(
        "\n".join(
            [
                "# 仅10m条件补仓模型 V98",
                "",
                "V93初始信号与门槛冻结；补仓模型只用上一笔已经结算为错误的状态和当前候选的因果模型分数，重新预测下一笔方向并选候选资产。",
                "训练按时间前推：validation后半段只用validation前半段；旧OOS只用完整validation；近期窗口只用validation+旧OOS。",
                "",
                f"按validation后半段选择：`v98_{selected_kind}_retry{selected_threshold:.2f}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "基线为V93当前方向补仓；完整比较见 `retry_model_frontier_v98.csv`，近期逐战役见 `signal_audit_selected_v98_recent.csv`。",
                "",
                "该条件模型仍不能把未来五笔内命中保证为100%；任何五连错都必须按最大亏损50.2578125单位做风险准备。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v98.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "candidate_policy": POLICY,
                "model_kinds": list(MODEL_KINDS),
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "chronology": "validation first -> validation second; validation -> old OOS; validation+old OOS -> recent",
                "selected_model": selected_kind,
                "selected_retry_threshold": selected_threshold,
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
                "selected_model": selected_kind,
                "selected_retry_threshold": selected_threshold,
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
