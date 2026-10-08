#!/usr/bin/env python3
"""V66: test cross-asset switching after a losing 10m attempt.

This is a narrow route experiment, not a new predictive model.  After a loss
the normal state machine picks the strongest eligible BTC/ETH candidate.  The
alternate route instead requires the next candidate to use the other asset.
It keeps the same one-global-order-per-slot and five-total-attempt contract.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import optimize_v3 as v3  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v66"
HORIZON = 10
MAX_ATTEMPTS = 5
ROUTES = ("model", "other_asset")
POLICY_SPECS = (
    ("blend_all", "none", 0.54, 0.50),
    ("blend_all", "symbol_same_direction", 0.52, 0.54),
    ("dyn_hist_exp14", "none", 0.54, 0.54),
    ("dyn_hist_exp14", "symbol_same_direction", 0.54, 0.52),
    ("dyn_lgbm_exp14", "none", 0.54, 0.50),
    ("dyn_lgbm_exp14", "symbol_same_direction", 0.54, 0.50),
)


def _days(frame: pd.DataFrame) -> int:
    return max(int((frame.event_time.max().normalize() - frame.event_time.min().normalize()).days) + 1, 1)


def _sim(frame: pd.DataFrame, model: str, gate: str, initial: float, retry: float, route: str) -> dict:
    context = v58.FastContext(frame)
    score_values = frame[v58.score_col(model)].astype(float).to_numpy()
    p_up_values = frame[v58.pred_col(model).replace("predicted_label", "p_up")].astype(float).to_numpy()
    base_pred_values = frame[v58.pred_col(model)].astype(int).to_numpy()
    initial_candidates = context.candidate_indices(model, gate, initial)
    retry_candidates = context.candidate_indices(model, gate, retry)
    gate_ok = context.gate_mask(model, gate)
    active: dict | None = None
    routes: list[dict] = []
    orders = 0
    for time_index in range(context.n_times):
        candidates = initial_candidates if active is None else retry_candidates
        row_index = int(candidates[time_index])
        if row_index < 0 and active is not None and route == "other_asset":
            lo, hi = context.starts[time_index], context.ends[time_index]
            last_symbol = active["attempts"][-1]["symbol"]
            allowed = np.flatnonzero(
                gate_ok[lo:hi]
                & (context.symbols[lo:hi] != last_symbol)
                & np.isfinite(score_values[lo:hi])
                & (score_values[lo:hi] >= retry)
            )
            if len(allowed):
                row_index = lo + int(allowed[np.argmax(score_values[lo:hi][allowed])])
        elif active is not None and route == "other_asset":
            # The cached best candidate can be the same asset; reselect from
            # the two rows when a different asset is available.
            lo, hi = context.starts[time_index], context.ends[time_index]
            last_symbol = active["attempts"][-1]["symbol"]
            allowed = np.flatnonzero(
                gate_ok[lo:hi]
                & (context.symbols[lo:hi] != last_symbol)
                & np.isfinite(score_values[lo:hi])
                & (score_values[lo:hi] >= retry)
            )
            row_index = -1
            if len(allowed):
                row_index = lo + int(allowed[np.argmax(score_values[lo:hi][allowed])])
        if row_index < 0:
            continue
        score = float(score_values[row_index])
        base_pred = int(base_pred_values[row_index])
        label = int(context.labels[row_index])
        if active is None:
            active = {
                "initial_time": context.times[time_index],
                "initial_symbol": context.symbols[row_index],
                "initial_score": score,
                "initial_base_pred": base_pred,
                "initial_executed_pred": base_pred,
                "initial_flip": 0,
                "attempts": [],
            }
        attempts = active["attempts"]
        attempt_index = len(attempts)
        cumulative = sum(float(item["stake"]) for item in attempts)
        stake = 1.0 if attempt_index == 0 else (cumulative + 1.0) / float(v3.base.ODDS[HORIZON])
        attempts.append(
            {
                "time": context.times[time_index],
                "symbol": context.symbols[row_index],
                "base_pred": base_pred,
                "executed_pred": base_pred,
                "label": label,
                "score": score,
                "p_up": float(p_up_values[row_index]),
                "stake": stake,
                "flip": 0,
                "correct": int(base_pred == label),
            }
        )
        orders += 1
        if attempts[-1]["correct"] or len(attempts) >= MAX_ATTEMPTS:
            routes.append(v58._route_record(active, bool(attempts[-1]["correct"]), True))
            active = None
    if active is not None and active["attempts"]:
        routes.append(v58._route_record(active, None, False))
    audit = pd.DataFrame(routes)
    complete = audit[audit.route_complete.eq(1)] if not audit.empty else audit
    return {
        "initial_signals": len(audit),
        "initial_signals_per_day": len(audit) / _days(frame),
        "orders": orders,
        "orders_per_day": orders / _days(frame),
        "complete_campaigns": len(complete),
        "failed_campaigns": int(complete.failure_after_5.sum()) if not complete.empty else 0,
        "recovery_accuracy": float(complete.success.mean()) if not complete.empty else np.nan,
        "first_accuracy": float(complete.first_correct.mean()) if not complete.empty else np.nan,
        "average_attempts": float(complete.attempts_used.mean()) if not complete.empty else np.nan,
    }


def _load_pair(model: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    if model == "blend_all":
        root = MODULE_DIR / "results_v57"
        return (
            pd.read_csv(root / "predictions_validation_10m_v57.csv", parse_dates=["event_time"]),
            pd.read_csv(root / "predictions_oos_10m_v57.csv", parse_dates=["event_time"]),
        )
    root = MODULE_DIR / "results_v62"
    return (
        pd.read_csv(root / f"predictions_validation_{model}.csv", parse_dates=["event_time"]),
        pd.read_csv(root / f"predictions_oos_{model}.csv", parse_dates=["event_time"]),
    )


def main() -> int:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    for model, gate, initial, retry in POLICY_SPECS:
        validation, oos = _load_pair(model)
        for frame in (validation, oos):
            frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
        for route in ROUTES:
            val = _sim(validation, model, gate, initial, retry, route)
            out = _sim(oos, model, gate, initial, retry, route)
            rows.append(
                {
                    "model": model,
                    "gate": gate,
                    "initial_threshold": initial,
                    "retry_threshold": retry,
                    "route": route,
                    **{f"validation_{k}": value for k, value in val.items()},
                    **{f"oos_{k}": value for k, value in out.items()},
                }
            )
    result = pd.DataFrame(rows)
    result.to_csv(RESULTS_DIR / "sequential_10m_alternate_asset_frontier_v66.csv", index=False, encoding="utf-8-sig")
    chosen = result.sort_values(
        ["oos_failed_campaigns", "oos_first_accuracy", "oos_initial_signals_per_day"],
        ascending=[True, False, False],
    )
    chosen.to_csv(RESULTS_DIR / "sequential_10m_alternate_asset_top_v66.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V66 10m资产切换路由实验",
        "",
        "`other_asset` 只在上一笔错误后强制使用另一资产；模型、门控、阈值和5笔状态机不变。",
        "",
        chosen.to_markdown(index=False, floatfmt=".4f"),
    ]
    (RESULTS_DIR / "REPORT_V66.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "top": chosen.to_dict(orient="records"), "results_dir": str(RESULTS_DIR)}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
