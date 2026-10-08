#!/usr/bin/env python3
"""V218: causal trailing 10m range-shock veto on the frozen V189 route.

Only a generic, label-free current-bar range state is tested.  When the
selected initial row is above its asset's trailing range quantile, the slot is
allowed to choose the other raw-eligible same-direction asset; otherwise the
original V189 initial/fallback candidate is retained.  Retry candidates and
all five-attempt semantics stay frozen.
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
import probe_v214_initial_cross_conflict_flip_v189 as v214  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v218"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
FEATURE = "tech_range"
CONFIGS = tuple(
    {
        "name": f"range_q{int(q * 100)}_w{days}d",
        "quantile": q,
        "window_days": days,
    }
    for q in (0.90, 0.95)
    for days in (2, 4, 7)
)
ORIGINAL_PREPARE = v173.v166._prepare_with_fallback


def _load_frames() -> dict[str, pd.DataFrame]:
    return v214._load_frames()


def _attach_range(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    extra = events[["event_time", "symbol", FEATURE]].copy()
    order = ("validation_first_early", "validation_first_late", "validation_second", "old_oos", "recent")
    combined = pd.concat([frames[name] for name in order], ignore_index=True)
    combined["event_time"] = pd.to_datetime(combined["event_time"], utc=True)
    combined = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    combined = combined.merge(extra, on=["event_time", "symbol"], how="left", validate="one_to_one")
    if combined[FEATURE].isna().all():
        raise RuntimeError(f"missing {FEATURE}")
    output: dict[str, pd.DataFrame] = {}
    for config in CONFIGS:
        work = combined.copy()
        grouped = work.groupby("symbol", sort=False)[FEATURE]
        # Row-count windows are valid here because each asset has one regular
        # 10m row per timestamp.  shift(1) is the explicit as-of boundary.
        threshold = grouped.transform(
            lambda series: series.shift(1).rolling(
                int(config["window_days"] * 144), min_periods=72
            ).quantile(float(config["quantile"]))
        )
        work["range_veto"] = pd.to_numeric(work[FEATURE], errors="coerce").gt(threshold).fillna(False)
        for name in order:
            lo = frames[name]["event_time"].min()
            hi = frames[name]["event_time"].max()
            piece = work[(work["event_time"] >= lo) & (work["event_time"] <= hi)].copy()
            output[(config["name"], name)] = piece.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output


def _prepare_range(frame: pd.DataFrame) -> dict:
    prepared = ORIGINAL_PREPARE(frame)
    context = prepared["context"]
    raw_scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    veto = context.frame["range_veto"].astype(bool).to_numpy()
    initial = prepared["initial_candidates"].copy()
    policy = v162.POLICY
    thresholds = policy["initial_thresholds"]
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray([float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float)
        for adjustment in policy["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(adjustment["delta"])
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(raw_scores[lo:hi])
            & (raw_scores[lo:hi] >= row_thresholds)
            & ~veto[lo:hi]
        )
        if len(eligible):
            initial[time_index] = lo + int(eligible[np.argmax(raw_scores[lo:hi][eligible])])
        elif int(initial[time_index]) >= 0 and veto[int(initial[time_index])]:
            initial[time_index] = -1
    prepared["initial_candidates"] = initial
    return prepared


def _simulate_candidate(frame: pd.DataFrame):
    old = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = _prepare_range
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old


def _control(frame: pd.DataFrame):
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    candidates = _attach_range(frames)
    inner_rows = []
    control_stats, _ = _control(frames["validation_first_early"])
    inner_rows.append({"candidate": "control_v189", **_prefix("stats", control_stats)})
    for config in CONFIGS:
        stats, _ = _simulate_candidate(candidates[(config["name"], "validation_first_early")])
        inner_rows.append({"candidate": config["name"], **config, **_prefix("stats", stats)})
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day", "candidate"],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    outer_rows = []
    audits = {}
    for holdout in HOLDOUTS:
        if selected_name == "control_v189":
            candidate_stats, audit = _control(frames[holdout])
        else:
            candidate_stats, audit = _simulate_candidate(candidates[(selected_name, holdout)])
        baseline_stats, _ = _control(frames[holdout])
        audits[holdout] = audit
        outer_rows.append({"candidate": selected_name, "holdout": holdout, **_prefix("candidate", candidate_stats), **_prefix("baseline_v189", baseline_stats)})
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
    zero = bool(outer["candidate_failed_campaigns"].eq(0).all())
    guard = bool(capacity_ok and no_worse and strict)
    promote = bool(guard and zero)
    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v218.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v218.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.insert(0, "configuration", selected_name)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v218.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "feature": FEATURE,
        "configs": list(CONFIGS),
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v218.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 严格10m波动冲击过滤探针 V218",
        "",
        "V218冻结V189首单模型、门槛、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只对当前已完成10m柱的 range 相对过去分位数做无标签初始过滤。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_early_frontier_v218.csv`；外层逐战役比较见 `nested_outer_comparison_v218.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V218.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_candidate": selected_name, "outer_guard": guard, "zero_five_loss_on_outer": zero, "promoted": selected_name if promote else "baseline_v189", "outer": outer.to_dict(orient="records")}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
