#!/usr/bin/env python3
"""V219: skip only slots where both BTC and ETH have range shocks."""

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
import probe_v218_range_shock_filter_v189 as v218  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v219"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
ORIGINAL_PREPARE = v218.ORIGINAL_PREPARE


def _prepare_pair(frame: pd.DataFrame) -> dict:
    prepared = ORIGINAL_PREPARE(frame)
    context = prepared["context"]
    veto = context.frame["range_veto"].astype(bool).to_numpy()
    initial = prepared["initial_candidates"].copy()
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        # The candidate frame is exactly the two-asset clock.  Require both
        # assets to be present and extreme before suppressing the slot.
        if hi - lo == 2 and bool(veto[lo:hi].all()):
            initial[time_index] = -1
    prepared["initial_candidates"] = initial
    return prepared


def _candidate(frame: pd.DataFrame):
    old = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = _prepare_pair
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
    frames = v218._load_frames()
    candidates = v218._attach_range(frames)
    inner_rows = []
    control, _ = _control(frames["validation_first_early"])
    inner_rows.append({"candidate": "control_v189", **_prefix("stats", control)})
    for config in v218.CONFIGS:
        stats, _ = _candidate(candidates[(config["name"], "validation_first_early")])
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
            candidate_stats, audit = _candidate(candidates[(selected_name, holdout)])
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
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v219.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v219.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.insert(0, "configuration", selected_name)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v219.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "filter": "both BTCUSDT and ETHUSDT range_veto in the same 10m slot",
        "configs": list(v218.CONFIGS),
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
    (RESULTS_DIR / "run_metadata_v219.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    report = [
        "# 严格10m双资产共同波动冲击探针 V219",
        "",
        "V219冻结V189首单模型、门槛、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只有同一槽 BTC 与 ETH 同时超过各自 trailing range 分位数时才跳过初始信号。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_early_frontier_v219.csv`；外层逐战役比较见 `nested_outer_comparison_v219.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V219.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(json.dumps({"status": "PASS", "selected_candidate": selected_name, "outer_guard": guard, "zero_five_loss_on_outer": zero, "promoted": selected_name if promote else "baseline_v189", "outer": outer.to_dict(orient="records")}, ensure_ascii=False, default=str), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
