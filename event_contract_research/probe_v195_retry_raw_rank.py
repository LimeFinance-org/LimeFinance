#!/usr/bin/env python3
"""V195: causal low-dimensional ranking only after a settled loss.

V194 changed same-slot initial asset ranking and did not produce a stable
holdout gain.  V195 freezes the initial V189 selector and changes only the
choice among already-qualified retry candidates after settlement.  It keeps
the V189 ``any_after2`` route and margin, using a compact raw 10m model only
as a small secondary rank score.  No new direction, threshold, signal slot or
attempt is created.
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


RESULTS_DIR = MODULE_DIR / "results_v195"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
MODEL_KIND = "logit"
ALPHAS = (0.00, 0.05, 0.10, 0.15, 0.20, 0.25)


def _attach(frame: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    start = pd.Timestamp(frame["event_time"].min())
    end = pd.Timestamp(frame["event_time"].max()) + pd.Timedelta(minutes=10)
    raw = v193._raw_predictions(events, start, end, MODEL_KIND)
    return v193._attach_raw(frame, raw)


def _rank_scores(prepared: dict) -> np.ndarray:
    context = prepared["context"]
    base_preds = prepared["base_preds"]
    raw_p = context.frame["p_up__raw_model"].astype(float).to_numpy()
    return np.where(base_preds == 1, raw_p, 1.0 - raw_p)


def _current_ranked(
    prepared: dict,
    time_index: int,
    previous_direction: int,
    previous_symbol: str,
    alpha: float,
    allow_fallback: bool = True,
) -> int:
    context = prepared["context"]
    lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
    scores = prepared["scores"]
    base_preds = prepared["base_preds"]
    rank_raw = _rank_scores(prepared)
    rank = (1.0 - float(alpha)) * scores + float(alpha) * rank_raw
    symbols = context.symbols[lo:hi]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
    eligible = (
        gate
        & np.isfinite(scores[lo:hi])
        & (scores[lo:hi] >= v173.v162.RETRY_THRESHOLD)
        & np.isfinite(rank[lo:hi])
    )
    choices = np.flatnonzero(eligible)
    if len(choices):
        return lo + int(choices[np.argmax(rank[lo:hi][choices])])
    if not allow_fallback:
        return -1
    # Preserve V167's exact opposite-direction fallback if no current
    # direction candidate exists.
    return int(
        v173.v167._choose_with_opposite_fallback(
            prepared, time_index, "current", previous_direction, previous_symbol
        )
    )


def _chooser_factory(alpha: float, margin: float):
    def choose(prepared, time_index, action, previous_direction, previous_symbol):
        if action == "current":
            return _current_ranked(
                prepared, time_index, previous_direction, previous_symbol, alpha
            )
        if action != "alternate_margin":
            raise ValueError(action)

        context = prepared["context"]
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        scores = prepared["scores"]
        base_preds = prepared["base_preds"]
        symbols = context.symbols[lo:hi]
        rank_raw = _rank_scores(prepared)
        rank = (1.0 - float(alpha)) * scores + float(alpha) * rank_raw
        gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
        alternate = (
            gate
            & (symbols != str(previous_symbol))
            & (base_preds[lo:hi] == int(previous_direction))
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= v173.v162.RETRY_THRESHOLD)
            & np.isfinite(rank[lo:hi])
        )
        choices = np.flatnonzero(alternate)
        if len(choices) == 0:
            return _current_ranked(
                prepared, time_index, previous_direction, previous_symbol, alpha
            )
        alternate_local = int(choices[np.argmax(rank[lo:hi][choices])])
        alternate_index = lo + alternate_local
        alternate_score = float(rank[lo + alternate_local])
        current_same = _current_ranked(
            prepared,
            time_index,
            previous_direction,
            previous_symbol,
            alpha,
            allow_fallback=False,
        )
        current_score = (
            float(rank[current_same])
            if lo <= current_same < hi
            else float("-inf")
        )
        if alternate_score + float(margin) >= current_score:
            return alternate_index
        return _current_ranked(
            prepared, time_index, previous_direction, previous_symbol, alpha
        )

    return choose


def _simulate(frame: pd.DataFrame, config: dict, margin: float, alpha: float) -> dict:
    if float(alpha) == 0.0 and "p_up__raw_model" not in frame.columns:
        stats, _ = v189._simulate(frame, config, margin)
        return stats
    old_chooser = v189._chooser
    v189._chooser = lambda _config, route_margin: _chooser_factory(alpha, route_margin)
    try:
        stats, _ = v189._simulate(frame, config, margin)
        return stats
    finally:
        v189._chooser = old_chooser


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    base = v173._load_segments()
    early, late = v92._split_validation(base["validation_first"])
    frames = {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": base["validation_second"],
        "old_oos": base["old_oos"],
        "recent": base["recent"],
    }
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    attached = {name: _attach(frame, events) for name, frame in frames.items()}

    config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    margin = 0.06
    inner_rows: list[dict] = []
    for alpha in ALPHAS:
        stats = _simulate(attached["validation_first_early"], config, margin, alpha)
        inner_rows.append(
            {
                "candidate": f"retry_raw_rank_a{alpha:.2f}",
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
    selected_alpha = float(selected["alpha"])
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(attached[holdout], config, margin, selected_alpha)
        baseline = _simulate(frames[holdout], config, margin, 0.0)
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
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v195.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v195.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "model_kind": MODEL_KIND,
        "alphas": list(ALPHAS),
        "selected_candidate": selected_name,
        "selected_alpha": selected_alpha,
        "retry_config": config,
        "retry_margin": margin,
        "outer_guard": guard,
        "zero_five_loss": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
    }
    (RESULTS_DIR / "run_metadata_v195.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m补仓阶段低维模型排序探针 V195",
        "",
        "V195冻结首单，只有上一笔结算为错误后，才在V189已合格的当前/跨资产同向补仓候选中使用低维模型做二级排序；方向、门槛、等待结算、单槽一单和最多5次总尝试均未改变。",
        f"最早验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189_any_after2_m0.06'}`。",
        f"外层是否全部做到5次内至少命中：`{'是' if zero_five_loss else '否'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期验证前沿见 `nested_early_frontier_v195.csv`；外层比较见 `nested_outer_comparison_v195.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V195.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
