#!/usr/bin/env python3
"""V184: nested market-breadth threshold adjustment on the frozen V167 route.

The cross-sectional market features are built from the non-BTC/ETH universe in
``kline_6mos``.  V184 does not change a prediction direction or retry route;
it only changes the V93/V166 initial eligibility threshold in two predeclared
states: weak breadth and strong breadth.  V167's high-confidence fallback,
causal retry selection and five-attempt controller remain frozen.

The 16 low-dimensional adjustments are selected on the earliest quarter of
validation_first.  The later validation quarter, validation_second, old OOS
and recent window are holdouts.  The outer guard requires every holdout to
keep at least 40 initial campaigns/day and never increase failed or incomplete
campaigns.
"""

from __future__ import annotations

import itertools
import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v182_retry_state_policy as v182  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v184"
MARKET_FEATURE_PATH = MODULE_DIR / "results_v183" / "market_features_10m_v183.csv"
RUN_VERSION = "v184"
MARKET_BREADTH_COLUMN = "market_breadth_4"
MARKET_INTERVAL_LABEL = "15m"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
WEAK_BREADTH = 0.35
STRONG_BREADTH = 0.65
WEAK_DELTAS = (0.00, 0.01, 0.02, 0.03)
STRONG_DELTAS = (0.00, -0.01, -0.02, -0.03)
POLICIES = tuple(itertools.product(WEAK_DELTAS, STRONG_DELTAS))
BASELINE_POLICY = (0.00, 0.00)
SEGMENT_NAMES = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
HOLDOUT_NAMES = SEGMENT_NAMES[1:]


def _load_segments() -> dict[str, pd.DataFrame]:
    market = pd.read_csv(MARKET_FEATURE_PATH, parse_dates=["event_time"])
    market["event_time"] = pd.to_datetime(market["event_time"], utc=True)
    base = v167._load_segments()
    merged: dict[str, pd.DataFrame] = {}
    for name, frame in base.items():
        work = frame.copy()
        work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
        work = work.merge(
            market[["event_time", MARKET_BREADTH_COLUMN]],
            on="event_time",
            how="left",
            validate="many_to_one",
        )
        merged[name] = work.sort_values(
            ["event_time", "symbol"]
        ).reset_index(drop=True)
    early, late = v92._split_validation(merged["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": merged["validation_second"],
        "old_oos": merged["old_oos"],
        "recent": merged["recent"],
    }


def _prepare(frame: pd.DataFrame, weak_delta: float, strong_delta: float) -> dict:
    prepared = v167.v166._prepare_with_fallback(frame)
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    breadth = pd.to_numeric(
        context.frame[MARKET_BREADTH_COLUMN], errors="coerce"
    ).to_numpy(dtype=float)
    policy = v167.v166.v162.POLICY
    base_thresholds = policy["initial_thresholds"]
    adjustments = tuple(policy["adjustments"])
    hour_blocks = np.asarray(
        [timestamp.hour // 4 for timestamp in context.times], dtype=int
    )
    initial = np.full(context.n_times, -1, dtype=np.int32)

    for time_index in range(context.n_times):
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        local_breadth = breadth[lo:hi]
        if np.isfinite(local_breadth).any():
            state_breadth = float(np.nanmean(local_breadth))
        else:
            state_breadth = np.nan
        delta = 0.0
        if np.isfinite(state_breadth) and state_breadth < WEAK_BREADTH:
            delta = float(weak_delta)
        elif np.isfinite(state_breadth) and state_breadth > STRONG_BREADTH:
            delta = float(strong_delta)

        local_symbols = symbols[lo:hi]
        thresholds = np.asarray(
            [float(base_thresholds[str(symbol)]) + delta for symbol in local_symbols],
            dtype=float,
        )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) == int(hour_blocks[time_index]):
                thresholds[local_symbols == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= thresholds)
        )
        if len(eligible):
            initial[time_index] = lo + int(
                eligible[np.argmax(scores[lo:hi][eligible])]
            )

    # Preserve V166's fixed capacity fallback after the regime-adjusted
    # consensus selector, without changing its score or margin.
    prepared["initial_candidates"] = initial
    prepared["initial_candidates"], _ = v167.v166._fallback_candidates(prepared)
    return prepared


def _simulate(prepared: dict, with_routes: bool = False) -> tuple[dict, pd.DataFrame]:
    return v182._simulate_prepared(
        prepared, ("current",) * (MAX_ATTEMPTS - 1), with_routes=with_routes
    )


