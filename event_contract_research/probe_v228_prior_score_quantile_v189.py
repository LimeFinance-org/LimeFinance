#!/usr/bin/env python3
"""V228: prior-only score-distribution normalization on the V189 route.

The frozen V189 score has a visible regime shift: recent p_correct values are
higher without a matching increase in realized first accuracy.  V215 tried
label-based rolling calibration.  V228 tests a simpler and more robust
alternative that uses no labels at all: raise the initial threshold to the
q-quantile of scores observed in a strictly prior 3/7/14-day window.  The
threshold is computed separately by asset or globally from already completed
model rows, then the frozen V189 selector and V166 capacity fallback are
replayed.

Only a small predeclared grid is tested.  Selection is made on
validation_first_late using only validation_first_early as score history;
validation_second, old_oos and recent are chronological holdouts.  The
10-minute route, one order per slot, settlement wait, V189 asset-switch
margin and five-total-attempt limit are unchanged.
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
import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v228"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
SELECTION_SEGMENT = "validation_first_late"
HOLDOUTS = ("validation_second", "old_oos", "recent")
WINDOW_DAYS = (3, 7, 14)
QUANTILES = (0.50, 0.60, 0.70, 0.80)
SCOPES = ("asset", "global")


def _load_frames() -> dict[str, pd.DataFrame]:
    return v201._frames()


def _histories(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    order = (
        "validation_first_early",
        "validation_first_late",
        "validation_second",
        "old_oos",
        "recent",
    )
    histories: dict[str, pd.DataFrame] = {}
    for index, name in enumerate(order):
        if index == 0:
            histories[name] = frames[name].iloc[0:0].copy()
        else:
            histories[name] = pd.concat(
                [frames[item] for item in order[:index]], ignore_index=True
            )
    return histories


def _prior_quantile(
    history: pd.DataFrame,
    timestamp: pd.Timestamp,
    symbol: str,
    window_days: int,
    quantile: float,
    scope: str,
) -> float:
    if history.empty:
        return float("nan")
    start = timestamp - pd.Timedelta(days=int(window_days))
    work = history
    time = pd.to_datetime(work["event_time"], utc=True)
    mask = (time < timestamp) & (time >= start)
    if scope == "asset":
        mask &= work["symbol"].eq(symbol).to_numpy()
    values = pd.to_numeric(work.loc[mask, "p_correct__blend_candidate"], errors="coerce")
    values = values[np.isfinite(values.to_numpy(dtype=float))]
    if len(values) < 20:
        return float("nan")
    return float(values.quantile(float(quantile)))


def _prepare_quantile(
    frame: pd.DataFrame,
    history: pd.DataFrame,
    window_days: int,
    quantile: float,
    scope: str,
) -> dict:
    prepared = v92._prepare(frame, v162.POLICY)
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    initial = np.full(context.n_times, -1, dtype=np.int32)
    dynamic_thresholds: list[dict] = []
    for time_index in range(context.n_times):
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        timestamp = pd.Timestamp(context.times[time_index])
        hour_block = int(timestamp.hour // 4)
        threshold_by_symbol = {
            symbol: float(v162.POLICY["initial_thresholds"][symbol])
            for symbol in ("BTCUSDT", "ETHUSDT")
        }
        for adjustment in v162.POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == hour_block:
                symbol = str(adjustment["symbol"])
                threshold_by_symbol[symbol] += float(adjustment["delta"])
        row_thresholds = np.asarray(
            [threshold_by_symbol[str(symbol)] for symbol in symbols[lo:hi]],
            dtype=float,
        )
        values: dict[str, float] = {}
        for symbol in ("BTCUSDT", "ETHUSDT"):
            key_symbol = symbol if scope == "asset" else "__global__"
            if key_symbol in values:
                q_value = values[key_symbol]
            else:
                q_value = _prior_quantile(
                    history, timestamp, symbol, window_days, quantile, scope
                )
                values[key_symbol] = q_value
            if np.isfinite(q_value):
                row_thresholds[symbols[lo:hi] == symbol] = np.maximum(
                    row_thresholds[symbols[lo:hi] == symbol], q_value
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= row_thresholds)
        )
        if len(eligible):
            initial[time_index] = lo + int(eligible[np.argmax(scores[lo:hi][eligible])])
        dynamic_thresholds.append(
            {
                "time": timestamp,
                "thresholds": threshold_by_symbol,
                "prior_q_values": values,
            }
        )
    prepared["initial_candidates"] = initial
    # The unchanged V166 fallback only fills a slot when the base candidate is
    # absent; it does not select a different threshold or alter retries.
    initial_with_fallback, fallback_times = v173.v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial_with_fallback
    prepared["fallback_times"] = fallback_times
    prepared["quantile_threshold_rows"] = dynamic_thresholds
    return prepared


def _simulate_candidate(
    frame: pd.DataFrame,
    history: pd.DataFrame,
    window_days: int,
    quantile: float,
    scope: str,
) -> tuple[dict, pd.DataFrame]:
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _prepare_quantile(
        current, history, window_days, quantile, scope
    )
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _simulate_control(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    histories = _histories(frames)
    specs = [
        (window_days, quantile, scope)
        for window_days in WINDOW_DAYS
        for quantile in QUANTILES
        for scope in SCOPES
    ]

    inner_rows: list[dict] = []
    for window_days, quantile, scope in specs:
        stats, _ = _simulate_candidate(
            frames[SELECTION_SEGMENT],
            histories[SELECTION_SEGMENT],
            window_days,
            quantile,
            scope,
        )
        inner_rows.append(
            {
                "candidate": f"prior_q{quantile:.2f}_{window_days}d_{scope}",
                "window_days": window_days,
                "quantile": quantile,
                "scope": scope,
                **_prefix("stats", stats),
            }
        )
    control_inner, _ = _simulate_control(frames[SELECTION_SEGMENT])
    inner_rows.append(
        {
            "candidate": "control_v189",
            "window_days": np.nan,
            "quantile": np.nan,
            "scope": "none",
            **_prefix("stats", control_inner),
        }
    )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_scope = str(selected["scope"])
    selected_window = None if pd.isna(selected["window_days"]) else int(selected["window_days"])
    selected_quantile = None if pd.isna(selected["quantile"]) else float(selected["quantile"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        if selected_name == "control_v189":
            candidate_stats, _ = _simulate_control(frames[holdout])
        else:
            candidate_stats, _ = _simulate_candidate(
                frames[holdout],
                histories[holdout],
                int(selected_window),
                float(selected_quantile),
                selected_scope,
            )
        baseline_stats, _ = _simulate_control(frames[holdout])
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate_stats),
                **_prefix("baseline_v189", baseline_stats),
            }
        )
    outer = pd.DataFrame(outer_rows)
    capacity_ok = bool(outer["candidate_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY).all())
    no_worse = bool(
        (outer["candidate_failed_campaigns"] <= outer["baseline_v189_failed_campaigns"]).all()
        and (outer["candidate_incomplete_campaigns"] <= outer["baseline_v189_incomplete_campaigns"]).all()
    )
    strict = bool(
        (outer["candidate_failed_campaigns"] < outer["baseline_v189_failed_campaigns"]).any()
        or (outer["candidate_incomplete_campaigns"] < outer["baseline_v189_incomplete_campaigns"]).any()
    )
    zero_five_loss = bool(outer["candidate_failed_campaigns"].eq(0).all())
    guard = bool(capacity_ok and no_worse and strict)
    promote = bool(guard and zero_five_loss)

    inner["selected_on_late_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v228.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v228.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "candidate_class": "strictly prior score quantile threshold floors",
        "window_days": list(WINDOW_DAYS),
        "quantiles": list(QUANTILES),
        "scopes": list(SCOPES),
        "selection_segment": SELECTION_SEGMENT,
        "training_is_strictly_prior": True,
        "uses_labels_for_threshold": False,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v228.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m先验分数分布归一化探针 V228",
        "",
        "V228只用当前时刻以前的模型分数分布，把3/7/14天先验分位数作为首单门槛的动态下限；不使用历史标签，不改变V189补仓方向、跨资产margin、单槽一单、等待结算和最多5笔。",
        f"validation_first_late选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；三段外层五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_selection_frontier_v228.csv`；外层比较见 `nested_outer_comparison_v228.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V228.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
                "outer": outer.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
