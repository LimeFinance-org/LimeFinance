#!/usr/bin/env python3
"""V155: capacity-preserving direction-run candidate ranking.

Unlike V154, this probe never suppresses an otherwise eligible time slot.
When at least one same-direction BTC/ETH candidate has a short causal model
direction run, it prefers that candidate; if both candidates are in a long
run, it falls back to V93's highest-confidence choice.  This isolates the
asset-choice effect without buying a capacity improvement by silently
creating no-signal slots.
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

import sequential_10m_route_selective_v144 as v144  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v155"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
GATE = "symbol_same_direction"
MODEL_NAME = "blend_candidate"
THRESHOLD_SPECS = (
    (0.54, 0.52),
    (0.53, 0.51),
    (0.52, 0.50),
    (0.51, 0.49),
    (0.50, 0.48),
)
RUN_CAPS = (3, 4, 5, 6, 8, 10, 12, 16, 24, 999)
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _candidate_indices(context, thresholds: dict[str, float], run_cap: int) -> np.ndarray:
    frame = context.frame
    score = frame["p_correct__blend_candidate"].astype(float).to_numpy()
    run = np.maximum(
        pd.to_numeric(frame["state_symbol_direction_run"], errors="coerce").to_numpy(float),
        pd.to_numeric(frame["state_global_direction_run"], errors="coerce").to_numpy(float),
    )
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
        )
        if not len(eligible):
            continue
        safe = eligible[
            ~np.isfinite(run[lo:hi][eligible]) | (run[lo:hi][eligible] <= float(run_cap))
        ]
        selected = safe if len(safe) else eligible
        output[time_index] = lo + int(selected[np.argmax(score[lo:hi][selected])])
    return output


def _simulate(frame: pd.DataFrame, thresholds: dict[str, float], run_cap: int):
    prepared = v92._prepare(frame, POLICY)
    prepared["initial_candidates"] = _candidate_indices(
        prepared["context"], thresholds, run_cap
    )
    return v70._simulate(prepared, ("current",) * (MAX_ATTEMPTS - 1), with_routes=True)


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in _public(stats).items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v144._load_segments()
    states = v144._state_segments(segments)
    first = states["validation_first"]
    second = states["validation_second"]
    inner_rows = []
    for btc, eth in THRESHOLD_SPECS:
        thresholds = {"BTCUSDT": btc, "ETHUSDT": eth}
        for run_cap in RUN_CAPS:
            stats_first, _ = _simulate(first, thresholds, run_cap)
            stats_second, _ = _simulate(second, thresholds, run_cap)
            inner_rows.append(
                {
                    "btc_threshold": btc,
                    "eth_threshold": eth,
                    "run_cap": run_cap,
                    **_prefix("validation_first", stats_first),
                    **_prefix("validation_second", stats_second),
                }
            )
    inner = pd.DataFrame(inner_rows)
    inner["validation_min_capacity"] = inner[
        ["validation_first_initial_signals_per_day", "validation_second_initial_signals_per_day"]
    ].min(axis=1)
    inner["validation_worst_failures"] = inner[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    inner["validation_sum_failures"] = inner[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    inner["validation_mean_first_accuracy"] = inner[
        ["validation_first_first_accuracy", "validation_second_first_accuracy"]
    ].mean(axis=1)
    eligible = inner[inner["validation_min_capacity"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "validation_worst_failures",
            "validation_sum_failures",
            "validation_mean_first_accuracy",
            "validation_min_capacity",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]
    thresholds = {"BTCUSDT": float(selected["btc_threshold"]), "ETHUSDT": float(selected["eth_threshold"])}
    run_cap = int(selected["run_cap"])
    frames = {
        "validation_first": states["validation_first"],
        "validation_second": states["validation_second"],
        "old": states["old"],
        "recent": states["recent"],
    }
    outer, baseline, audits = {}, {}, {}
    for name, frame in frames.items():
        outer[name], audits[name] = _simulate(frame, thresholds, run_cap)
        baseline[name], _ = v92._simulate(frame, POLICY)
    capacity_ok = all(
        outer[name]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY for name in outer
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
    promoted = "direction_run_rank_v155" if guard else "baseline_v93"

    inner["selected_on_validation"] = (
        inner["btc_threshold"].eq(thresholds["BTCUSDT"])
        & inner["eth_threshold"].eq(thresholds["ETHUSDT"])
        & inner["run_cap"].eq(run_cap)
    ).astype(int)
    inner.to_csv(RESULTS_DIR / "direction_run_inner_frontier_v155.csv", index=False, encoding="utf-8-sig")
    comparison_rows = []
    for config, values in (("direction_run_rank_v155", outer), ("baseline_v93", baseline)):
        row = {"configuration": config}
        for name, stats in values.items():
            row.update(_prefix(name, stats))
        comparison_rows.append(row)
    comparison = pd.DataFrame(comparison_rows)
    comparison["promoted"] = comparison["configuration"].eq(promoted).astype(int)
    comparison.to_csv(RESULTS_DIR / "direction_run_comparison_v155.csv", index=False, encoding="utf-8-sig")
    for name, audit in audits.items():
        audit.insert(0, "configuration", "direction_run_rank_v155")
        audit.to_csv(RESULTS_DIR / f"signal_audit_{name}_v155.csv", index=False, encoding="utf-8-sig")
    report = [
        "# V155 容量保持的模型方向连续段候选排序",
        "",
        "同一时点若有短连续段候选则优先；若全部候选均为长连续段则回退V93最高置信度，不因过滤制造空槽。补仓方向、门控和最多5笔状态机冻结。",
        "",
        f"验证选择：`BTC={thresholds['BTCUSDT']:.2f}, ETH={thresholds['ETHUSDT']:.2f}, run_cap={run_cap}`；内层可行组合：{len(eligible)}。",
        f"外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`；容量={capacity_ok}，失败/未完成不变差={no_worse}，严格改善={strict}。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整验证前沿：`direction_run_inner_frontier_v155.csv`；逐战役审计：`signal_audit_*_v155.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V155.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v155.json").write_text(
        json.dumps(
            {
                "max_total_attempts": MAX_ATTEMPTS,
                "threshold_specs": THRESHOLD_SPECS,
                "run_caps": RUN_CAPS,
                "selected_thresholds": thresholds,
                "selected_run_cap": run_cap,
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
                "selected_run_cap": run_cap,
                "inner_eligible_count": int(len(eligible)),
                "outer": {name: _public(stats) for name, stats in outer.items()},
                "baseline": {name: _public(stats) for name, stats in baseline.items()},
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
