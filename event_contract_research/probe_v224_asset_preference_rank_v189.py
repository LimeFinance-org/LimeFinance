#!/usr/bin/env python3
"""V224: fixed BTC/ETH asset-preference rank inside the V189 initial pool.

This is a deliberately tiny asset-asymmetry control.  If both ordinary
BTCUSDT and ETHUSDT candidates are eligible in the same 10-minute slot, the
candidate may prefer one fixed symbol; the other fixed preference and the
frozen V189 score choice are evaluated together.  It does not remove an
asset, change direction, change the 10-minute label, or alter the retry
controller.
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

import probe_v189_asset_switch_margin as v189  # noqa: E402
import probe_v220_onchain_direction_rank_v189 as v220  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v224"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
PREFERENCES = ("BTCUSDT", "ETHUSDT")
ORIGINAL_PREPARE = v220.ORIGINAL_PREPARE


def _load_frames() -> dict[str, pd.DataFrame]:
    return v220._load_frames()


def _prepare_preference(frame: pd.DataFrame, preferred: str) -> dict:
    prepared = ORIGINAL_PREPARE(frame)
    raw = v220.v92._prepare(frame, v220.v162.POLICY)
    raw_initial = raw["initial_candidates"]
    initial = prepared["initial_candidates"].copy()
    context = prepared["context"]
    changed = 0
    candidate_slots = 0
    for time_index in range(context.n_times):
        if int(raw_initial[time_index]) < 0:
            continue
        choices = v220._initial_eligible(prepared, time_index)
        if len(choices) < 2:
            continue
        lo = int(context.starts[time_index])
        symbols = context.symbols[lo + choices]
        preferred_local = np.flatnonzero(symbols == preferred)
        if len(preferred_local) == 0:
            continue
        candidate_slots += 1
        scores = prepared["scores"][lo + choices]
        selected_local = int(preferred_local[np.argmax(scores[preferred_local])])
        selected_global = lo + int(choices[selected_local])
        if selected_global != int(raw_initial[time_index]):
            initial[time_index] = selected_global
            changed += 1
    prepared["initial_candidates"] = initial
    prepared["asset_preference_changes"] = int(changed)
    prepared["asset_preference_candidate_slots"] = int(candidate_slots)
    return prepared


def _control(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _candidate(frame: pd.DataFrame, preferred: str) -> tuple[dict, pd.DataFrame]:
    old_prepare = v220.v173.v166._prepare_with_fallback
    v220.v173.v166._prepare_with_fallback = lambda work: _prepare_preference(work, preferred)
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v220.v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    candidates = [("control_v189", None)] + [
        (f"prefer_{symbol.lower().replace('usdt', '')}", symbol)
        for symbol in PREFERENCES
    ]

    inner_rows: list[dict] = []
    for name, preferred in candidates:
        stats, _ = (
            _control(frames["validation_first_early"])
            if preferred is None
            else _candidate(frames["validation_first_early"], preferred)
        )
        inner_rows.append(
            {
                "candidate": name,
                "preferred_asset": preferred or "none",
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
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_preference = None if selected["preferred_asset"] == "none" else str(selected["preferred_asset"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate_stats, _ = (
            _control(frames[holdout])
            if selected_preference is None
            else _candidate(frames[holdout], selected_preference)
        )
        baseline_stats, _ = _control(frames[holdout])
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
    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v224.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v224.csv", index=False, encoding="utf-8-sig")

    changes: dict[str, int] = {}
    if selected_preference is not None:
        for name, frame in frames.items():
            prepared = _prepare_preference(frame, selected_preference)
            changes[name] = int(prepared["asset_preference_changes"])
    else:
        changes = {name: 0 for name in frames}

    metadata = {
        "preferences": list(PREFERENCES),
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_preference": selected_preference,
        "asset_preference_changes_by_segment": changes,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v224.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m固定资产偏好排序探针 V224",
        "",
        "V224冻结V189首单门槛、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只有同槽BTC/ETH普通候选同时存在时，才测试固定偏好BTC或ETH，方向与候选资格不变。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_early_frontier_v224.csv`；外层比较见 `nested_outer_comparison_v224.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V224.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "selected_preference": selected_preference,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
                "asset_preference_changes_by_segment": changes,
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
