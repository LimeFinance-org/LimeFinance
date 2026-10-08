#!/usr/bin/env python3
"""V216: use V215's causal calibration only as an initial same-slot rank.

Raw V189 eligibility and all retry scores remain unchanged.  Within an
eligible same-direction BTC/ETH pair, the candidate with the larger strictly
prior calibrated reliability is selected.  This isolates asset choice from
threshold/campaign effects and keeps the 12-combination V215 calibration
frontier unchanged.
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
import probe_v215_rolling_score_calibration_v189 as v215  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v216"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
ORIGINAL_PREPARE = v173.v166._prepare_with_fallback


def _initial_rank_prepare(frame: pd.DataFrame) -> dict:
    # Reconstruct a raw-score frame.  V215's calibrated p_correct must not
    # affect the V189 threshold or any later retry candidate.
    work = frame.copy().sort_values(["event_time", "symbol"]).reset_index(drop=True)
    raw_p_up = work["_raw_p_up"].astype(float).to_numpy()
    raw_score = work["_raw_score"].astype(float).to_numpy()
    raw_pred = work["_raw_pred"].astype(int).to_numpy()
    work["p_up__blend_candidate"] = raw_p_up
    work["p_correct__blend_candidate"] = raw_score
    work["predicted_label__blend_candidate"] = raw_pred
    prepared = ORIGINAL_PREPARE(work)
    context = prepared["context"]
    calibrated = work["calibrated_score"].astype(float).to_numpy()
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    symbols = context.symbols
    initial = prepared["initial_candidates"].copy()
    policy = v162.POLICY
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    thresholds = policy["initial_thresholds"]
    adjustments = tuple(policy["adjustments"])
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(raw_score[lo:hi])
            & (raw_score[lo:hi] >= row_thresholds)
            & np.isfinite(calibrated[lo:hi])
        )
        if len(eligible):
            local = eligible[np.lexsort((symbols[lo:hi][eligible], raw_score[lo:hi][eligible], calibrated[lo:hi][eligible]))[-1]]
            initial[time_index] = lo + int(local)
    prepared["initial_candidates"] = initial
    # The prepared score/p_up arrays are raw because retries must be exactly
    # V189's original route.
    return prepared


def _simulate_rank(frame: pd.DataFrame):
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = _initial_rank_prepare
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _control(frame: pd.DataFrame):
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    raw = v215._load_frames()
    calibrated: dict[tuple[str, str], pd.DataFrame] = {}
    for config in v215.CONFIGS:
        for name, frame in raw.items():
            calibrated[(config["name"], name)] = v215._rolling_calibration(
                frame, v215._history_for(raw, name), config
            )

    inner_rows = []
    control_stats, _ = _control(raw["validation_first_early"])
    inner_rows.append({"candidate": "control_v189", **_prefix("stats", control_stats)})
    for config in v215.CONFIGS:
        stats, _ = _simulate_rank(calibrated[(config["name"], "validation_first_early")])
        inner_rows.append(
            {
                "candidate": config["name"],
                "window_days": config["window_days"],
                "scope": config["scope"],
                "prior_strength": config["prior_strength"],
                **_prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day", "candidate"],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_config = next((c for c in v215.CONFIGS if c["name"] == selected_name), None)

    outer_rows = []
    audits = {}
    for holdout in HOLDOUTS:
        if selected_config is None:
            candidate_stats, audit = _control(raw[holdout])
        else:
            candidate_stats, audit = _simulate_rank(calibrated[(selected_name, holdout)])
        baseline_stats, _ = _control(raw[holdout])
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
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v216.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v216.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.insert(0, "configuration", selected_name)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v216.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "ranking_only": True,
        "raw_thresholds_and_retry_scores_frozen": True,
        "configs": list(v215.CONFIGS),
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v216.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 严格10m滚动置信度同槽排序探针 V216",
        "",
        "V216只把V215的严格因果标定用于同一10m槽内BTC/ETH候选排序；V189原始门槛、方向、补仓分数、跨资产路由、结算等待和最多5次总尝试全部冻结。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_early_frontier_v216.csv`；外层逐战役比较见 `nested_outer_comparison_v216.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V216.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_candidate": selected_name, "outer_guard": guard, "zero_five_loss_on_outer": zero, "promoted": selected_name if promote else "baseline_v189", "outer": outer.to_dict(orient="records")}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
