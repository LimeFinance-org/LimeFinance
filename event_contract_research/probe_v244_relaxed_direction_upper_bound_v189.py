#!/usr/bin/env python3
"""V244: relaxed candidate-pool upper bound for V189 model directions.

V243 showed that even a label-aware chooser still had a few five-loss
campaigns when restricted to V189's same-direction consensus gate.  V244
removes that gate for the diagnostic only, while retaining the per-asset score
thresholds and the model's own base direction.  If this stronger bound still
fails, changing only asset selection/gating cannot establish five-attempt
100% accuracy.  No result here is executable because the chooser sees labels.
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

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v244"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
SEGMENTS = ("validation_first_early",) + HOLDOUTS


def _pool(prepared: dict, time_index: int, retry: bool) -> np.ndarray:
    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    symbols = context.symbols[lo:hi]
    scores = prepared["scores"][lo:hi]
    if retry:
        eligible = np.isfinite(scores) & (scores >= float(v162.RETRY_THRESHOLD))
    else:
        hours = int(context.times[time_index].hour // 4)
        thresholds = np.asarray(
            [float(v162.POLICY["initial_thresholds"][str(symbol)]) for symbol in symbols],
            dtype=float,
        )
        for adjustment in v162.POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == hours:
                thresholds[symbols == str(adjustment["symbol"])] += float(adjustment["delta"])
        eligible = np.isfinite(scores) & (scores >= thresholds)
    return (lo + np.flatnonzero(eligible)).astype(np.int32)


def _simulate(prepared: dict) -> dict:
    context = prepared["context"]
    active: list[dict] | None = None
    initial_signals = orders = complete = successes = failures = first_correct = attempts_total = 0
    max_attempts = max_topups = incomplete = 0
    failure_rows: list[dict] = []

    for time_index in range(context.n_times):
        pool = _pool(prepared, time_index, retry=active is not None)
        if len(pool) == 0:
            continue
        labels = prepared["labels"][pool].astype(int)
        bases = prepared["base_preds"][pool].astype(int)
        scores = prepared["scores"][pool].astype(float)
        matching = np.flatnonzero(bases == labels)
        if len(matching):
            local = int(matching[np.nanargmax(scores[matching])])
        else:
            local = int(np.nanargmax(scores))
        row_index = int(pool[local])
        executed = int(bases[local])
        label = int(prepared["labels"][row_index])
        if active is None:
            active = []
            initial_signals += 1
        stake = 1.0 if not active else (sum(item["stake"] for item in active) + 1.0) / 0.8
        active.append(
            {
                "time": context.times[time_index],
                "symbol": str(context.symbols[row_index]),
                "executed": executed,
                "label": label,
                "stake": float(stake),
                "correct": int(executed == label),
            }
        )
        orders += 1
        if active[-1]["correct"] or len(active) >= MAX_ATTEMPTS:
            complete += 1
            successes += int(active[-1]["correct"])
            failures += int(not active[-1]["correct"])
            first_correct += int(active[0]["correct"])
            attempts_total += len(active)
            max_attempts = max(max_attempts, len(active))
            max_topups = max(max_topups, len(active) - 1)
            if not active[-1]["correct"]:
                failure_rows.append(
                    {
                        "initial_time": str(active[0]["time"]),
                        "route_times": ";".join(str(item["time"]) for item in active),
                        "route_symbols": ";".join(item["symbol"] for item in active),
                    }
                )
            active = None
    if active:
        incomplete += 1
        max_attempts = max(max_attempts, len(active))
        max_topups = max(max_topups, len(active) - 1)
    days = max(int(prepared["days"]), 1)
    return {
        "initial_signals": int(initial_signals),
        "initial_signals_per_day": float(initial_signals / days),
        "orders": int(orders),
        "orders_per_day": float(orders / days),
        "complete_campaigns": int(complete),
        "successes_within_5": int(successes),
        "failed_campaigns": int(failures),
        "recovery_accuracy": float(successes / max(complete, 1)),
        "first_accuracy": float(first_correct / max(complete, 1)),
        "average_attempts": float(attempts_total / max(complete, 1)),
        "max_attempts": int(max_attempts),
        "max_topups": int(max_topups),
        "incomplete_campaigns": int(incomplete),
        "failure_rows": failure_rows,
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()
    prepared = {name: v173.v166._prepare_with_fallback(frame) for name, frame in frames.items()}
    rows: list[dict] = []
    failures: list[dict] = []
    for segment in SEGMENTS:
        stats = _simulate(prepared[segment])
        row = {"segment": segment, **{k: v for k, v in stats.items() if k != "failure_rows"}}
        rows.append(row)
        failures.extend({"segment": segment, **item} for item in stats["failure_rows"])
    result = pd.DataFrame(rows)
    outer = result[result.segment.isin(HOLDOUTS)]
    metadata = {
        "version": "V244",
        "diagnostic_only": True,
        "future_labels_used_for_choice": True,
        "gate_removed": True,
        "base_model_direction_retained": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "capacity_ok_all_holdouts": bool(outer.initial_signals_per_day.ge(TARGET_INITIAL_PER_DAY).all()),
        "zero_five_loss_all_holdouts": bool(outer.failed_campaigns.eq(0).all()),
    }
    result.to_csv(RESULTS_DIR / "relaxed_direction_upper_bound_v244.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(failures).to_csv(RESULTS_DIR / "failure_routes_v244.csv", index=False, encoding="utf-8-sig")
    (RESULTS_DIR / "run_metadata_v244.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    report = [
        "# V244 放宽同向门的未来标签方向上界",
        "",
        "诊断性上界：去除V189的同向共识门，但保留每资产初始门槛、补仓门槛、模型自身方向、10m一槽一单、等待结算和最多5笔。选择时允许查看当前标签，因此不可执行。",
        "",
        result.drop(columns=["failure_rows"], errors="ignore").to_markdown(index=False, floatfmt=".4f"),
        "",
        f"四段容量均≥40/天：`{metadata['capacity_ok_all_holdouts']}`；四段五错全零：`{metadata['zero_five_loss_all_holdouts']}`。",
        "",
        "失败路线见 `failure_routes_v244.csv`；该上界仅用于判断现有模型方向与资产门槛是否存在结构性缺口，不参与选参或执行。",
    ]
    (RESULTS_DIR / "REPORT_V244.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps(metadata, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
