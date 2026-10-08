#!/usr/bin/env python3
"""V194: use the low-dimensional model only for same-slot asset ranking.

V193 blended a second model into the executed probability and consequently
changed eligibility and sometimes direction.  V194 isolates the narrower
hypothesis: the frozen V189 probability, direction, threshold schedule and
retry route stay untouched; a causal low-dimensional model may only rank
already-eligible BTCUSDT/ETHUSDT candidates in the same 10m slot.

This keeps the one-global-order, wait-for-settlement and five-total-attempt
semantics.  Selection is nested on the earliest validation sub-segment and
the four later windows are holdouts.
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
import probe_v193_low_dim_blend as v193  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v194"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
# The raw model family was frozen in V193.  Only a small ranking weight is
# searched here; alpha=0 is the exact V189 control.
MODEL_KINDS = ("logit", "hist_low")
ALPHAS = (0.00, 0.05, 0.10, 0.15, 0.20, 0.25)


def _attach(frame: pd.DataFrame, kind: str, events: pd.DataFrame) -> pd.DataFrame:
    start = pd.Timestamp(frame["event_time"].min())
    end = pd.Timestamp(frame["event_time"].max()) + pd.Timedelta(minutes=10)
    raw = v193._raw_predictions(events, start, end, kind)
    return v193._attach_raw(frame, raw)


def _ranked_prepare(frame: pd.DataFrame, alpha: float) -> dict:
    """Prepare V189 with original eligibility and a causal rank score."""
    prepared = v92._prepare(frame, v173.v162.POLICY)
    context = prepared["context"]
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    raw_p = context.frame["p_up__raw_model"].astype(float).to_numpy()
    # Convert raw p(up) to the raw model's confidence in the frozen executed
    # direction.  This changes no direction; it is only a tie-breaking/rank
    # value among candidates that already pass V189.
    raw_for_base = np.where(base_preds == 1, raw_p, 1.0 - raw_p)
    rank = (1.0 - float(alpha)) * scores + float(alpha) * raw_for_base
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    policy = v173.v162.POLICY
    initial = np.full(context.n_times, -1, dtype=np.int32)
    hours = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)

    for time_index in range(context.n_times):
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        thresholds = np.asarray(
            [float(policy["initial_thresholds"][str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in policy["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(hours[time_index]):
                thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= thresholds)
            & np.isfinite(rank[lo:hi])
        )
        if len(eligible):
            initial[time_index] = lo + int(eligible[np.argmax(rank[lo:hi][eligible])])

    prepared["initial_candidates"] = initial
    initial, fallback_times = v173.v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate(frame: pd.DataFrame, config: dict, margin: float, alpha: float) -> dict:
    if float(alpha) == 0.0 and "p_up__raw_model" not in frame.columns:
        stats, _ = v189._simulate(frame, config, margin)
        return stats
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _ranked_prepare(current, alpha)
    try:
        stats, _ = v189._simulate(frame, config, margin)
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    frames = {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }

    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    attached: dict[str, dict[str, pd.DataFrame]] = {}
    for name, frame in frames.items():
        attached[name] = {}
        for kind in MODEL_KINDS:
            attached[name][kind] = _attach(frame, kind, events)

    retry_config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    retry_margin = 0.06

    inner_rows: list[dict] = []
    for kind in MODEL_KINDS:
        for alpha in ALPHAS:
            stats = _simulate(
                attached["validation_first_early"][kind],
                retry_config,
                retry_margin,
                alpha,
            )
            inner_rows.append(
                {
                    "candidate": f"{kind}_rank_a{alpha:.2f}",
                    "kind": kind,
                    "alpha": float(alpha),
                    **_prefix("stats", stats),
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
            "alpha",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_kind = str(selected["kind"])
    selected_alpha = float(selected["alpha"])
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(
            attached[holdout][selected_kind], retry_config, retry_margin, selected_alpha
        )
        baseline = _simulate(
            frames[holdout], retry_config, retry_margin, 0.0
        )
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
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
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    inner["promoted"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v194.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v194.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_kind": selected_kind,
        "selected_alpha": selected_alpha,
        "retry_config": retry_config,
        "retry_margin": retry_margin,
        "outer_guard": guard,
        "zero_five_loss": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
    }
    (RESULTS_DIR / "run_metadata_v194.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m低维模型同槽资产排序探针 V194",
        "",
        "V194只改变同一10m时点内的BTC/ETH候选排序；原始V189 p_correct资格门槛、模型方向、V166容量回退、V189补仓路由和最多5次总尝试均冻结。低维模型每14天因果重训，权重只在最早验证子段选择。",
        f"最早验证选择：`{selected_name}`；候选数：`{len(inner)}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189_any_after2_m0.06'}`。",
        f"外层是否全部做到5次内至少命中：`{'是' if zero_five_loss else '否'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期验证前沿见 `nested_early_frontier_v194.csv`；外层比较见 `nested_outer_comparison_v194.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V194.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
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
