#!/usr/bin/env python3
"""V65: chronological multi-fold audit for the strict 10m state machine.

V65 does not invent another model.  It checks whether the apparent frontier is
stable when the 37-day validation period is split into two chronological
blocks.  A policy is selected using only the first block, then audited on the
second block and on the untouched OOS block.  This prevents a one-period
zero-failure result from being presented as a robust five-attempt guarantee.

The execution contract is unchanged: one global order per 10m slot, wait for
settlement before the next order, and at most five total attempts per
campaign.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v65"
HORIZON = 10
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
INITIAL_THRESHOLDS = (0.50, 0.52, 0.54, 0.55, 0.56, 0.58, 0.60, 0.62, 0.64)
RETRY_THRESHOLDS = (0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62, 0.64)
GATES = ("none", "symbol_same_direction")
_CONTEXT_CACHE: dict[int, v58.FastContext] = {}


def _days(frame: pd.DataFrame) -> int:
    if frame.empty:
        return 1
    start = frame["event_time"].min().normalize()
    end = frame["event_time"].max().normalize()
    return max(int((end - start).days) + 1, 1)


def _load(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    return frame.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _policy_name(model: str, gate: str, initial: float, retry: float) -> str:
    return f"v65_{model}_{gate}_i{initial:.2f}_r{retry:.2f}_model"


def _simulate(frame: pd.DataFrame, model: str, gate: str, initial: float, retry: float) -> dict:
    cache_key = id(frame)
    context = _CONTEXT_CACHE.get(cache_key)
    if context is None:
        context = v58.FastContext(frame)
        _CONTEXT_CACHE[cache_key] = context
    stats, _ = v58.simulate(
        context,
        model,
        gate,
        initial,
        retry,
        "model",
        "none",
        None,
        None,
        _days(frame),
    )
    return stats


def _model_frames() -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    pred_dir = MODULE_DIR / "results_v62"
    frames: dict[str, tuple[pd.DataFrame, pd.DataFrame]] = {}
    for model in ("dyn_hist_exp14", "dyn_hist_60d14", "dyn_lgbm_exp14", "dyn_lgbm_60d14"):
        validation = _load(pred_dir / f"predictions_validation_{model}.csv")
        oos = _load(pred_dir / f"predictions_oos_{model}.csv")
        frames[model] = (validation, oos)

    # The static ensemble is a useful comparator because it had an unusually
    # low OOS failure count, but it was not selected by the validation-only
    # V62 rule.  It remains explicitly labelled as a comparator here.
    pred_dir = MODULE_DIR / "results_v57"
    static_validation = _load(pred_dir / "predictions_validation_10m_v57.csv")
    static_oos = _load(pred_dir / "predictions_oos_10m_v57.csv")
    for frame in (static_validation, static_oos):
        frame.rename(
            columns={
                "p_up__blend_all": "p_up__blend_all_static",
                "p_correct__blend_all": "p_correct__blend_all_static",
                "predicted_label__blend_all": "predicted_label__blend_all_static",
            },
            inplace=True,
        )
    frames["blend_all_static"] = (static_validation, static_oos)
    return frames


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    all_rows: list[dict] = []
    selected_rows: list[dict] = []
    for model, (validation, oos) in _model_frames().items():
        midpoint = validation["event_time"].min() + (
            validation["event_time"].max() - validation["event_time"].min()
        ) / 2
        development = validation[validation["event_time"] < midpoint].copy()
        holdout = validation[validation["event_time"] >= midpoint].copy()
        candidate_rows: list[dict] = []
        for gate in GATES:
            for initial in INITIAL_THRESHOLDS:
                for retry in RETRY_THRESHOLDS:
                    dev = _simulate(development, model, gate, initial, retry)
                    held = _simulate(holdout, model, gate, initial, retry)
                    oos_stats = _simulate(oos, model, gate, initial, retry)
                    row = {
                        "policy": _policy_name(model, gate, initial, retry),
                        "model": model,
                        "gate": gate,
                        "initial_threshold": initial,
                        "retry_threshold": retry,
                        "development_days": _days(development),
                        "holdout_days": _days(holdout),
                        "oos_days": _days(oos),
                        **{f"development_{key}": value for key, value in dev.items()},
                        **{f"holdout_{key}": value for key, value in held.items()},
                        **{f"oos_{key}": value for key, value in oos_stats.items()},
                    }
                    candidate_rows.append(row)
                    all_rows.append(row)
        candidates = pd.DataFrame(candidate_rows)
        eligible = candidates[candidates["development_initial_signals_per_day"].ge(TARGET_PER_DAY)].copy()
        if eligible.empty:
            eligible = candidates.copy()
        chosen = eligible.sort_values(
            [
                "development_failed_campaigns",
                "development_first_accuracy",
                "development_initial_signals_per_day",
                "development_recovery_stake_pnl",
            ],
            ascending=[True, False, False, False],
        ).iloc[0]
        selected_rows.append(
            {
                "selection_set": "first_half_validation_only",
                "selected_policy": chosen["policy"],
                "model": model,
                "gate": chosen["gate"],
                "initial_threshold": chosen["initial_threshold"],
                "retry_threshold": chosen["retry_threshold"],
                "development_initial_signals_per_day": chosen["development_initial_signals_per_day"],
                "development_failures": chosen["development_failed_campaigns"],
                "holdout_initial_signals_per_day": chosen["holdout_initial_signals_per_day"],
                "holdout_failures": chosen["holdout_failed_campaigns"],
                "holdout_recovery_accuracy": chosen["holdout_recovery_accuracy"],
                "oos_initial_signals_per_day": chosen["oos_initial_signals_per_day"],
                "oos_failures": chosen["oos_failed_campaigns"],
                "oos_recovery_accuracy": chosen["oos_recovery_accuracy"],
                "oos_first_accuracy": chosen["oos_first_accuracy"],
                "oos_orders_per_day": chosen["oos_orders_per_day"],
            }
        )

    frontier = pd.DataFrame(all_rows)
    selected = pd.DataFrame(selected_rows)
    frontier = frontier.sort_values(
        ["model", "development_failed_campaigns", "holdout_failed_campaigns", "oos_failed_campaigns"],
        ascending=[True, True, True, True],
    )
    frontier.to_csv(RESULTS_DIR / "sequential_10m_multifold_frontier_v65.csv", index=False, encoding="utf-8-sig")
    selected.to_csv(RESULTS_DIR / "sequential_10m_multifold_selected_v65.csv", index=False, encoding="utf-8-sig")

    report = [
        "# V65 严格10m多折验收",
        "",
        "验证期被按时间切成前半段 development 与后半段 holdout；策略只用前半段选择，后半段及 OOS 只做审计。每个区间独立重放单线程5笔状态机，边界未完成战役不计入完成战役准确率。",
        "",
        selected.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"max_total_attempts={MAX_ATTEMPTS}; max_topups={MAX_ATTEMPTS - 1}; target_initial_signals_per_day={TARGET_PER_DAY}",
    ]
    (RESULTS_DIR / "REPORT_V65.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    metadata = {
        "horizon_minutes": HORIZON,
        "single_order_per_10m_slot": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selection_set": "first half of validation only",
        "models": list(_model_frames()),
        "selected": selected.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v65.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", "selected": selected.to_dict(orient="records"), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