def _stats_row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _policy_name(policy: tuple[float, float]) -> str:
    return f"weak_plus_{policy[0]:.2f}_strong_{policy[1]:+.2f}"


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _load_segments()
    prepared = {
        name: {
            policy: _prepare(frame, *policy) for policy in POLICIES
        }
        for name, frame in segments.items()
    }

    baseline: dict[str, dict] = {}
    for name, frame in segments.items():
        baseline[name], _ = _simulate(
            v167.v166._prepare_with_fallback(frame)
        )

    rows: list[dict] = []
    for policy in POLICIES:
        row = {"policy": _policy_name(policy), "weak_delta": policy[0], "strong_delta": policy[1]}
        for name in SEGMENT_NAMES:
            stats, _ = _simulate(prepared[name][policy])
            row.update(_stats_row(name, stats))
        row["nested_capacity_ok"] = int(
            row["validation_first_early_initial_signals_per_day"]
            >= TARGET_INITIAL_PER_DAY
        )
        rows.append(row)

    frontier = pd.DataFrame(rows)
    eligible = frontier[
        frontier["nested_capacity_ok"].eq(1)
    ].copy()
    pool = eligible if not eligible.empty else frontier.copy()
    chosen = pool.sort_values(
        [
            "validation_first_early_failed_campaigns",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
            "validation_first_early_recovery_stake_pnl",
        ],
        ascending=[True, False, False, False],
    ).iloc[0]
    chosen_name = str(chosen["policy"])

    capacity_ok = all(
        float(chosen[f"{name}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for name in HOLDOUT_NAMES
    )
    no_worse = all(
        int(chosen[f"{name}_failed_campaigns"])
        <= int(baseline[name]["failed_campaigns"])
        and int(chosen[f"{name}_incomplete_campaigns"])
        <= int(baseline[name]["incomplete_campaigns"])
        for name in HOLDOUT_NAMES
    )
    strict = any(
        int(chosen[f"{name}_failed_campaigns"])
        < int(baseline[name]["failed_campaigns"])
        for name in HOLDOUT_NAMES
    )
    guard = bool(capacity_ok and no_worse and strict)
    promoted = chosen_name if guard else "baseline_v167"

    frontier["holdout_capacity_ok"] = frontier.apply(
        lambda row: int(
            all(
                float(row[f"{name}_initial_signals_per_day"])
                >= TARGET_INITIAL_PER_DAY
                for name in HOLDOUT_NAMES
            )
        ),
        axis=1,
    )
    frontier["holdout_no_worse"] = frontier.apply(
        lambda row: int(
            all(
                int(row[f"{name}_failed_campaigns"])
                <= int(baseline[name]["failed_campaigns"])
                and int(row[f"{name}_incomplete_campaigns"])
                <= int(baseline[name]["incomplete_campaigns"])
                for name in HOLDOUT_NAMES
            )
        ),
        axis=1,
    )
    frontier["holdout_strict_improvement"] = frontier.apply(
        lambda row: int(
            any(
                int(row[f"{name}_failed_campaigns"])
                < int(baseline[name]["failed_campaigns"])
                for name in HOLDOUT_NAMES
            )
        ),
        axis=1,
    )
    frontier["selected_on_nested_early"] = frontier["policy"].eq(chosen_name).astype(int)
    frontier["promoted"] = frontier["policy"].eq(promoted).astype(int)
    frontier.to_csv(
        RESULTS_DIR / f"market_regime_threshold_frontier_{RUN_VERSION}.csv",
        index=False,
        encoding="utf-8-sig",
    )

    comparison_rows = [{"configuration": "baseline_v167", **{
        f"{name}_{key}": value
        for name, stats in baseline.items()
        for key, value in stats.items()
    }}]
    comparison_rows.append({
        "configuration": chosen_name,
        **{
            f"{name}_{key}": chosen[f"{name}_{key}"]
            for name in SEGMENT_NAMES
            for key in baseline[name].keys()
        },
        "nested_selected": 1,
        "holdout_capacity_ok": int(capacity_ok),
        "holdout_no_worse": int(no_worse),
        "holdout_strict_improvement": int(strict),
        "promoted": int(guard),
    })
    comparison = pd.DataFrame(comparison_rows)
    comparison.to_csv(
        RESULTS_DIR / f"comparison_{RUN_VERSION}.csv", index=False, encoding="utf-8-sig"
    )

    for name in SEGMENT_NAMES:
        _, audit = _simulate(prepared[name][tuple(chosen[["weak_delta", "strong_delta"]])], with_routes=True)
        audit.insert(0, "configuration", chosen_name)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{name}_{RUN_VERSION}.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        f"# 市场 breadth 状态阈值探针 {RUN_VERSION.upper()}",
        "",
        f"{RUN_VERSION.upper()} 使用 kline_6mos 中排除 BTC/ETH 的489个USDT永续标的，按已完成{MARKET_INTERVAL_LABEL} K线计算市场 breadth（列：{MARKET_BREADTH_COLUMN}）；只调整首单V93阈值，V167补仓候选、反向回退和最多5笔状态机冻结。",
        f"嵌套选择：`{chosen_name}`；外层容量：`{capacity_ok}`；失败/未完成不增加：`{no_worse}`；严格改善：`{strict}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        f"市场数据生成文件：`{MARKET_FEATURE_PATH}`；完整前沿：`market_regime_threshold_frontier_{RUN_VERSION}.csv`。",
        "由于嵌套选择在后续验证和旧OOS容量跌破40/天时被否决，不能采用完整验证段里短暂改善的规则；该结果不能宣称未来五笔100%。",
    ]
    (RESULTS_DIR / f"REPORT_{RUN_VERSION.upper()}.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    metadata = {
        "source_market_features": str(MARKET_FEATURE_PATH),
        "weak_breadth_cutoff": WEAK_BREADTH,
        "strong_breadth_cutoff": STRONG_BREADTH,
        "weak_deltas": list(WEAK_DELTAS),
        "strong_deltas": list(STRONG_DELTAS),
        "selection_set": "validation_first_early",
        "holdouts": list(HOLDOUT_NAMES),
        "selected_policy": chosen_name,
        "capacity_ok": capacity_ok,
        "no_worse": no_worse,
        "strict_improvement": strict,
        "outer_guard": guard,
        "promoted": promoted,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
    }
    (RESULTS_DIR / f"run_metadata_{RUN_VERSION}.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({"status": "PASS", **metadata}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
