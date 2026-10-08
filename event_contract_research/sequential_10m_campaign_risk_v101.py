#!/usr/bin/env python3
"""V101: causal five-loss risk filter/ranker for strict 10m campaigns.

V93's current-direction retry route remains frozen.  This experiment changes
only which initial BTC/ETH 10m candidate is admitted: a model trained on
earlier completed campaigns estimates the probability that the whole
five-attempt route fails.  The initial candidate can be filtered or ranked by
that estimate.  All labels used as features are lagged, and execution remains
one order per 10m slot with at most five total attempts.
"""

from __future__ import annotations

import copy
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

import sequential_10m_retry_state_model_v100 as v100  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v101"
MAX_ATTEMPTS = 5
TARGET_INITIAL_PER_DAY = 40.0
INITIAL_LEVELS = (0.50, 0.52, 0.54, 0.56)
RISK_MODELS = ("hist", "lgbm", "logistic")
RISK_MODES = ("none", "risk_filter", "risk_rank")
RISK_QUANTILES = (0.10, 0.20, 0.30, 0.50, 0.70, 1.00)
POLICY = v100.POLICY
RISK_FEATURES = tuple(v100.BASE_FEATURES) + tuple(v100.STATE_FEATURES)


def _level_policy(level: float) -> dict:
    policy = copy.deepcopy(POLICY)
    policy["initial_thresholds"] = {
        "BTCUSDT": float(level),
        "ETHUSDT": float(max(0.50, level - 0.02)),
    }
    return policy


def _prepare(frame: pd.DataFrame, level: float) -> dict:
    # v92._prepare uses its module-level policy, so locally reproduce the
    # small candidate setup with a temporary policy object.
    policy = _level_policy(level)
    output = frame.copy()
    context = v92.v58.FastContext(output)
    work = context.frame
    score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    base_pred = work["predicted_label__blend_candidate"].astype(int).to_numpy()
    labels = work["label"].astype(int).to_numpy()
    p_up = work["p_up__blend_candidate"].astype(float).to_numpy()
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    initial = np.full(context.n_times, -1, dtype=np.int32)
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    thresholds = policy["initial_thresholds"]
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in policy["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        eligible = np.flatnonzero(
            gate[lo:hi] & np.isfinite(score[lo:hi]) & (score[lo:hi] >= row_thresholds)
        )
        if len(eligible):
            initial[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    retry = context.candidate_indices("blend_candidate", "symbol_same_direction", 0.54)
    return {
        "frame": work,
        "context": context,
        "scores": score,
        "base_preds": base_pred,
        "labels": labels,
        "p_up": p_up,
        "initial_candidates": initial,
        "retry_candidates": retry,
        "days": v100._days(work),
    }


def _campaign_rows(prepared: dict) -> pd.DataFrame:
    _, audit = v70._simulate(prepared, ("current",) * 4, with_routes=True)
    work = prepared["context"].frame
    lookup = work.set_index(["event_time", "symbol"])
    rows: list[dict] = []
    for route in audit.itertuples(index=False):
        if int(route.route_complete) != 1:
            continue
        key = (pd.to_datetime(route.initial_time, utc=True), str(route.initial_symbol))
        if key not in lookup.index:
            continue
        current = lookup.loc[key]
        if isinstance(current, pd.DataFrame):
            current = current.iloc[0]
        record = {column: current[column] for column in RISK_FEATURES}
        record["campaign_failure_5"] = int(route.failure_after_5)
        rows.append(record)
    output = pd.DataFrame(rows)
    if output.empty or output["campaign_failure_5"].nunique() < 2:
        raise RuntimeError("campaign risk training has insufficient labels")
    return output


def _make_model(kind: str):
    if kind == "hist":
        estimator = HistGradientBoostingClassifier(
            max_iter=180,
            learning_rate=0.035,
            max_leaf_nodes=15,
            min_samples_leaf=45,
            l2_regularization=6.0,
            random_state=401,
        )
        return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])
    if kind == "lgbm":
        estimator = LGBMClassifier(
            objective="binary",
            n_estimators=180,
            learning_rate=0.035,
            num_leaves=15,
            min_child_samples=45,
            reg_alpha=0.25,
            reg_lambda=6.0,
            random_state=403,
            n_jobs=1,
            verbosity=-1,
        )
        return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])
    return Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            ("classifier", LogisticRegression(C=0.20, max_iter=1400, random_state=407)),
        ]
    )


