#!/usr/bin/env python3
"""V230: causal cross-return support for V189's post-loss asset switch.

V189 freezes the initial selector and, after two settled losses, considers the
other asset when its score is close enough to the current candidate.  V230
keeps that exact eligibility and score-margin rule, but adds one small
decision: when both the current candidate and the alternate have a completed
BTC-vs-ETH relative-return feature, use the alternate only when its signed
relative-return support is at least as favorable as the current candidate.
The contrarian rule is included as a negative control.

The feature is strictly prior market data.  The controller still has one
global order per 10-minute slot, waits for settlement, and has five total
attempts (four top-ups) per campaign.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v230"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
PERIODS = (1, 3, 6, 12, 24, 48)
MODES = ("support", "contrarian")


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v173.v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }


def _attach_features(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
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


def _support(prepared: dict, row_index: int, period: int) -> float:
    feature = f"cross_return_diff_{int(period)}"
    value = pd.to_numeric(
        prepared["context"].frame.iloc[int(row_index)][feature], errors="coerce"
    )
    direction = int(prepared["base_preds"][int(row_index)])
    if not np.isfinite(value):
        return float("nan")
    return float((2.0 * direction - 1.0) * value)


def _chooser(period: int, mode: str):
    """Return a V189-compatible chooser with a support-aware switch gate."""

    def choose(prepared, time_index, action, previous_direction, previous_symbol):
        current = v173.v167._choose_with_opposite_fallback(
            prepared,
            time_index,
            "current",
            previous_direction,
            previous_symbol,
        )
        if action == "current":
            return current

        context = prepared["context"]
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        symbols = context.symbols[lo:hi]
        base_preds = prepared["base_preds"][lo:hi]
        scores = prepared["scores"][lo:hi]
        gate = context.gate_mask("blend_candidate", "symbol_same_direction")[lo:hi]
        eligible = (
            gate
            & (symbols != previous_symbol)
            & (base_preds == int(previous_direction))
            & np.isfinite(scores)
            & (scores >= v173.v162.RETRY_THRESHOLD)
        )
        choices = np.flatnonzero(eligible)
        if len(choices) == 0:
            return current
        alternate = lo + int(choices[np.argmax(scores[choices])])
        alternate_score = float(prepared["scores"][alternate])
        current_score = (
            float(prepared["scores"][current]) if current >= 0 else float("-inf")
        )
        # First apply the exact frozen V189 score-margin protection.
        if alternate_score + RETRY_MARGIN < current_score:
            return current

        # If either row lacks the feature, preserve the exact V189 choice.
        alternate_support = _support(prepared, alternate, period)
        current_support = _support(prepared, current, period) if current >= 0 else float("nan")
        if not (np.isfinite(alternate_support) and np.isfinite(current_support)):
            return v173.v167._choose_with_opposite_fallback(
                prepared,
                time_index,
                action,
                previous_direction,
                previous_symbol,
            )
        if mode == "support":
            prefer_alternate = alternate_support >= current_support
        else:
            prefer_alternate = alternate_support <= current_support
        return alternate if prefer_alternate else current

    return choose


def _simulate(frame: pd.DataFrame, period: int | None, mode: str | None):
    if period is None:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    old_chooser = v189._chooser
    v189._chooser = lambda config, margin: _chooser(int(period), str(mode))
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v189._chooser = old_chooser


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _attach_features(_load_frames())
    candidates = [("control_v189", None, None)] + [
        (f"{mode}_retry_cross{period}", int(period), mode)
        for period in PERIODS
        for mode in MODES
    ]

    inner_rows: list[dict] = []
    for name, period, mode in candidates:
        stats, _ = _simulate(frames["validation_first_early"], period, mode)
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
        candidate_stats, audit = _simulate(frames[holdout], selected_period, selected_mode)
        baseline_stats, _ = _simulate(frames[holdout], None, None)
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
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v230.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v230.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        output = audit.copy()
        output.insert(0, "configuration", selected_name)
        output.to_csv(
            RESULTS_DIR / f"signal_audit_{holdout}_v230.csv",
            index=False,
            encoding="utf-8-sig",
        )

    metadata = {
        "features": [f"cross_return_diff_{period}" for period in PERIODS],
        "modes": list(MODES),
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "same_score_margin_as_v189": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "selected_period": selected_period,
        "selected_mode": selected_mode,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v230.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m补仓相对收益支持度切换探针 V230",
        "",
        "V230冻结V189首单、any_after2/margin=0.06资产切换资格、单槽一单、等待结算和最多5次总尝试；只在V189已经允许的补仓切换位置，用已完成BTC–ETH相对收益比较当前候选和另一资产。反向比较作为负对照，特征缺失完全回退V189。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期前沿见 `nested_selection_frontier_v230.csv`；外层逐战役比较见 `nested_outer_comparison_v230.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V230.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
