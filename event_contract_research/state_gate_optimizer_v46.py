#!/usr/bin/env python3
"""V46: causal state gates layered on the V35 five-attempt route.

The gate only uses first-attempt outcomes whose settlement time is already
past.  It is therefore executable in real time: after a recent miss, the
system may pause a small number of new initial signals.  The base model,
global 5/6 gate, retry route and five-attempt limit stay fixed.  Window and
condition selection is validation-only.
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

import cross_horizon_consensus_optimizer_v34 as v34  # noqa: E402
import optimize_v3 as v3  # noqa: E402
import rolling_start_optimizer_v35 as v35  # noqa: E402
import retry_pool_optimizer_v40 as v40  # noqa: E402


base = v3.base
RESULTS_DIR = MODULE_DIR / "results_v46"
BASE_MODE = "global_5of6"
BASE_THRESHOLD = 0.60
BASE_RULE = "model"
MAX_ATTEMPTS = 5
TARGET_PER_DAY = 40.0


def _settlement_time(route: dict) -> pd.Timestamp:
    """Return the time when the last route slot is settled."""
    timestamp = pd.Timestamp(route["event_time"])
    horizons = [int(value) for value in str(route["route_horizons"]).split(";")]
    for horizon in horizons:
        timestamp = timestamp + pd.Timedelta(minutes=horizon)
    return timestamp


def _history_rows(history: list[dict], now: pd.Timestamp, window_minutes: int) -> list[dict]:
    cutoff = now - pd.Timedelta(minutes=window_minutes)
    return [row for row in history if row["settled_at"] > cutoff]


def should_block(route: dict, history: list[dict], rule: str, window_minutes: int, min_count: int = 1) -> bool:
    """Evaluate a state rule using only accepted, already-settled signals."""
    if rule == "none":
        return False
    now = pd.Timestamp(route["event_time"])
    recent = _history_rows(history, now, window_minutes)
    misses = [row for row in recent if row["first_correct"] == 0]
    if not misses:
        return False
    if rule == "any_miss":
        return True
    if rule == "miss_count":
        return len(misses) >= min_count
    if rule == "same_symbol_miss":
        return sum(row["symbol"] == route["symbol"] for row in misses) >= min_count
    if rule == "same_horizon_miss":
        return sum(row["horizon_minutes"] == int(route["horizon_minutes"]) for row in misses) >= min_count
    if rule == "same_direction_miss":
        return sum(row["direction"] == route["direction"] for row in misses) >= min_count
    if rule == "same_symbol_direction_miss":
        return sum(
            row["symbol"] == route["symbol"] and row["direction"] == route["direction"]
            for row in misses
        ) >= min_count
    if rule == "recent_rate":
        return len(misses) >= min_count and len(misses) / max(len(recent), 1) >= 0.60
    if rule == "recent_rate_strict":
        return len(misses) >= min_count and len(misses) / max(len(recent), 1) >= 0.75
    raise ValueError(rule)


def apply_state_gate(routes: pd.DataFrame, rule: str, window_minutes: int, min_count: int = 1) -> pd.DataFrame:
    """Sequentially accept/skip initial routes and preserve full route audits."""
    if routes.empty or rule == "none":
        return routes.copy()
    ordered = routes.sort_values("event_time").reset_index(drop=True)
    pending: list[dict] = []
    history: list[dict] = []
    accepted: list[dict] = []
    for _, route_row in ordered.iterrows():
        route = route_row.to_dict()
        now = pd.Timestamp(route["event_time"])
        still_pending: list[dict] = []
        for item in pending:
            if item["settled_at"] <= now:
                history.append(item)
            else:
                still_pending.append(item)
        pending = still_pending
        if should_block(route, history, rule, window_minutes, min_count):
            continue
        accepted.append(route)
        pending.append(
            {
                "settled_at": now + pd.Timedelta(minutes=int(route["horizon_minutes"])),
                "first_correct": int(route["first_correct"]),
                "symbol": str(route["symbol"]),
                "horizon_minutes": int(route["horizon_minutes"]),
                "direction": str(route["direction"]),
            }
        )
    return pd.DataFrame(accepted, columns=routes.columns)


def stats(routes: pd.DataFrame, days: int) -> dict:
    if routes.empty:
        return {
            "selected_signals": 0,
            "signals_per_day": 0.0,
            "complete_campaigns": 0,
            "complete_campaigns_per_day": 0.0,
            "failed_campaigns": 0,
            "recovery_accuracy": np.nan,
            "first_accuracy": np.nan,
            "recovery_stake_pnl": 0.0,
        }
    complete = routes[routes["route_complete"].eq(1)]
    failures = int(complete["campaign_loss_after_5_total_attempts"].sum())
    return {
        "selected_signals": int(len(routes)),
        "signals_per_day": float(len(routes) / max(days, 1)),
        "complete_campaigns": int(len(complete)),
        "complete_campaigns_per_day": float(len(complete) / max(days, 1)),
        "failed_campaigns": failures,
        "recovery_accuracy": float(1.0 - failures / max(len(complete), 1)),
        "first_accuracy": float(complete["first_correct"].mean()) if len(complete) else np.nan,
        "recovery_stake_pnl": float(complete["recovery_stake_campaign_pnl"].sum()),
    }


def route_frame(frame: pd.DataFrame) -> pd.DataFrame:
    context = v40.build_context(frame, BASE_MODE, BASE_THRESHOLD)
    _, routes = v40.evaluate_contexts(context, context, BASE_RULE, 1, with_routes=True)
    return pd.DataFrame(routes)


def policy_grid() -> list[tuple[str, int, int]]:
    policies: list[tuple[str, int, int]] = [("none", 0, 0)]
    windows = (10, 20, 30, 40, 60, 90, 120, 180, 240, 360)
    for window in windows:
        policies.append(("any_miss", window, 1))
        for count in (2, 3):
            policies.append(("miss_count", window, count))
        for rule in ("same_symbol_miss", "same_horizon_miss", "same_direction_miss", "same_symbol_direction_miss"):
            policies.append((rule, window, 1))
        for rule in ("recent_rate", "recent_rate_strict"):
            for count in (2, 3, 4):
                policies.append((rule, window, count))
    return policies


def choose(frontier: pd.DataFrame) -> pd.Series:
    target = frontier[frontier["validation_signals_per_day"].ge(TARGET_PER_DAY)].copy()
    if target.empty:
        return frontier.sort_values(
            ["validation_signals_per_day", "validation_failures", "validation_recovery_accuracy"],
            ascending=[False, True, False],
        ).iloc[0]
    zero = target[target["validation_failures"].eq(0)]
    pool = zero if not zero.empty else target
    return pool.sort_values(
        ["validation_failures", "validation_signals_per_day", "validation_recovery_accuracy", "validation_recovery_stake_pnl"],
        ascending=[True, False, False, False],
    ).iloc[0]


def evaluate_policy(routes: pd.DataFrame, rule: str, window: int, min_count: int, days: int) -> tuple[dict, pd.DataFrame]:
    selected = apply_state_gate(routes, rule, window, min_count)
    return stats(selected, days), selected


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    events, features = v35.build_dataset()
    split = base.make_split(events)
    validation_days = (split.validation_end.normalize() - split.train_end.normalize()).days + 1
    oos_days = (events["event_time"].max().normalize() - split.validation_end.normalize()).days + 1
    print(json.dumps({"status": "predict", "model": "v35_base_route"}), flush=True)
    validation_frame = v35.predict_window(events, features, split.train_end, split.train_end, split.validation_end)
    oos_frame = v35.predict_window(events, features, split.validation_end, split.validation_end, None)
    validation_routes = route_frame(validation_frame)
    oos_routes = route_frame(oos_frame)
    rows: list[dict] = []
    policies: dict[str, dict] = {}
    for rule, window, min_count in policy_grid():
        val_stats, _ = evaluate_policy(validation_routes, rule, window, min_count, validation_days)
        oos_stats, _ = evaluate_policy(oos_routes, rule, window, min_count, oos_days)
        name = f"v46_{rule}_{window}m_k{min_count}"
        row = {
            "model": name,
            "state_rule": rule,
            "window_minutes": window,
            "min_count": min_count,
            "validation_signals_per_day": val_stats["signals_per_day"],
            "validation_complete_campaigns_per_day": val_stats["complete_campaigns_per_day"],
            "validation_failures": val_stats["failed_campaigns"],
            "validation_recovery_accuracy": val_stats["recovery_accuracy"],
            "validation_recovery_stake_pnl": val_stats["recovery_stake_pnl"],
            "oos_signals_per_day": oos_stats["signals_per_day"],
            "oos_complete_campaigns_per_day": oos_stats["complete_campaigns_per_day"],
            "oos_failures": oos_stats["failed_campaigns"],
            "oos_recovery_accuracy": oos_stats["recovery_accuracy"],
            "oos_first_accuracy": oos_stats["first_accuracy"],
            "oos_recovery_stake_pnl": oos_stats["recovery_stake_pnl"],
        }
        rows.append(row)
        policies[name] = {
            "state_rule": rule,
            "window_minutes": window,
            "min_count": min_count,
            "selection_set": "validation only",
            "base_mode": BASE_MODE,
            "base_threshold": BASE_THRESHOLD,
            "route_rule": BASE_RULE,
            "max_total_attempts": MAX_ATTEMPTS,
            "max_topups": MAX_ATTEMPTS - 1,
            "validation": val_stats,
            "oos": oos_stats,
        }
    comparison = pd.DataFrame(rows)
    chosen = choose(comparison)
    chosen_name = str(chosen["model"])
    _, selected_oos = evaluate_policy(
        oos_routes,
        str(chosen["state_rule"]),
        int(chosen["window_minutes"]),
        int(chosen["min_count"]),
        oos_days,
    )
    selected_oos.insert(0, "policy", chosen_name)
    selected_oos.to_csv(RESULTS_DIR / "signal_audit_selected_v46.csv", index=False, encoding="utf-8-sig")
    comparison["selected_on_validation"] = comparison["model"].eq(chosen_name).astype(int)
    comparison = comparison.sort_values(
        ["selected_on_validation", "oos_failures", "oos_signals_per_day"],
        ascending=[False, True, False],
    )
    comparison.to_csv(RESULTS_DIR / "state_gate_feasibility_v46.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "policies_v46.json").write_text(json.dumps(policies, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v46.json").write_text(
        json.dumps(
            {
                "base_mode": BASE_MODE,
                "base_threshold": BASE_THRESHOLD,
                "route_rule": BASE_RULE,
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
        "# 结算后状态门控 V46",
        "",
        "状态门控只使用已被接受且已经结算的首笔结果；窗口、规则和计数只在validation选择。基础模型仍为V35 global 5/6，路线严格为初始1次+最多4次补仓，共5次。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "验证集选中的策略逐信号OOS审计保存在signal_audit_selected_v46.csv。",
    ]
    (RESULTS_DIR / "REPORT_V46.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_policy": chosen_name,
                "validation_failures": int(chosen["validation_failures"]),
                "oos_failures": int(chosen["oos_failures"]),
                "oos_recovery_accuracy": float(chosen["oos_recovery_accuracy"]),
                "oos_signals_per_day": float(chosen["oos_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
