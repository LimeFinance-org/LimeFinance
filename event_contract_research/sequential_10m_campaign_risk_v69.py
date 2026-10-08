#!/usr/bin/env python3
"""V69: causal campaign-level risk filtering for the strict 10m route.

The target is not ordinary direction correctness.  For each historical
candidate, V69 labels whether the exact next-five-attempt route would lose all
five times.  A risk model is trained only on older walk-forward predictions,
then used to rank or filter current initial candidates.  The actual execution
simulation remains one global order per 10m slot, wait for settlement, and at
most five total attempts.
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
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v69"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
HISTORICAL_START = pd.Timestamp("2026-03-15T00:00:00Z")
INITIAL_THRESHOLDS = (0.54,)
RETRY_THRESHOLDS = (0.52,)
GATES = ("none", "symbol_same_direction")
RISK_MODES = ("filter_initial", "filter_all")
RISK_QUANTILES = (0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30, 0.50, 1.00)
RANK_BETAS = (0.25, 0.50, 1.00, 2.00, 5.00)


def _normalize_predictions(frame: pd.DataFrame, alias: str | None = None) -> pd.DataFrame:
    output = frame.copy()
    if alias is not None:
        source = v58.v57._prediction_columns(alias)
        output = output.rename(
            columns={
                source["p_up"]: "p_up",
                source["p_correct"]: "p_correct",
                source["predicted_label"]: "predicted_label",
            }
        )
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_cached(split_name: str) -> pd.DataFrame:
    path = MODULE_DIR / "results_v62" / f"predictions_{split_name}_dyn_hist_exp14.csv"
    return _normalize_predictions(pd.read_csv(path, parse_dates=["event_time"]), "dyn_hist_exp14")


def _build_historical(events: pd.DataFrame, features: list[str], split: base.Split) -> pd.DataFrame:
    historical = v62._dynamic_predictions(
        events,
        features,
        HISTORICAL_START,
        split.train_end,
        "hist",
        14,
    )
    return _normalize_predictions(historical)


def _add_raw(frame: pd.DataFrame, events: pd.DataFrame, features: list[str]) -> pd.DataFrame:
    source = events[["event_time", "symbol", *features]].drop_duplicates(["event_time", "symbol"])
    keep = [column for column in source.columns if column not in frame.columns or column in {"event_time", "symbol"}]
    return frame.merge(source[keep], on=["event_time", "symbol"], how="inner", validate="one_to_one")


def _add_causal_context(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.sort_values(["symbol", "event_time"]).reset_index(drop=True).copy()
    output["row_correct"] = output["predicted_label"].astype(int).eq(output["label"].astype(int)).astype(float)
    output["row_direction"] = output["label"].astype(float)
    output["other_symbol"] = output["symbol"].map({"BTCUSDT": "ETHUSDT", "ETHUSDT": "BTCUSDT"})
    other = output[["event_time", "symbol", "p_up", "p_correct", "predicted_label"]].copy()
    other["symbol"] = other["symbol"].map({"BTCUSDT": "ETHUSDT", "ETHUSDT": "BTCUSDT"})
    other = other.rename(
        columns={
            "p_up": "other_p_up",
            "p_correct": "other_p_correct",
            "predicted_label": "other_predicted_label",
        }
    )
    output = output.merge(
        other[["event_time", "symbol", "other_p_up", "other_p_correct", "other_predicted_label"]],
        on=["event_time", "symbol"],
        how="left",
        validate="one_to_one",
    )
    output["p_margin"] = output["p_correct"] - 0.5
    output["other_p_margin"] = output["other_p_correct"] - 0.5
    output["pair_p_correct_diff"] = output["p_correct"] - output["other_p_correct"]
    output["pair_same_direction"] = output["predicted_label"].eq(output["other_predicted_label"]).astype(float)
    for window in (3, 6, 12, 24, 72, 144):
        output[f"prior_label_rate_{window}"] = output.groupby("symbol", sort=False)["row_direction"].transform(
            lambda series, window=window: series.shift(1).rolling(window, min_periods=3).mean()
        )
        output[f"prior_correct_rate_{window}"] = output.groupby("symbol", sort=False)["row_correct"].transform(
            lambda series, window=window: series.shift(1).rolling(window, min_periods=3).mean()
        )
        output[f"prior_abs_return_mean_{window}"] = output.groupby("symbol", sort=False)["future_return"].transform(
            lambda series, window=window: series.shift(1).abs().rolling(window, min_periods=3).mean()
        )
    output["direction_run"] = 1.0
    for symbol, group in output.groupby("symbol", sort=False):
        labels = group["row_direction"].to_numpy(dtype=float)
        run = np.ones(len(group), dtype=float)
        for index in range(1, len(group)):
            if labels[index] == labels[index - 1]:
                run[index] = run[index - 1] + 1.0
        # The current label is the target and is not visible at signal time;
        # expose only the completed run through the previous event.
        output.loc[group.index, "direction_run"] = np.roll(run, 1)
        output.loc[group.index[0], "direction_run"] = 1.0
    hour = output["event_time"].dt.hour + output["event_time"].dt.minute / 60.0
    output["hour_sin"] = np.sin(2.0 * np.pi * hour / 24.0)
    output["hour_cos"] = np.cos(2.0 * np.pi * hour / 24.0)
    output["is_eth"] = output["symbol"].eq("ETHUSDT").astype(float)
    return output.replace([np.inf, -np.inf], np.nan)


def _route_failure_targets(frame: pd.DataFrame, gate: str = "none", retry_threshold: float = 0.50) -> pd.DataFrame:
    """Label each candidate's own five-attempt route causally for training."""
    context = v58.FastContext(
        frame.assign(
            **{
                "p_up__risk_base": frame["p_up"],
                "p_correct__risk_base": frame["p_correct"],
                "predicted_label__risk_base": frame["predicted_label"],
            }
        )
    )
    retry_indices = context.candidate_indices("risk_base", gate, retry_threshold)
    labels = context.labels
    time_positions = {time: index for index, time in enumerate(context.times)}
    output = frame.copy()
    output["campaign_failure_5"] = np.nan
    output["campaign_target_complete"] = 0
    row_positions = {
        (time, symbol): index
        for index, (time, symbol) in enumerate(zip(output["event_time"], output["symbol"]))
    }
    for row_index, row in context.frame.iterrows():
        start_time_index = time_positions[row["event_time"]]
        attempts = 0
        success = False
        for time_index in range(start_time_index, context.n_times):
            candidate_index = int(row_index) if time_index == start_time_index else int(retry_indices[time_index])
            if candidate_index < 0:
                continue
            attempts += 1
            # The strict ``model`` route uses the current candidate's
            # direction on every attempt; it is not a fixed-direction route.
            direction = int(context.frame.iloc[candidate_index]["predicted_label"])
            if int(labels[candidate_index]) == direction:
                success = True
                break
            if attempts >= MAX_ATTEMPTS:
                break
        key = (row["event_time"], row["symbol"])
        original_index = row_positions[key]
        # A success is fully observed as soon as one attempt is correct.  A
        # failure needs all five wrong attempts; near the data boundary those
        # unfinished failures remain excluded.
        if success or attempts >= MAX_ATTEMPTS:
            output.loc[original_index, "campaign_failure_5"] = int(not success)
            output.loc[original_index, "campaign_target_complete"] = 1
    return output


