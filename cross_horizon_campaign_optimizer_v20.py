#!/usr/bin/env python3
"""V20: route retries across BTC/ETH and 10m/30m/60m contracts."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import intrabar_multires_optimizer_v17 as v17  # noqa: E402
import optimize_v3 as v3  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v20"
MODELS = ["histgb_pooled", "histgb_group", "lgbm_pooled", "lgbm_group"]
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0
THRESHOLDS = tuple(np.round(np.arange(0.500, 0.751, 0.005), 3))


def select_initial(frame: pd.DataFrame, threshold: float, max_per_timestamp: int | None) -> pd.DataFrame:
    selected = frame[frame["p_correct"] >= threshold].copy()
    if max_per_timestamp is not None and not selected.empty:
        selected = selected.sort_values(
            ["event_time", "p_correct", "horizon_minutes", "symbol"],
            ascending=[True, False, False, True],
        ).groupby("event_time", sort=False, group_keys=False).head(max_per_timestamp)
    return selected.sort_values(["event_time", "symbol", "horizon_minutes"])


def build_time_index(all_events: pd.DataFrame):
    grouped = {
        timestamp: frame.sort_values(["p_correct", "horizon_minutes", "symbol"], ascending=[False, False, True]).reset_index(drop=True)
        for timestamp, frame in all_events.groupby("event_time", sort=True)
    }
    times = pd.DatetimeIndex(sorted(grouped))
    return times, grouped


def campaign_rows(signals: pd.DataFrame, all_events: pd.DataFrame) -> pd.DataFrame:
    times, by_time = build_time_index(all_events)
    rows = []
    for _, signal in signals.sort_values("event_time").iterrows():
        current_time = signal["event_time"]
        success = False
        first_correct = False
        attempts_used = 0
        complete = True
        pnl = 0.0
        path = []
        for attempt in range(MAX_ATTEMPTS):
            if attempt == 0:
                current = signal
            else:
                position = int(times.searchsorted(current_time, side="left"))
                if position >= len(times):
                    complete = False
                    break
                actual_time = times[position]
                current = by_time[actual_time].iloc[0]
            direction = int(current["predicted_label"])
            actual = int(current["label"])
            horizon = int(current["horizon_minutes"])
            odds = float(base.ODDS[horizon])
            path.append(
                f"{current['symbol']}_{horizon}_{current['event_time'].isoformat()}_"
                f"{'UP' if direction else 'DOWN'}"
            )
            attempts_used = attempt + 1
            correct = direction == actual
            pnl += odds if correct else -1.0
            if correct:
                first_correct = attempt == 0
                success = True
                break
            current_time = current["event_time"] + pd.Timedelta(minutes=horizon)
        rows.append(
            {
                "event_time": signal["event_time"],
                "symbol": signal["symbol"],
                "horizon_minutes": int(signal["horizon_minutes"]),
                "recovery_window_complete": int(complete),
                "campaign_success_within_5_total_attempts": int(success) if complete else np.nan,
                "campaign_loss_after_5_total_attempts": int(not success) if complete else np.nan,
                "first_correct": int(first_correct),
                "attempts_used": attempts_used,
                "topups_used": attempts_used - 1,
                "campaign_path": ">".join(path),
                "equal_stake_campaign_pnl": pnl if complete else np.nan,
                "recovery_stake_campaign_pnl": (
                    1.0 if success else -v3.max_exposure(float(base.ODDS[int(signal["horizon_minutes"])]), MAX_ATTEMPTS)
                ),
            }
        )
    return pd.DataFrame(rows)


def stats(selected: pd.DataFrame, all_events: pd.DataFrame, days: int) -> dict:
    recovery = campaign_rows(selected, all_events)
    if recovery.empty:
        return {
            "selected_signals": int(len(selected)), "signals_per_day": len(selected) / max(days, 1),
            "first_accuracy": np.nan, "first_pnl": 0.0, "complete_campaigns": 0,
            "failed_campaigns": 0, "recovery_accuracy": np.nan, "recovery_stake_pnl": 0.0,
        }
    complete = recovery[recovery["recovery_window_complete"].eq(1)]
    first = v3.v2.first_stats(selected, days)
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum()) if not complete.empty else 0
    return {
        "selected_signals": int(len(selected)),
        "signals_per_day": len(selected) / max(days, 1),
        "first_accuracy": first["accuracy"],
        "first_pnl": first["pnl"],
        "complete_campaigns": int(len(complete)),
        "failed_campaigns": failures,
        "recovery_accuracy": 1.0 - failures / max(len(complete), 1),
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()) if not complete.empty else 0.0,
    }


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events = v17.build_dataset_v17()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    rows = []
    policies = {}
    for model_name in MODELS:
        print(json.dumps({"status": "fit", "model": model_name}, ensure_ascii=False), flush=True)
        validation = v17.predict_window(
            events, split, model_name, train_cutoff=split.train_end,
            eval_start=split.train_end, eval_end=split.validation_end,
        )
        oos = v17.predict_window(
            events, split, model_name, train_cutoff=split.validation_end,
            eval_start=split.validation_end, eval_end=None,
        )
        validation, oos = v3.v2.add_buckets(validation, oos)
        for name, max_per_timestamp in [("all", None), ("top1", 1), ("top2", 2)]:
            candidate_rows = []
            for threshold in THRESHOLDS:
                selected = select_initial(validation, threshold, max_per_timestamp)
                candidate_rows.append({"threshold": threshold, **stats(selected, validation, validation_days)})
            candidate_frame = pd.DataFrame(candidate_rows)
            feasible = candidate_frame[candidate_frame["signals_per_day"] >= TARGET_PER_DAY]
            if feasible.empty:
                chosen = candidate_frame.iloc[0]
            else:
                zero = feasible[feasible["failed_campaigns"].eq(0)]
                pool = zero if not zero.empty else feasible
                chosen = pool.sort_values(
                    ["failed_campaigns", "recovery_accuracy", "first_pnl", "selected_signals"],
                    ascending=[True, False, False, False],
                ).iloc[0]
            threshold = float(chosen["threshold"])
            selected_val = select_initial(validation, threshold, max_per_timestamp)
            selected_oos = select_initial(oos, threshold, max_per_timestamp)
            val_stats = stats(selected_val, validation, validation_days)
            oos_stats = stats(selected_oos, oos, oos_days)
            variant = f"{model_name}_{name}"
            row = {
                "variant": variant,
                "max_per_timestamp": max_per_timestamp if max_per_timestamp is not None else 0,
                "chosen_threshold": threshold,
                "validation_signals_per_day": val_stats["signals_per_day"],
                "validation_failed_campaigns": val_stats["failed_campaigns"],
                "validation_recovery_accuracy": val_stats["recovery_accuracy"],
                "oos_signals_per_day": oos_stats["signals_per_day"],
                "oos_failed_campaigns": oos_stats["failed_campaigns"],
                "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
                "oos_first_accuracy": oos_stats["first_accuracy"],
                "oos_first_pnl": oos_stats["first_pnl"],
            }
            rows.append(row)
            policies[variant] = {"threshold": threshold, "max_per_timestamp": max_per_timestamp}
            print(json.dumps(row, ensure_ascii=False, default=str), flush=True)

    comparison = pd.DataFrame(rows)
    comparison.to_csv(RESULTS_DIR / "cross_horizon_campaign_feasibility_v20.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v20.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    metadata = {
        "models": MODELS,
        "max_attempts": MAX_ATTEMPTS,
        "routing": "after a miss, choose the highest-p_correct candidate at the earliest available event timestamp across all six groups",
        "selection_set": "validation only",
        "comparison": comparison.to_dict(orient="records"),
    }
    (RESULTS_DIR / "run_metadata_v20.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 跨币种/周期动态补仓 V20",
        "",
        "初始信号后，若上一笔错误，下一次在最早可用时间点从BTCUSDT/ETHUSDT的10m/30m/60m候选中选择p_correct最高者；最多5笔总尝试，所有候选均只使用当时可见信号。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V20.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "results_dir": str(RESULTS_DIR)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