def _fit_score(train_frame: pd.DataFrame, test_frame: pd.DataFrame, level: float, kind: str) -> tuple[np.ndarray, dict]:
    train = _campaign_rows(_prepare(train_frame, level))
    model = _make_model(kind)
    y = train["campaign_failure_5"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    weight = min(20.0, negative / positive)
    model.fit(train[list(RISK_FEATURES)], y, classifier__sample_weight=np.where(y.to_numpy() == 1, weight, 1.0))
    prepared_test = _prepare(test_frame, level)
    risk = model.predict_proba(prepared_test["context"].frame[list(RISK_FEATURES)])[:, 1]
    return risk, {
        "train_rows": len(train),
        "train_failures": int(y.sum()),
        "train_failure_rate": float(y.mean()),
        "positive_weight": float(weight),
        "model": model,
    }


def _base_eligible_rows(prepared: dict, level: float) -> np.ndarray:
    """Return row-level candidates satisfying the level and V93 time rules."""
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    policy = _level_policy(level)
    mask = np.zeros(len(context.frame), dtype=bool)
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    thresholds = policy["initial_thresholds"]
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in policy["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        mask[lo:hi] = gate[lo:hi] & np.isfinite(scores[lo:hi]) & (scores[lo:hi] >= row_thresholds)
    return mask


def _candidate_indices(
    prepared: dict,
    risk: np.ndarray,
    mode: str,
    risk_limit: float | None,
    level: float,
) -> np.ndarray:
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    base_mask = _base_eligible_rows(prepared, level)
    output = np.full(context.n_times, -1, dtype=np.int32)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        eligible = np.flatnonzero(base_mask[lo:hi])
        if len(eligible) == 0:
            continue
        if mode == "risk_filter":
            eligible = eligible[
                np.isfinite(risk[lo:hi][eligible])
                & (risk[lo:hi][eligible] <= float(risk_limit))
            ]
            if len(eligible) == 0:
                continue
        if mode == "risk_rank":
            local_risk = risk[lo:hi][eligible]
            local_score = scores[lo:hi][eligible]
            finite = np.isfinite(local_risk)
            if not finite.any():
                continue
            eligible = eligible[finite]
            local_risk = local_risk[finite]
            local_score = local_score[finite]
            # Risk is primary; base confidence breaks an exact risk tie.
            order = np.lexsort((-local_score, local_risk))
            output[time_index] = lo + int(eligible[order[0]])
        else:
            output[time_index] = lo + int(eligible[np.argmax(scores[lo:hi][eligible])])
    return output


def _evaluate(
    frame: pd.DataFrame,
    level: float,
    risk: np.ndarray | None,
    mode: str,
    risk_limit: float | None,
) -> tuple[dict, pd.DataFrame]:
    prepared = _prepare(frame, level)
    if risk is not None:
        prepared["initial_candidates"] = _candidate_indices(
            prepared, risk, mode, risk_limit, level
        )
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def _split(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return frame[frame["event_time"] < cut].reset_index(drop=True), frame[frame["event_time"] >= cut].reset_index(drop=True)


def _load_recent() -> pd.DataFrame:
    frame = pd.read_csv(MODULE_DIR / "results_v94" / "predictions_recent_v94.csv", parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _quantile_limits(values: np.ndarray) -> list[float]:
    finite = values[np.isfinite(values)]
    if len(finite) == 0:
        return [0.5]
    return sorted(set(float(np.quantile(finite, q)) for q in RISK_QUANTILES))


def _stats_row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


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
    selected_payloads: dict[tuple[str, float], dict] = {}
    for kind in RISK_MODELS:
        for level in INITIAL_LEVELS:
            # Train on the earlier period and score the selection holdout.
            val_risk, val_meta = _fit_score(validation_first, validation_second, level, kind)
            val_limit_prepared = _prepare(validation_second, level)
            eligible_risk = val_risk[_base_eligible_rows(val_limit_prepared, level)]
            eligible_risk = eligible_risk[np.isfinite(eligible_risk)]
            limits = _quantile_limits(eligible_risk)
            # Fit each chronological split once; only the cheap campaign
            # simulation is repeated across risk modes/limits.
            old_risk, old_meta = _fit_score(validation_all, old_test, level, kind)
            recent_risk, recent_meta = _fit_score(development_all, recent_test, level, kind)
            for mode in RISK_MODES:
                mode_limits = [None] if mode in ("none", "risk_rank") else limits
                for risk_limit in mode_limits:
                    second_stats, _ = _evaluate(
                        validation_second,
                        level,
                        val_risk,
                        mode,
                        risk_limit,
                    )
                    old_stats, _ = _evaluate(old_test, level, old_risk, mode, risk_limit)
                    recent_stats, _ = _evaluate(recent_test, level, recent_risk, mode, risk_limit)
                    rows.append(
                        {
                            "model": kind,
                            "initial_level": level,
                            "mode": mode,
                            "risk_limit": risk_limit,
                            **_stats_row("validation_second", second_stats),
                            **_stats_row("old_oos", old_stats),
                            **_stats_row("recent", recent_stats),
                            "validation_train_rows": val_meta["train_rows"],
                            "old_oos_train_rows": old_meta["train_rows"],
                            "recent_train_rows": recent_meta["train_rows"],
                        }
                    )

    frontier = pd.DataFrame(rows)
    candidates = frontier[frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = candidates if not candidates.empty else frontier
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
    chosen_level = float(chosen["initial_level"])
    chosen_mode = str(chosen["mode"])
    chosen_limit = None if pd.isna(chosen["risk_limit"]) else float(chosen["risk_limit"])
    selected_risk, selected_meta = _fit_score(development_all, recent_test, chosen_level, chosen_kind)
    _, audit = _evaluate(recent_test, chosen_level, selected_risk, chosen_mode, chosen_limit)
    audit.insert(0, "policy", f"v101_{chosen_kind}_level{chosen_level:.2f}_{chosen_mode}_{chosen_limit}")
    audit.to_csv(RESULTS_DIR / "signal_audit_selected_v101_recent.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation_second"] = (
        frontier["model"].eq(chosen_kind)
        & frontier["initial_level"].eq(chosen_level)
        & frontier["mode"].eq(chosen_mode)
        & frontier["risk_limit"].eq(chosen_limit)
    ).astype(int)
    frontier.to_csv(RESULTS_DIR / "campaign_risk_frontier_v101.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "REPORT_V101.md").write_text(
        "\n".join(
            [
                "# 初始战役五连错风险过滤 V101",
                "",
                "只允许BTCUSDT/ETHUSDT的10m合约；初始候选由历史完成战役训练的风险模型过滤或排序，补仓沿用V93当前因果方向。所有风险特征中的标签均按时间滞后，执行仍是一槽一单、上一单结算后才允许下一单、最多5笔总尝试。",
                "",
                f"按validation后半段选择：`v101_{chosen_kind}_level{chosen_level:.2f}_{chosen_mode}_{chosen_limit}`。",
                "",
                pd.DataFrame([chosen]).to_markdown(index=False, floatfmt=".4f"),
                "",
                "完整前沿见 `campaign_risk_frontier_v101.csv`，最新独立窗口逐战役见 `signal_audit_selected_v101_recent.csv`。",
                "",
                "风险模型只降低历史样本中的估计风险，不能把未来五笔内100%命中变成保证；若五笔均错，最大路径损失仍按50.2578125单位准备。",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (RESULTS_DIR / "run_metadata_v101.json").write_text(
        json.dumps(
            {
                "horizon_minutes": 10,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "initial_levels": list(INITIAL_LEVELS),
                "risk_models": list(RISK_MODELS),
                "risk_modes": list(RISK_MODES),
                "risk_quantiles": list(RISK_QUANTILES),
                "risk_feature_count": len(RISK_FEATURES),
                "selected_model": chosen_kind,
                "selected_initial_level": chosen_level,
                "selected_mode": chosen_mode,
                "selected_risk_limit": chosen_limit,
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
                "selected_model": chosen_kind,
                "selected_initial_level": chosen_level,
                "selected_mode": chosen_mode,
                "selected_risk_limit": chosen_limit,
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
