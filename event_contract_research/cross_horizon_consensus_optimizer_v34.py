#!/usr/bin/env python3
"""V34: require agreement across the 10m/30m/60m contract horizons.

The strongest V32 route still allowed the six candidates at a timestamp to
disagree completely.  V34 gates candidates using only model predictions that
are available at the same timestamp: the BTC/ETH symbol vote, the global
six-candidate vote, or both.  Thresholds and the retry rule are selected on
validation and frozen before OOS.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import micro_cross_optimizer_v31 as v31  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v34"
MODEL_NAME = "lgbm_pooled"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64, 0.66, 0.68, 0.70)
RULES = ["model", "flip_prev_prediction"]
MODES = [
    "none",
    "symbol_2of3",
    "symbol_3of3",
    "global_4of6",
    "global_5of6",
    "global_6of6",
    "symbol_and_global_2of3",
]


def add_votes(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    symbol_group = output.groupby(["event_time", "symbol"], sort=False)["predicted_label"]
    symbol_count = symbol_group.transform("size").astype(int)
    symbol_up = symbol_group.transform("sum").astype(int)
    output["symbol_n"] = symbol_count
    output["symbol_up"] = symbol_up
    output["symbol_agreement"] = np.maximum(symbol_up, symbol_count - symbol_up) / symbol_count
    output["symbol_consensus"] = (symbol_up >= (symbol_count / 2.0)).astype(int)

    global_group = output.groupby("event_time", sort=False)["predicted_label"]
    global_count = global_group.transform("size").astype(int)
    global_up = global_group.transform("sum").astype(int)
    output["global_n"] = global_count
    output["global_up"] = global_up
    output["global_agreement"] = np.maximum(global_up, global_count - global_up) / global_count
    output["global_consensus"] = (global_up >= (global_count / 2.0)).astype(int)
    return output


def apply_mode(frame: pd.DataFrame, mode: str) -> pd.DataFrame:
    frame = add_votes(frame)
    if mode == "none":
        eligible = pd.Series(True, index=frame.index)
    elif mode == "symbol_2of3":
        eligible = (
            frame["symbol_n"].eq(3)
            & frame["symbol_agreement"].ge(2.0 / 3.0)
            & frame["predicted_label"].eq(frame["symbol_consensus"])
        )
    elif mode == "symbol_3of3":
        eligible = (
            frame["symbol_n"].eq(3)
            & frame["symbol_agreement"].eq(1.0)
            & frame["predicted_label"].eq(frame["symbol_consensus"])
        )
    elif mode.startswith("global_"):
        required = int(mode.split("_")[1].replace("of6", ""))
        eligible = (
            frame["global_n"].eq(6)
            & frame["global_agreement"].ge(required / 6.0)
            & frame["predicted_label"].eq(frame["global_consensus"])
        )
    elif mode == "symbol_and_global_2of3":
        eligible = (
            frame["symbol_n"].eq(3)
            & frame["symbol_agreement"].ge(2.0 / 3.0)
            & frame["predicted_label"].eq(frame["symbol_consensus"])
            & frame["global_n"].eq(6)
            & frame["global_agreement"].ge(4.0 / 6.0)
            & frame["predicted_label"].eq(frame["global_consensus"])
        )
    else:
        raise ValueError(mode)
    return frame[eligible].copy()


def select_candidates(frame: pd.DataFrame, threshold: float, mode: str):
    eligible = apply_mode(frame, mode)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def evaluate_threshold(frame: pd.DataFrame, threshold: float, mode: str, rule: str, days: int):
    initials, candidates = select_candidates(frame, threshold, mode)
    routes = v32.make_routes(initials, candidates, rule)
    return {"threshold": threshold, **v32.route_stats(routes, days)}, routes


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["complete_campaigns_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["complete_campaigns_per_day", "failed_campaigns", "recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["failed_campaigns"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["failed_campaigns", "complete_campaigns_per_day", "recovery_accuracy", "recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v31.build_dataset_v31()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "fit", "model": MODEL_NAME}), flush=True)
    validation = v31.predict_window(
        events, features, MODEL_NAME, split.train_end, split.train_end, split.validation_end
    )
    oos = v31.predict_window(
        events, features, MODEL_NAME, split.validation_end, split.validation_end, None
    )
    rows = []
    policies = {}
    for mode in MODES:
        for rule in RULES:
            frontier = pd.DataFrame(
                [
                    {
                        "mode": mode,
                        "rule": rule,
                        **evaluate_threshold(validation, threshold, mode, rule, validation_days)[0],
                    }
                    for threshold in THRESHOLDS
                ]
            )
            chosen = choose(frontier)
            threshold = float(chosen["threshold"])
            val_stats, _ = evaluate_threshold(validation, threshold, mode, rule, validation_days)
            oos_stats, oos_routes = evaluate_threshold(oos, threshold, mode, rule, oos_days)
            name = f"v34_{MODEL_NAME}_{mode}_{rule}"
            row = {
                "model": name,
                "feature_count": len(features),
                "mode": mode,
                "route_rule": rule,
                "threshold": threshold,
                "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                "validation_selected_signals_per_day": val_stats["signals_per_day"],
                "validation_failures": val_stats["failed_campaigns"],
                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                "oos_failures": oos_stats["failed_campaigns"],
                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_first_accuracy": oos_stats["first_accuracy"],
                "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
            }
            rows.append(row)
            policies[name] = {
                "mode": mode,
                "route_rule": rule,
                "threshold": threshold,
                "selection_set": "validation only",
                "max_total_attempts": MAX_ATTEMPTS,
                "validation": val_stats,
                "oos": oos_stats,
            }
            oos_routes.insert(0, "policy", name)
            oos_routes.to_csv(
                RESULTS_DIR / f"signal_audit_{MODEL_NAME}_{mode}_{rule}_v34.csv",
                index=False,
                encoding="utf-8-sig",
            )
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows).sort_values(
        ["oos_failures", "oos_complete_campaigns_per_day", "oos_recovery_accuracy"],
        ascending=[True, False, False],
    )
    comparison.to_csv(RESULTS_DIR / "cross_horizon_consensus_feasibility_v34.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v34.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v34.json").write_text(
        json.dumps(
            {
                "model": MODEL_NAME,
                "feature_count": len(features),
                "thresholds": list(THRESHOLDS),
                "modes": MODES,
                "rules": RULES,
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
                "selection_set": "validation only",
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
        "# 跨周期一致性门控五次路由 V34",
        "",
        "在同一时间点只使用当前可见的10m/30m/60m模型方向做一致性门控；不读取未来标签。测试BTC/ETH单币种2/3或3/3一致、全局4/6至6/6一致，以及门控后结算方向反向路由。",
        "",
        "阈值和路由只在validation选择并冻结；严格总尝试为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "逐信号OOS路由审计保存在signal_audit_*_v34.csv。",
    ]
    (RESULTS_DIR / "REPORT_V34.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