RISK_FEATURES = list(
    dict.fromkeys(
        [
            "p_up",
            "p_correct",
            "predicted_label",
            "other_p_up",
            "other_p_correct",
            "other_predicted_label",
            "p_margin",
            "other_p_margin",
            "pair_p_correct_diff",
            "pair_same_direction",
            "cross_return_diff_48",
            "prior_label_rate_3",
            "prior_label_rate_6",
            "prior_label_rate_12",
            "prior_label_rate_24",
            "prior_label_rate_72",
            "prior_label_rate_144",
            "prior_correct_rate_3",
            "prior_correct_rate_6",
            "prior_correct_rate_12",
            "prior_correct_rate_24",
            "prior_correct_rate_72",
            "prior_correct_rate_144",
            "prior_abs_return_mean_3",
            "prior_abs_return_mean_6",
            "prior_abs_return_mean_12",
            "prior_abs_return_mean_24",
            "prior_abs_return_mean_72",
            "prior_abs_return_mean_144",
            "direction_run",
            "hour_sin",
            "hour_cos",
            "is_eth",
            *v21.FEATURE_COLUMNS,
        ]
    )
)


def _make_risk_model(kind: str):
    if kind == "histgb":
        estimator = HistGradientBoostingClassifier(
            max_iter=240,
            learning_rate=0.03,
            max_leaf_nodes=15,
            min_samples_leaf=80,
            l2_regularization=6.0,
            random_state=69,
        )
    elif kind == "lgbm":
        estimator = LGBMClassifier(
            objective="binary",
            n_estimators=240,
            learning_rate=0.03,
            num_leaves=15,
            min_child_samples=80,
            reg_alpha=0.25,
            reg_lambda=6.0,
            random_state=69,
            n_jobs=1,
            verbosity=-1,
        )
    else:
        raise ValueError(kind)
    return Pipeline([("imputer", SimpleImputer(strategy="median")), ("classifier", estimator)])


