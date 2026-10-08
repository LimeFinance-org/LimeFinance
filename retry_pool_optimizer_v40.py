#!/usr/bin/env python3
"""V40: broaden only the causal retry candidate pool after a loss.

The V35 rolling-start/global-5-of-6 policy has good capacity, but several
five-attempt failures keep the same direction across all attempts.  V36
tested direction rules while keeping the same strict pool, so an opposite
candidate was often unavailable.  V40 keeps the initial signal conservative
and tests broader pools only for later attempts:

* initial: global 5/6 agreement, selected on validation;
* retry: global 4/6, symbol 2/3, global 5/6, or no consensus gate;
* retry direction: model, follow/flip the previous prediction or actual.

The next candidate is selected only from predictions and the already-settled
previous outcome.  The route remains strict: one initial attempt plus at most
four topups, five total attempts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import adaptive_route_optimizer_v32 as v32  # noqa: E402
import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v40"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
INITIAL_MODE = "global_5of6"
INITIAL_THRESHOLDS = (0.58, 0.59, 0.60, 0.61)
RETRY_MODES = ("global_5of6", "global_4of6", "symbol_2of3", "none")
RETRY_THRESHOLDS = (0.50, 0.54, 0.56, 0.58, 0.60, 0.62)
RULES = (
    "model",
    "follow_prev_prediction",
    "flip_prev_prediction",
    "follow_prev_actual",
    "flip_prev_actual",
    "alternate_from_first",
)


def select_pool(frame: pd.DataFrame, mode: str, threshold: float) -> tuple[pd.DataFrame, pd.DataFrame]:
    eligible = v34.apply_mode(frame, mode)
    candidates = eligible[eligible["p_correct"].ge(threshold)].copy()
    if candidates.empty:
        return candidates, candidates
    candidates = candidates.sort_values(
        ["event_time", "p_correct", "horizon_minutes", "symbol"],
        ascending=[True, False, False, True],
    ).reset_index(drop=True)
    initials = candidates.groupby("event_time", sort=False, group_keys=False).head(1)
    return initials.reset_index(drop=True), candidates


def evaluate(
    frame: pd.DataFrame,
    initial_threshold: float,
    retry_mode: str,
    retry_threshold: float,
    rule: str,
    days: int,
) -> tuple[dict, pd.DataFrame]:
    initials, _ = select_pool(frame, INITIAL_MODE, initial_threshold)
    _, retry_candidates = select_pool(frame, retry_mode, retry_threshold)
    routes = v32.make_routes(initials, retry_candidates, rule)
    stats = {
        "initial_threshold": float(initial_threshold),
        "retry_mode": retry_mode,
        "retry_threshold": float(retry_threshold),
        "route_rule": rule,
        **v32.route_stats(routes, days),
    }
    return stats, routes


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
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "fit", "model": "v35_lgbm_pooled_rolling_start"}), flush=True)
    validation = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos = v35.predict_window(events, features, split.validation_end, split.validation_end, None)

    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for initial_threshold in INITIAL_THRESHOLDS:
        for retry_mode in RETRY_MODES:
            for retry_threshold in RETRY_THRESHOLDS:
                for rule in RULES:
                    val_stats, _ = evaluate(
                        validation,
                        initial_threshold,
                        retry_mode,
                        retry_threshold,
                        rule,
                        validation_days,
                    )
                    oos_stats, oos_routes = evaluate(
                        oos,
                        initial_threshold,
                        retry_mode,
                        retry_threshold,
                        rule,
                        oos_days,
                    )
                    name = (
                        f"v40_init{initial_threshold:.2f}_{retry_mode}_p{retry_threshold:.2f}_{rule}"
                    )
                    row = {
                        "model": name,
                        "initial_mode": INITIAL_MODE,
                        "initial_threshold": initial_threshold,
                        "retry_mode": retry_mode,
                        "retry_threshold": retry_threshold,
                        "route_rule": rule,
                        "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
                        "validation_selected_signals_per_day": val_stats["signals_per_day"],
                        "validation_failures": val_stats["failed_campaigns"],
                        "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                        "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
                        "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
                        "oos_selected_signals_per_day": oos_stats["signals_per_day"],
                        "oos_failures": oos_stats["failed_campaigns"],
                        "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                        "oos_first_accuracy": oos_stats["first_accuracy"],
                        "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
                    }
                    rows.append(row)
                    policies[name] = {
                        "initial_mode": INITIAL_MODE,
                        "initial_threshold": initial_threshold,
                        "retry_mode": retry_mode,
                        "retry_threshold": retry_threshold,
                        "route_rule": rule,
                        "selection_set": "validation only",
                        "max_total_attempts": MAX_ATTEMPTS,
                        "max_topups": MAX_ATTEMPTS - 1,
                        "validation": val_stats,
                        "oos": oos_stats,
                    }

    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos_routes = evaluate(
        oos,
        float(chosen["initial_threshold"]),
        str(chosen["retry_mode"]),
        float(chosen["retry_threshold"]),
        str(chosen["route_rule"]),
        oos_days,
    )
    selected_oos_routes.insert(0, "policy", chosen_name)
    selected_oos_routes.to_csv(RESULTS_DIR / "signal_audit_selected_v40.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_complete_campaigns_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "retry_pool_feasibility_v40.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v40.json").write_text(
        json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v40.json").write_text(
        json.dumps(
            {
                "rolling_start_every_minutes": 10,
                "initial_mode": INITIAL_MODE,
                "initial_thresholds": list(INITIAL_THRESHOLDS),
                "retry_modes": list(RETRY_MODES),
                "retry_thresholds": list(RETRY_THRESHOLDS),
                "rules": list(RULES),
                "max_total_attempts": MAX_ATTEMPTS,
                "max_topups": MAX_ATTEMPTS - 1,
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
        "# 严格首笔 + 扩大补仓候选池 V40",
        "",
        "首笔信号使用全局5/6一致性；只有上一笔结算为错误后，下一笔才允许使用更宽的全局4/6、单币种2/3或无门控候选池。规则和阈值只在validation选择并冻结。",
        "",
        "总尝试严格为初始1次+最多4次补仓，共5次；OOS逐信号审计保存在signal_audit_selected_v40.csv。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "如果OOS仍存在全错周期，不能将该策略解释为五笔100%保证。",
    ]
    (RESULTS_DIR / "REPORT_V40.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": chosen_name,
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_selected_signals_per_day": float(chosen["oos_selected_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
