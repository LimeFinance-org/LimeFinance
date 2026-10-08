#!/usr/bin/env python3
"""V151: validation-only confidence-cap / capacity-replenishment probe.

Recent V93 failures include several very confident wrong directions.  V126
only raised thresholds; it did not test whether an overconfident upper tail
should be excluded while a lower threshold restores capacity.  V151 tests a
small predeclared grid of per-symbol baseline thresholds and one global
initial ``p_correct`` cap.  Retry candidates and the V93 route are frozen.

Selection uses validation's two chronological halves only.  Old OOS and the
independent recent window are audited after selection and can reject the
candidate, but cannot choose it.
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

import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v151"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
GATE = "symbol_same_direction"
MODEL_NAME = "blend_candidate"
RETRY_THRESHOLD = 0.54

# Declared before looking at V151 outputs.  The cap tests overconfidence; the
# threshold offsets are deliberately coarse and symmetric around V93.
THRESHOLD_SPECS = (
    (0.54, 0.52),
    (0.53, 0.51),
    (0.52, 0.50),
    (0.51, 0.49),
    (0.50, 0.48),
)
CAPS = (0.56, 0.58, 0.60, 0.62, 0.65, 0.70, 0.80, 0.95)

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _candidate_indices(
    context: v92.v58.FastContext,
    thresholds: dict[str, float],
    cap: float,
) -> np.ndarray:
    frame = context.frame
    score = frame["p_correct__blend_candidate"].astype(float).to_numpy()
    symbols = context.symbols
    gate = context.gate_mask(MODEL_NAME, GATE)
    output = np.full(context.n_times, -1, dtype=np.int32)
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
            & (score[lo:hi] <= float(cap))
        )
        if len(eligible):
            output[time_index] = lo + int(eligible[np.argmax(score[lo:hi][eligible])])
    return output


def _simulate(frame: pd.DataFrame, thresholds: dict[str, float], cap: float):
    prepared = v92._prepare(frame, POLICY)
    prepared["initial_candidates"] = _candidate_indices(prepared["context"], thresholds, cap)
    return v70._simulate(prepared, ("current",) * (MAX_ATTEMPTS - 1), with_routes=True)


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in _public(stats).items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v92.RESULTS_DIR.parent / "results_v94" / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    for frame in (validation, old, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    validation_first, validation_second = v92._split_validation(validation)

    rows: list[dict] = []
    for btc, eth in THRESHOLD_SPECS:
        thresholds = {"BTCUSDT": btc, "ETHUSDT": eth}
        for cap in CAPS:
            first, _ = _simulate(validation_first, thresholds, cap)
            second, _ = _simulate(validation_second, thresholds, cap)
            rows.append(
                {
                    "btc_threshold": btc,
                    "eth_threshold": eth,
                    "initial_cap": cap,
                    **_row("validation_first", first),
                    **_row("validation_second", second),
                }
            )
    frontier = pd.DataFrame(rows)
    frontier["validation_min_capacity"] = frontier[
        ["validation_first_initial_signals_per_day", "validation_second_initial_signals_per_day"]
    ].min(axis=1)
    frontier["validation_worst_failures"] = frontier[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    frontier["validation_sum_failures"] = frontier[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    frontier["validation_mean_first_accuracy"] = frontier[
        ["validation_first_first_accuracy", "validation_second_first_accuracy"]
    ].mean(axis=1)
    eligible = frontier[frontier["validation_min_capacity"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    chosen = pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_mean_first_accuracy",
            "validation_min_capacity",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]
    thresholds = {"BTCUSDT": float(chosen["btc_threshold"]), "ETHUSDT": float(chosen["eth_threshold"])}
    cap = float(chosen["initial_cap"])

    outer_specs = {
        "validation_first": (validation_first, validation_first),
        "validation_second": (validation_second, validation_second),
        "old": (old, old),
        "recent": (recent, recent),
    }
    outer: dict[str, dict] = {}
    audits: dict[str, pd.DataFrame] = {}
    for name, (frame, _) in outer_specs.items():
        outer[name], audits[name] = _simulate(frame, thresholds, cap)
    baseline: dict[str, dict] = {}
    baseline_frames = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old": old,
        "recent": recent,
    }
    for name, frame in baseline_frames.items():
        baseline[name], _ = v92._simulate(frame, POLICY)

    capacity_ok = all(
        outer[name]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for name in outer
    )
    no_worse = all(
        outer[name][key] <= baseline[name][key]
        for name in outer
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        outer[name][key] < baseline[name][key]
        for name in outer
        for key in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = "confidence_cap_v151" if guard else "baseline_v93"

    for name, audit in audits.items():
        audit.insert(0, "configuration", "confidence_cap_v151")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v151.csv", index=False, encoding="utf-8-sig")
    frontier["selected_on_validation"] = (
        frontier["btc_threshold"].eq(float(chosen["btc_threshold"]))
        & frontier["eth_threshold"].eq(float(chosen["eth_threshold"]))
        & frontier["initial_cap"].eq(cap)
    ).astype(int)

    compare_rows = []
    for config, values in (("confidence_cap_v151", outer), ("baseline_v93", baseline)):
        row = {"configuration": config}
        for name, stats in values.items():
            row.update({f"{name}_{key}": value for key, value in _public(stats).items()})
        compare_rows.append(row)
    comparison = pd.DataFrame(compare_rows)
    comparison["promoted"] = comparison["configuration"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "confidence_cap_frontier_v151.csv", index=False, encoding="utf-8-sig")
    comparison.to_csv(RESULTS_DIR / "confidence_cap_comparison_v151.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V151 概率上限与产能补回探针",
        "",
        "V93主模型、补仓候选、同向门控和最多5笔状态机冻结；只测试初始 p_correct 上限，并用较低初始门槛补回信号。参数仅由验证前后两半共同选择。",
        "",
        f"验证选择：`BTC={thresholds['BTCUSDT']:.2f}, ETH={thresholds['ETHUSDT']:.2f}, cap={cap:.2f}`；内层可行组合数：{len(eligible)}。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`；容量={capacity_ok}，失败/未完成不变差={no_worse}，严格改善={strict}。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整验证前沿：`confidence_cap_frontier_v151.csv`；逐战役审计：`signal_audit_*_v151.csv`。",
        "",
        "即使历史外层通过，也只能说明样本内稳健性增强，不能把未来五笔内命中变成数学保证。",
    ]
    (RESULTS_DIR / "REPORT_V151.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v151.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "gate": GATE,
                "retry_threshold": RETRY_THRESHOLD,
                "threshold_specs": THRESHOLD_SPECS,
                "caps": CAPS,
                "selected_thresholds": thresholds,
                "selected_cap": cap,
                "inner_eligible_count": int(len(eligible)),
                "guard": {
                    "capacity_ok": capacity_ok,
                    "no_worse": no_worse,
                    "strict_improvement": strict,
                    "promoted": promoted,
                },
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
                "selected_thresholds": thresholds,
                "selected_cap": cap,
                "inner_eligible_count": int(len(eligible)),
                "validation_first_failures": int(outer["validation_first"]["failed_campaigns"]),
                "validation_second_failures": int(outer["validation_second"]["failed_campaigns"]),
                "old_failures": int(outer["old"]["failed_campaigns"]),
                "recent_failures": int(outer["recent"]["failed_campaigns"]),
                "promoted": promoted,
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