def _fit_score(train: pd.DataFrame, validation: pd.DataFrame, oos: pd.DataFrame, kind: str):
    train = train[train["campaign_target_complete"].eq(1)].dropna(subset=["campaign_failure_5"]).copy()
    model = _make_risk_model(kind)
    y = train["campaign_failure_5"].astype(int)
    positive = max(int(y.sum()), 1)
    negative = max(len(y) - positive, 1)
    weight = min(30.0, negative / positive)
    sample_weight = np.where(y.to_numpy() == 1, weight, 1.0)
    model.fit(train[RISK_FEATURES], y, classifier__sample_weight=sample_weight)
    val = validation.copy()
    out = oos.copy()
    val["risk_fail_prob"] = model.predict_proba(val[RISK_FEATURES])[:, 1]
    out["risk_fail_prob"] = model.predict_proba(out[RISK_FEATURES])[:, 1]
    return val, out, {"risk_train_rows": len(train), "risk_train_failures": int(y.sum()), "risk_train_fail_rate": float(y.mean()), "risk_positive_weight": weight}


class RiskContext:
    def __init__(self, frame: pd.DataFrame, gate: str, initial_threshold: float, retry_threshold: float, risk_mode: str, risk_value: float):
        self.frame = frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        base_context = v58.FastContext(
            self.frame.assign(
                **{
                    "p_up__risk_base": self.frame["p_up"],
                    "p_correct__risk_base": self.frame["p_correct"],
                    "predicted_label__risk_base": self.frame["predicted_label"],
                }
            )
        )
        self.base = base_context
        self.gate_ok = base_context.gate_mask("risk_base", gate)
        self.times = base_context.times
        self.n_times = base_context.n_times
        self.starts = base_context.starts
        self.ends = base_context.ends
        self.labels = base_context.labels
        self.symbols = base_context.symbols
        self.p_up = self.frame["p_up"].astype(float).to_numpy()
        self.base_score = self.frame["p_correct"].astype(float).to_numpy()
        self.risk = self.frame["risk_fail_prob"].astype(float).to_numpy()
        self.initial_threshold = initial_threshold
        self.retry_threshold = retry_threshold
        self.risk_mode = risk_mode
        self.risk_value = risk_value
        self.times_index = {time: index for index, time in enumerate(self.times)}

    def _score(self) -> np.ndarray:
        if self.risk_mode.startswith("rank"):
            return self.base_score - self.risk_value * self.risk
        return self.base_score

    def candidate(self, time_index: int, initial: bool) -> int:
        lo, hi = self.starts[time_index], self.ends[time_index]
        threshold = self.initial_threshold if initial else self.retry_threshold
        score = self._score()
        eligible = self.gate_ok[lo:hi] & np.isfinite(self.base_score[lo:hi]) & (self.base_score[lo:hi] >= threshold)
        if self.risk_mode.startswith("filter"):
            if self.risk_mode == "filter_initial" and initial:
                eligible &= self.risk[lo:hi] <= self.risk_value
            elif self.risk_mode == "filter_all":
                eligible &= self.risk[lo:hi] <= self.risk_value
        eligible_indices = np.flatnonzero(eligible)
        if not len(eligible_indices):
            return -1
        return lo + int(eligible_indices[np.argmax(score[lo:hi][eligible_indices])])


