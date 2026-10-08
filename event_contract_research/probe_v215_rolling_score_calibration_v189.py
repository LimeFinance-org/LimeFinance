#!/usr/bin/env python3
"""V215: causal rolling score calibration on the frozen V189 route.

Recent data show a regime-dependent score scale: the recent window has much
higher model ``p_correct`` values without a matching accuracy increase.  This
probe therefore calibrates the *confidence score* from already settled model
outcomes, without changing the model direction or adding new indicators.

The candidate class is deliberately small and declared before the holdouts:
3/7/14 day history, asset-specific/global score bins, and two prior strengths.
Calibration uses ``closed='left'`` so a row's own label and same-time labels
cannot enter its score.  V189's initial selector, cross-asset retry margin,
one-order-per-slot controller, settlement wait, and five-total-attempt limit
are otherwise frozen.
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
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v215"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = (
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
SCORE_BINS = np.asarray([0.50, 0.54, 0.56, 0.58, 0.60, 0.62, 0.66, 1.000001])

# Declared before looking at any outer result.
CONFIGS = tuple(
    {
        "name": f"roll{window}d_{scope}_prior{prior}",
        "window_days": window,
        "scope": scope,
        "prior_strength": prior,
    }
    for window in (3, 7, 14)
    for scope in ("asset", "global")
    for prior in (16, 32)
)


def _load_frames() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    return {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }


def _history_for(frames: dict[str, pd.DataFrame], name: str) -> pd.DataFrame:
    order = (
        "validation_first_early",
        "validation_first_late",
        "validation_second",
        "old_oos",
        "recent",
    )
    index = order.index(name)
    if index == 0:
        return frames[name].iloc[0:0].copy()
    return pd.concat([frames[key] for key in order[:index]], ignore_index=True)


def _raw_columns(frame: pd.DataFrame) -> pd.DataFrame:
    work = frame.copy()
    work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
    work = work.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    p_up = work["p_up__blend_candidate"].astype(float).to_numpy()
    pred = work["predicted_label__blend_candidate"].astype(int).to_numpy()
    score = np.maximum(p_up, 1.0 - p_up)
    work["_raw_p_up"] = p_up
    work["_raw_pred"] = pred
    work["_raw_score"] = score
    work["_raw_correct"] = (pred == work["label"].astype(int).to_numpy()).astype(float)
    work["_score_bin"] = pd.cut(
        work["_raw_score"],
        bins=SCORE_BINS,
        labels=False,
        include_lowest=True,
        right=False,
    )
    return work


def _rolling_calibration(
    frame: pd.DataFrame,
    history: pd.DataFrame,
    config: dict,
) -> pd.DataFrame:
    """Return a frame with a strictly prior, shrunk confidence score."""

    current = _raw_columns(frame)
    previous = _raw_columns(history) if not history.empty else current.iloc[0:0].copy()
    combined = pd.concat([previous, current], ignore_index=True)
    combined = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    group_columns = ["_score_bin"]
    if config["scope"] == "asset":
        group_columns.insert(0, "symbol")

    calibrated = pd.Series(np.nan, index=combined.index, dtype=float)
    window = f"{int(config['window_days'])}D"
    prior = float(config["prior_strength"])
    # Each group has one row per asset/time.  closed='left' excludes the row
    # being calibrated, which also excludes its target label.
    for _, group in combined.groupby(group_columns, dropna=False, sort=False):
        ordered = group.sort_values("event_time")
        indexed = ordered.set_index("event_time")
        correct = indexed["_raw_correct"].astype(float)
        count = correct.rolling(window, closed="left", min_periods=1).count()
        total = correct.rolling(window, closed="left", min_periods=1).sum()
        raw = indexed["_raw_score"].astype(float)
        value = (total + prior * raw) / (count + prior)
        calibrated.loc[ordered.index] = value.to_numpy()

    current = current.copy()
    values = calibrated.iloc[len(previous) :].to_numpy(dtype=float)
    raw_score = current["_raw_score"].to_numpy(dtype=float)
    values = np.where(np.isfinite(values), values, raw_score)
    # A calibration score is a confidence estimate, so keep it in the valid
    # probability range and preserve the original causal direction.
    values = np.clip(values, 0.50, 0.999999)
    pred = current["_raw_pred"].to_numpy(dtype=int)
    current["p_correct__blend_candidate"] = values
    current["p_up__blend_candidate"] = np.where(pred == 1, values, 1.0 - values)
    current["predicted_label__blend_candidate"] = pred
    current["calibrated_score"] = values
    return current.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _prepare_calibrated(frame: pd.DataFrame) -> dict:
    # v92._prepare reads the calibrated columns and therefore recomputes the
    # V93 initial/retry eligibility at the fixed thresholds.
    prepared = v92._prepare(frame, v162.POLICY)
    # V166's high-confidence single-asset fallback is part of V189's frozen
    # initial selector; apply it to the calibrated score as well.
    initial, fallback_times = v173.v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate_candidate(frame: pd.DataFrame, config: dict):
    """Run the exact V189 route with a temporary calibrated prepare hook."""

    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = _prepare_calibrated
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _simulate_control(frame: pd.DataFrame):
    return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    raw_frames = _load_frames()

    calibrated_frames: dict[tuple[str, str], pd.DataFrame] = {}
    for config in CONFIGS:
        for name, frame in raw_frames.items():
            calibrated_frames[(config["name"], name)] = _rolling_calibration(
                frame,
                _history_for(raw_frames, name),
                config,
            )

    inner_rows: list[dict] = []
    control_inner = _simulate_control(raw_frames["validation_first_early"])[0]
    inner_rows.append(
        {
            "candidate": "control_v189",
            "window_days": np.nan,
            "scope": "none",
            "prior_strength": np.nan,
            **_prefix("stats", control_inner),
        }
    )
    for config in CONFIGS:
        stats, _ = _simulate_candidate(
            calibrated_frames[(config["name"], "validation_first_early")], config
        )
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
    selected_config = next(
        (item for item in CONFIGS if item["name"] == selected_name), None
    )

    outer_rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}
    for holdout in HOLDOUTS:
        if selected_config is None:
            candidate_stats, audit = _simulate_control(raw_frames[holdout])
        else:
            candidate_stats, audit = _simulate_candidate(
                calibrated_frames[(selected_name, holdout)], selected_config
            )
        baseline_stats, _ = _simulate_control(raw_frames[holdout])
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
    promote = bool(capacity_ok and no_worse and strict and zero_five_loss)

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v215.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v215.csv", index=False, encoding="utf-8-sig")
    for holdout, audit in audits.items():
        audit.insert(0, "configuration", selected_name)
        audit.to_csv(RESULTS_DIR / f"signal_audit_{holdout}_v215.csv", index=False, encoding="utf-8-sig")

    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "candidate_count_excluding_control": len(CONFIGS),
        "configs": list(CONFIGS),
        "score_bins": SCORE_BINS.tolist(),
        "selection_segment": "validation_first_early",
        "training_is_strictly_prior": True,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if promote else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v215.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m滚动置信度标定探针 V215",
        "",
        "V215冻结V189首单候选、any_after2/margin=0.06补仓、单槽一单、等待结算和最多5次总尝试；只用过去已结算的模型结果对当前 p_correct 做固定分箱收缩标定。",
        f"早期验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；四段五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if promote else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整内层前沿见 `nested_early_frontier_v215.csv`；外层逐战役比较见 `nested_outer_comparison_v215.csv`。",
        "",
        "滚动窗口使用 closed='left'，当前行标签不会参与自身标定；即使外层通过，也不能把历史零失败解释为未来保证。",
    ]
    (RESULTS_DIR / "REPORT_V215.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
