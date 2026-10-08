#!/usr/bin/env python3
"""V29: causal Markov-state filter for five-window all-wrong risk."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import feasibility_v6 as v6  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v29"
PRIMARY_MODEL = "lgbm_group"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
P_FLOORS = (0.50, 0.55, 0.60)
STATE_LENGTH = 3


def add_forward_targets(events: pd.DataFrame) -> pd.DataFrame:
    output = events.copy()
    output["target_end"] = output["event_time"] + pd.to_timedelta(
        output["horizon_minutes"] * MAX_ATTEMPTS, unit="m"
    )
    output["all_up_5"] = np.nan
    output["all_down_5"] = np.nan
    output["state_key"] = "NA"
    for _, frame in output.groupby(["symbol", "horizon_minutes"], sort=False):
        frame = frame.sort_values("event_time")
        indices = frame.index.to_list()
        labels = frame["label"].astype(int).to_numpy()
        for position, index in enumerate(indices):
            previous = labels[max(0, position - STATE_LENGTH) : position]
            if len(previous) == STATE_LENGTH:
                output.loc[index, "state_key"] = "".join(str(int(value)) for value in previous)
            if position + MAX_ATTEMPTS <= len(labels):
                window = labels[position : position + MAX_ATTEMPTS]
                output.loc[index, "all_up_5"] = int(np.all(window == 1))
                output.loc[index, "all_down_5"] = int(np.all(window == 0))
    return output


def build_state_tables(events: pd.DataFrame, cutoff: pd.Timestamp):
    train = events[
        events["event_time"].lt(cutoff)
        & events["target_end"].le(cutoff)
        & events["all_up_5"].notna()
    ].copy()
    tables = {}
    for key, group in train.groupby(["symbol", "horizon_minutes"], sort=True):
        global_up = float(group["all_up_5"].mean())
        global_down = float(group["all_down_5"].mean())
        grouped = group.groupby("state_key", sort=False).agg(
            n=("state_key", "size"),
            up=("all_up_5", "sum"),
            down=("all_down_5", "sum"),
        )
        tables[key] = {"global_up": global_up, "global_down": global_down, "states": grouped}
    return tables, int(len(train))


def score_state_risk(frame: pd.DataFrame, tables) -> pd.DataFrame:
    output = frame.copy()
    risks = []
    for _, row in output.iterrows():
        key = (row["symbol"], int(row["horizon_minutes"]))
        table = tables.get(key)
        if table is None:
            risks.append(0.5)
            continue
        state = table["states"].loc[row["state_key"]] if row["state_key"] in table["states"].index else None
        if state is None or int(state["n"]) < 20:
            # Back off to the group-level empirical run rate.
            up_rate = table["global_up"]
            down_rate = table["global_down"]
        else:
            n = float(state["n"])
            up_rate = (float(state["up"]) + 4.0 * table["global_up"]) / (n + 4.0)
            down_rate = (float(state["down"]) + 4.0 * table["global_down"]) / (n + 4.0)
        direction = int(row["predicted_label"])
        risks.append(down_rate if direction == 1 else up_rate)
    output["risk_fail_prob"] = risks
    return output


def risk_threshold_candidates(group: pd.DataFrame):
    values = group["risk_fail_prob"].dropna().to_numpy(dtype=float)
    return sorted(set([-np.inf, 0.005, 0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05, 0.075, 0.1, 0.15, 0.2, np.inf, *[float(np.quantile(values, q)) for q in np.linspace(0, 1, 21)]])) if values.size else [-np.inf, np.inf]


def make_options(frame: pd.DataFrame, all_events: pd.DataFrame, p_floor: float):
    recovery = v3.make_recovery_rows_limit(frame, all_events)
    options = {}
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=True):
        group_recovery = recovery[
            recovery["symbol"].eq(key[0]) & recovery["horizon_minutes"].eq(key[1])
        ]
        rows = []
        for threshold in risk_threshold_candidates(group):
            selected = group[
                group["p_correct"].ge(p_floor) & group["risk_fail_prob"].le(threshold)
            ]
            complete = group_recovery[
                group_recovery["event_time"].isin(selected["event_time"])
                & group_recovery["recovery_window_complete"].eq(1)
            ]
            failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
            first_pnl = float(
                np.where(
                    selected["predicted_label"].astype(int).eq(selected["label"].astype(int)),
                    selected["horizon_minutes"].map(base.ODDS), -1.0,
                ).sum()
            ) if not selected.empty else 0.0
            rows.append({
                "threshold": float(threshold), "signals": int(len(selected)), "pnl": first_pnl,
                "complete_campaigns": int(len(complete)),
                "loss_rate": failures / len(complete) if len(complete) else np.nan,
            })
        options[key] = rows
    return options


def apply_policy(frame, policy, p_floor):
    pieces = []
    for key, group in frame.groupby(["symbol", "horizon_minutes"], sort=False):
        pieces.append(group[group["p_correct"].ge(p_floor) & group["risk_fail_prob"].le(policy.get(key, -np.inf))])
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol", "horizon_minutes"]
    ) if pieces else frame.iloc[0:0].copy()


def policy_stats(frame, all_events, days):
    recovery = v3.make_recovery_rows_limit(frame, all_events)
    complete = recovery[recovery["recovery_window_complete"].eq(1)]
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    first = v3.v2.first_stats(frame, days)
    return {
        "signals": int(len(frame)), "signals_per_day": len(frame) / max(days, 1),
        "first_accuracy": float(first["accuracy"]), "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures, "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
    }


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = add_forward_targets(v21.build_dataset_v21())
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    validation = v21.predict_window(events, split, PRIMARY_MODEL, train_cutoff=split.train_end, eval_start=split.train_end, eval_end=split.validation_end)
    oos = v21.predict_window(events, split, PRIMARY_MODEL, train_cutoff=split.validation_end, eval_start=split.validation_end, eval_end=None)
    validation, oos = v3.v2.add_buckets(validation, oos)
    # v21.predict_window copies the event rows, so state_key/forward targets
    # are already present.  Do not merge them a second time (which would
    # create pandas _x/_y columns).
    validation_tables, validation_train_rows = build_state_tables(events, split.train_end)
    oos_tables, oos_train_rows = build_state_tables(events, split.validation_end)
    validation = score_state_risk(validation, validation_tables)
    oos = score_state_risk(oos, oos_tables)
    rows, policies = [], {}
    for p_floor in P_FLOORS:
        options = make_options(validation, validation, p_floor)
        target_count = int(np.ceil(TARGET_PER_DAY * validation_days))
        count, failures, _, min_policy = v6.combine_min_failures(options, target_count)
        zero_count, _, zero_policy = v6.max_zero_failure_policy(options)
        min_oos = apply_policy(oos, min_policy, p_floor)
        min_val = apply_policy(validation, min_policy, p_floor)
        val_stats = policy_stats(min_val, validation, validation_days)
        oos_stats = policy_stats(min_oos, oos, oos_days)
        zero_oos = apply_policy(oos, zero_policy, p_floor) if zero_policy else oos.iloc[0:0]
        zero_stats = policy_stats(zero_oos, oos, oos_days)
        row = {
            "model": "v29_lgbm_group_markov",
            "p_floor": p_floor,
            "validation_min_failure_signals_per_day": count / max(validation_days, 1),
            "validation_min_failures_at_40_per_day": failures,
            "validation_max_zero_failure_signals_per_day": zero_count / max(validation_days, 1),
            "validation_zero_reaches_40_per_day": zero_count >= target_count,
            "holdout_validation_recovery_accuracy": val_stats["recovery_accuracy"],
            "oos_min_policy_signals_per_day": oos_stats["signals_per_day"],
            "oos_min_policy_failures": oos_stats["failed_campaigns"],
            "oos_min_policy_recovery_accuracy": oos_stats["recovery_accuracy"],
            "oos_zero_policy_signals_per_day": zero_stats["signals_per_day"],
            "oos_zero_policy_failures": zero_stats["failed_campaigns"],
            "validation_state_train_rows": validation_train_rows,
            "oos_state_train_rows": oos_train_rows,
        }
        rows.append(row)
        policies[str(p_floor)] = {
            "risk_thresholds": {f"{s}_{h}": float(t) for (s, h), t in min_policy.items()},
            "zero_risk_thresholds": {f"{s}_{h}": float(t) for (s, h), t in zero_policy.items()},
        }
        print(json.dumps(row, ensure_ascii=False, default=str), flush=True)
    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "markov_state_feasibility_v29.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v29.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (RESULTS_DIR / "REPORT_V29.md").write_text(
        "\n".join([
            "# 过去方向状态贝叶斯过滤 V29", "",
            "根据过去3个已结算同周期方向估计未来五笔全涨/全跌概率，所有状态表只用截止信号时刻已完成的窗口；阈值只在validation选择。严格初始1次+最多4次补仓，共5次总尝试。", "",
            comparison.to_markdown(index=False, floatfmt=".4f"),
        ]) + "\n", encoding="utf-8"
    )
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
