#!/usr/bin/env python3
"""V229: same-slot BTC/ETH relative-return asset ranking on V189.

V229 tests a narrow, capacity-preserving hypothesis that is distinct from the
on-chain proxy rank in V220: if both ordinary BTCUSDT and ETHUSDT candidates
pass the frozen V189 initial gate in the same 10-minute slot, prefer the asset
whose already-completed BTC-vs-ETH relative return supports the model
direction.  The contrarian ranking is included as a negative control.

The feature is causal: for a BTC row ``cross_return_diff_N`` is BTC's prior
N-bar return minus ETH's, and for an ETH row it is the opposite.  Only the
already eligible same-slot asset is re-ranked.  No row is filtered, no model
direction is changed, and the V189 retry/settlement controller remains
frozen: one global order per slot and at most five total attempts.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v229"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
PERIODS = (1, 3, 6, 12, 24, 48)
MODES = ("support", "contrarian")
ORIGINAL_PREPARE = v220.ORIGINAL_PREPARE


def _load_frames() -> dict[str, pd.DataFrame]:
    return v220._load_frames()


def _attach_features(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    """Attach only prior-bar cross-asset return features to each frame."""

    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    features = [f"cross_return_diff_{period}" for period in PERIODS]
    extra = events[["event_time", "symbol", *features]].copy()
    output: dict[str, pd.DataFrame] = {}
    for name, frame in frames.items():
        work = frame.copy()
        work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
        existing = [feature for feature in features if feature in work.columns]
        if existing:
            work = work.drop(columns=existing)
        work = work.merge(
            extra,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        missing = int(work[features].isna().all(axis=1).sum())
        if missing:
            raise RuntimeError(f"cross-return features missing on {name}: {missing}")
        output[name] = work.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output


def _prepare_rank(frame: pd.DataFrame, period: int, mode: str) -> dict:
    """Re-rank only the ordinary same-slot V189 initial candidate pool."""

    prepared = ORIGINAL_PREPARE(frame)
    # Keep V166's single-asset capacity fallback unchanged.  This probe only
    # touches slots where the ordinary V92 pool has both assets available.
    raw = v220.v92._prepare(frame, v220.v162.POLICY)
    raw_initial = raw["initial_candidates"]
    initial = prepared["initial_candidates"].copy()
    context = prepared["context"]
    feature = f"cross_return_diff_{int(period)}"
    changed = 0
    candidate_slots = 0

    for time_index in range(context.n_times):
        if int(raw_initial[time_index]) < 0:
            continue
        choices = v220._initial_eligible(prepared, time_index)
        if len(choices) < 2:
            continue
        lo = int(context.starts[time_index])
        rows = context.frame.iloc[lo + choices]
        values = pd.to_numeric(rows[feature], errors="coerce").to_numpy(dtype=float)
        directions = prepared["base_preds"][lo + choices].astype(int)
        support = (2.0 * directions - 1.0) * values
        if not np.all(np.isfinite(support)):
            continue
        candidate_slots += 1
        scores = prepared["scores"][lo + choices]
        # support: maximize signed relative-return support;
        # contrarian: minimize it. Frozen score is the tie-breaker.
        primary = -support if mode == "support" else support
        order = np.lexsort((-scores, primary))
        ranked_local = int(choices[int(order[0])])
        baseline_local = int(raw_initial[time_index] - lo)
        if ranked_local != baseline_local:
            initial[time_index] = lo + ranked_local
            changed += 1

    prepared["initial_candidates"] = initial
    prepared["cross_return_rank_changes"] = int(changed)
    prepared["cross_return_rank_candidate_slots"] = int(candidate_slots)
    return prepared


def _control(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _candidate(frame: pd.DataFrame, period: int, mode: str) -> tuple[dict, pd.DataFrame]:
    old_prepare = v220.v173.v166._prepare_with_fallback
    v220.v173.v166._prepare_with_fallback = lambda work: _prepare_rank(work, period, mode)
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v220.v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _attach_features(_load_frames())
    candidates = [("control_v189", None, None)] + [
        (f"{mode}_cross{period}_rank", int(period), mode)
        for period in PERIODS
        for mode in MODES
    ]

    inner_rows: list[dict] = []
    for name, period, mode in candidates:
        stats, _ = (
            _control(frames["validation_first_early"])
            if period is None
            else _candidate(frames["validation_first_early"], period, mode)
        )
        inner_rows.append(
            {
                "candidate": name,
                "period": period if period is not None else "none",
                "mode": mode or "none",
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
    selected_period = None if selected["period"] == "none" else int(selected["period"])
    selected_mode = None if selected["mode"] == "none" else str(selected["mode"])

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        candidate_stats, audit = (
            _control(frames[holdout])
            if selected_period is None
            else _candidate(frames[holdout], selected_period, selected_mode)
        )
        baseline_stats, _ = _control(frames[holdout])
        audits[holdout] = audit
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
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v229.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v229.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v229.csv",
            index=False,
            encoding="utf-8-sig",
        )

    rank_changes: dict[str, int] = {}
    candidate_slots: dict[str, int] = {}
    if selected_period is None:
        rank_changes = {name: 0 for name in frames}
        candidate_slots = {name: 0 for name in frames}
    else:
        for name, frame in frames.items():
            prepared = _prepare_rank(frame, selected_period, selected_mode)
            rank_changes[name] = int(prepared["cross_return_rank_changes"])
            candidate_slots[name] = int(prepared["cross_return_rank_candidate_slots"])

    metadata = {
        "features": [f"cross_return_diff_{period}" for period in PERIODS],
        "modes": list(MODES),
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "missing_feature_fallback": "exact V189 choice",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_period": selected_period,
        "selected_mode": selected_mode,
        "rank_changes_by_segment": rank_changes,
        "candidate_slots_by_segment": candidate_slots,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v229.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m BTC/ETH相对收益资产排序探针 V229",
        "",
        "V229冻结V189首单门槛、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只有同槽BTC/ETH普通候选同时合格时，才按已完成的BTC–ETH相对收益选择支持模型方向的资产。反向排序作为负对照，缺失特征完全回退V189。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_selection_frontier_v229.csv`；外层逐战役比较见 `nested_outer_comparison_v229.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V229.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "selected_period": selected_period,
                "selected_mode": selected_mode,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if promote else "baseline_v189",
                "rank_changes_by_segment": rank_changes,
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