def _simulate(context: RiskContext, days: int, with_routes: bool = False):
    active: dict | None = None
    routes: list[dict] = []
    total_orders = 0
    for time_index in range(context.n_times):
        row_index = context.candidate(time_index, active is None)
        if row_index < 0:
            continue
        label = int(context.labels[row_index])
        direction = int(context.frame.iloc[row_index]["predicted_label"])
        score = float(context.base_score[row_index])
        p_up = float(context.p_up[row_index])
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": context.symbols[row_index],
                "initial_score": score,
                "initial_base_pred": direction,
                "initial_executed_pred": direction,
                "initial_flip": 0,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative_loss = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative_loss + 1.0) / float(base.ODDS[HORIZON])
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": context.symbols[row_index],
                "base_pred": direction,
                "executed_pred": direction,
                "label": label,
                "score": score,
                "p_up": p_up,
                "stake": stake,
                "flip": 0,
                "correct": int(direction == label),
            }
        )
        total_orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            routes.append(v58._route_record(active, bool(attempts[-1]["correct"]), True))
            active = None
        elif len(attempts) < MAX_ATTEMPTS:
            # The next row is chosen on the next time slot by the normal loop.
            pass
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


def _risk_values(frame: pd.DataFrame, mode: str) -> tuple[float, ...]:
    values = frame["risk_fail_prob"].dropna().to_numpy(dtype=float)
    if mode.startswith("filter"):
        return tuple(sorted(set(float(np.quantile(values, q)) for q in RISK_QUANTILES)))
    return RANK_BETAS


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    historical_path = RESULTS_DIR / "campaign_risk_historical_v69.pkl"
    validation_cache = RESULTS_DIR / "campaign_risk_validation_v69.pkl"
    oos_cache = RESULTS_DIR / "campaign_risk_oos_v69.pkl"
    if historical_path.exists() and validation_cache.exists() and oos_cache.exists():
        historical = pd.read_pickle(historical_path)
        validation = pd.read_pickle(validation_cache)
        oos = pd.read_pickle(oos_cache)
        # Older interrupted runs used a fixed initial direction while labeling
        # the route.  Rebuild that target from the cached causal frame if its
        # failure rate is far above the observed strict-route rate.
        if float(historical["campaign_failure_5"].mean()) > 0.10:
            historical = _route_failure_targets(
                historical.drop(columns=["campaign_failure_5", "campaign_target_complete"])
            )
            historical.to_pickle(historical_path)
        print(json.dumps({"status": "cache_loaded"}, ensure_ascii=False), flush=True)
    else:
        events, features = v35.build_dataset()
        events10 = events[events["horizon_minutes"].eq(HORIZON)].copy()
        split = base.make_split(events)
        historical = _add_causal_context(_add_raw(_build_historical(events10, features, split), events10, features))
        validation = _add_causal_context(_add_raw(_load_cached("validation"), events10, features))
        oos = _add_causal_context(_add_raw(_load_cached("oos"), events10, features))
        historical = _route_failure_targets(historical)
        historical.to_pickle(historical_path)
        validation.to_pickle(validation_cache)
        oos.to_pickle(oos_cache)
    print(json.dumps({"status": "risk_frames", "historical": len(historical), "validation": len(validation), "oos": len(oos), "historical_failures": int(historical["campaign_failure_5"].sum())}, ensure_ascii=False), flush=True)

    all_rows: list[dict] = []
    selected: list[dict] = []
    val_days = max(int((validation.event_time.max().normalize() - validation.event_time.min().normalize()).days) + 1, 1)
    oos_days = max(int((oos.event_time.max().normalize() - oos.event_time.min().normalize()).days) + 1, 1)
    for kind in ("histgb", "lgbm"):
        val_scored, oos_scored, meta = _fit_score(historical, validation, oos, kind)
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    for mode in RISK_MODES:
                        for value in _risk_values(val_scored, mode):
                            val_context = RiskContext(val_scored, gate, initial, retry, mode, value)
                            oos_context = RiskContext(oos_scored, gate, initial, retry, mode, value)
                            val_stats, _ = _simulate(val_context, val_days)
                            oos_stats, _ = _simulate(oos_context, oos_days)
                            row = {
                                "model": f"v69_{kind}_{gate}_i{initial:.2f}_r{retry:.2f}_{mode}_{value:.6g}",
                                "risk_model": kind,
                                "gate": gate,
                                "initial_threshold": initial,
                                "retry_threshold": retry,
                                "risk_mode": mode,
                                "risk_value": value,
                                **meta,
                                **{f"validation_{key}": item for key, item in val_stats.items()},
                                **{f"oos_{key}": item for key, item in oos_stats.items()},
                            }
                            all_rows.append(row)
        local = pd.DataFrame([row for row in all_rows if row["risk_model"] == kind])
        target = local[local["validation_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
        if target.empty:
            target = local
        zero = target[target["validation_failed_campaigns"].eq(0)]
        pool = zero if not zero.empty else target
        chosen = pool.sort_values(["validation_failed_campaigns", "validation_first_accuracy", "validation_initial_signals_per_day"], ascending=[True, False, False]).iloc[0]
        selected.append(chosen.to_dict())
        print(json.dumps({"status": "risk_selected", "risk_model": kind, "validation_failures": int(chosen["validation_failed_campaigns"]), "oos_failures": int(chosen["oos_failed_campaigns"]), "oos_initial_per_day": float(chosen["oos_initial_signals_per_day"])}, ensure_ascii=False), flush=True)

    frontier = pd.DataFrame(all_rows)
    selected_frame = pd.DataFrame(selected)
    keys = {(row["model"],) for row in selected}
    frontier["selected_on_validation"] = frontier["model"].map(lambda value: int((value,) in keys))
    frontier = frontier.sort_values(["selected_on_validation", "oos_failed_campaigns", "oos_initial_signals_per_day"], ascending=[False, True, False])
    frontier.to_csv(RESULTS_DIR / "sequential_10m_campaign_risk_feasibility_v69.csv", index=False, encoding="utf-8-sig")
    selected_frame.to_csv(RESULTS_DIR / "sequential_10m_campaign_risk_selected_v69.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V69 战役级五笔全错风险模型",
        "",
        "风险标签是当前候选按精确5笔状态机是否全错；风险模型只使用历史walk-forward预测与信号时刻可见特征。",
        "",
        selected_frame.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V69.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "horizon_minutes": HORIZON,
        "single_order_per_10m_slot": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selection_set": "validation only",
        "risk_models": ["histgb", "lgbm"],
        "selected": selected,
    }
    (RESULTS_DIR / "run_metadata_v69.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected": selected, "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
