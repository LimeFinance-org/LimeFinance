#!/usr/bin/env python3
"""V246: nested no-consensus initial candidate frontier on the V189 route.

The frozen V189 entry gate requires the two assets to agree on direction.  A
possible capacity/quality trade-off is to remove that gate for the *initial*
candidate only and raise the two asset-specific score thresholds.  V246
tests a small, predeclared threshold grid with the same V189 retry chooser,
one order per 10m slot, settlement wait and five-total-attempt limit.

Only validation_first_early selects a point.  The other validation half, old
OOS and recent window are blind outer audits.  No candidate is promoted unless
all outer capacity and non-worsening guards pass.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v246"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
BTC_THRESHOLDS = (0.54, 0.58, 0.60, 0.62, 0.64, 0.66, 0.68, 0.70)
ETH_THRESHOLDS = (0.54, 0.58, 0.60, 0.62, 0.64, 0.66, 0.68, 0.70)


def _prepare_no_consensus(frame: pd.DataFrame, btc: float, eth: float) -> dict:
    policy = v201._policy(btc, eth)
    old_gate = v92.GATE
    try:
        # v92._prepare reads this module-level gate when constructing the
        # initial candidate array.  Retry selection remains V189's original
        # same-direction gate inside the frozen chooser.
        v92.GATE = "none"
        return v92._prepare(frame, policy)
    finally:
        v92.GATE = old_gate


def _simulate(frame: pd.DataFrame, btc: float, eth: float) -> dict:
    config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    old_prepare = v173.v166._prepare_with_fallback

    def prepare(current: pd.DataFrame) -> dict:
        return _prepare_no_consensus(current, btc, eth)

    v173.v166._prepare_with_fallback = prepare
    try:
        stats, _ = v189._simulate(frame, config, 0.06)
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = v201._frames()
    rows: list[dict] = []

    for btc in BTC_THRESHOLDS:
        for eth in ETH_THRESHOLDS:
            row = {"btc_threshold": btc, "eth_threshold": eth}
            for segment, frame in frames.items():
                row.update(_prefix(segment, _simulate(frame, btc, eth)))
            rows.append(row)
    frontier = pd.DataFrame(rows)

    capacity_columns = [f"{name}_initial_signals_per_day" for name in HOLDOUTS]
    failure_columns = [f"{name}_failed_campaigns" for name in HOLDOUTS]
    incomplete_columns = [f"{name}_incomplete_campaigns" for name in HOLDOUTS]
    first_columns = [f"{name}_first_accuracy" for name in HOLDOUTS]
    frontier["capacity_ok_all_holdouts"] = frontier[capacity_columns].ge(TARGET_INITIAL_PER_DAY).all(axis=1).astype(int)
    frontier["zero_five_loss_all_holdouts"] = frontier[failure_columns].eq(0).all(axis=1).astype(int)
    frontier["worst_failed_campaigns"] = frontier[failure_columns].max(axis=1)
    frontier["sum_failed_campaigns"] = frontier[failure_columns].sum(axis=1)
    frontier["min_initial_signals_per_day"] = frontier[capacity_columns].min(axis=1)
    frontier["min_first_accuracy"] = frontier[first_columns].min(axis=1)
    frontier["max_first_accuracy"] = frontier[first_columns].max(axis=1)

    # Inner selection is chronological and does not inspect the outer rows.
    inner = frontier[frontier["validation_first_early_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    if inner.empty:
        inner = frontier.copy()
    inner["inner_failed_campaigns"] = inner["validation_first_early_failed_campaigns"]
    inner["inner_incomplete_campaigns"] = inner["validation_first_early_incomplete_campaigns"]
    selected = inner.sort_values(
        [
            "inner_failed_campaigns",
            "inner_incomplete_campaigns",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
            "btc_threshold",
            "eth_threshold",
        ],
        ascending=[True, True, False, False, True, True],
    ).iloc[0]
    selected_btc = float(selected["btc_threshold"])
    selected_eth = float(selected["eth_threshold"])

    baseline_rows: list[dict] = []
    candidate_rows: list[dict] = []
    baseline_config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    for holdout in HOLDOUTS:
        candidate = _simulate(frames[holdout], selected_btc, selected_eth)
        baseline = v189._simulate(frames[holdout], baseline_config, 0.06)[0]
        candidate_rows.append({"holdout": holdout, **_prefix("candidate", candidate), **_prefix("baseline_v189", baseline)})
        baseline_rows.append({"holdout": holdout, **_prefix("baseline_v189", baseline)})
    outer = pd.DataFrame(candidate_rows)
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

    frontier["selected_on_early_validation"] = (
        frontier["btc_threshold"].eq(selected_btc) & frontier["eth_threshold"].eq(selected_eth)
    ).astype(int)
    frontier["outer_guard"] = int(guard)
    frontier["capacity_ok_all_holdouts"] = frontier[capacity_columns].ge(TARGET_INITIAL_PER_DAY).all(axis=1).astype(int)
    outer.insert(0, "candidate", f"no_consensus_btc{selected_btc:.2f}_eth{selected_eth:.2f}")
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)

    frontier.to_csv(RESULTS_DIR / "no_consensus_threshold_frontier_v246.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v246.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "initial_gate": "none",
        "retry_gate": "frozen V189 same-direction chooser",
        "btc_thresholds": list(BTC_THRESHOLDS),
        "eth_thresholds": list(ETH_THRESHOLDS),
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_btc_threshold": selected_btc,
        "selected_eth_threshold": selected_eth,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": bool(guard),
    }
    (RESULTS_DIR / "run_metadata_v246.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m无同向共识首单门槛前沿 V246",
        "",
        "V246只移除首单同向共识门，按BTC/ETH分别抬高p_correct门槛；V189补仓、单槽一单、等待结算和最多5次总尝试冻结。",
        f"早期验证选择：BTC=`{selected_btc:.2f}`、ETH=`{selected_eth:.2f}`；外层保护：`{'PASS' if guard else 'FAIL'}`；五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整网格见 `no_consensus_threshold_frontier_v246.csv`；外层比较见 `nested_outer_comparison_v246.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V246.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_btc_threshold": selected_btc,
                "selected_eth_threshold": selected_eth,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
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
