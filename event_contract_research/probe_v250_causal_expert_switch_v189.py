#!/usr/bin/env python3
"""V250: causal selection between two predeclared 10m model experts.

The remaining V189 failures are mostly direction errors, so V250 tests a
small model-regime hypothesis instead of another retry permutation.  The two
experts are the existing 14-day and 60-day rolling HistGB/LGBM blends.  At
each current 10m row, a selector may choose the expert with the better
strictly-prior rolling correctness estimate, with a strong 50% prior.  The
selector is per-asset or global and uses only a predeclared 7/14-day window.

All execution semantics remain frozen: one global order per 10m slot, wait
for settlement, V189's asset/retry route, initial stake plus at most four
top-ups (five total attempts).  Selection is made on validation_first_early;
the other windows are blind holdouts.  This is an audit, not an automatic
promotion.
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
import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v250"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")
SEGMENT_ORDER = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
EXPERTS = ("blend14", "blend60")
CONFIGS = tuple(
    {
        "name": f"{scope}_roll{window}d_prior{prior}",
        "scope": scope,
        "window_days": window,
        "prior_strength": prior,
    }
    for scope in ("asset", "global")
    for window in (7, 14)
    for prior in (16, 32)
)


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _blend60_components(base: pd.DataFrame, components: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = base.copy()
    keep = components[keys + [
        "p_up__dyn_hist_60d14",
        "p_up__dyn_lgbm_60d14",
    ]].copy()
    output = output.merge(keep, on=keys, how="left", validate="one_to_one")
    output["p_up__blend60"] = (
        0.75 * output["p_up__dyn_hist_60d14"].astype(float)
        + 0.25 * output["p_up__dyn_lgbm_60d14"].astype(float)
    )
    output["p_correct__blend60"] = np.maximum(
        output["p_up__blend60"], 1.0 - output["p_up__blend60"]
    )
    output["predicted_label__blend60"] = (output["p_up__blend60"] >= 0.5).astype(int)
    output["p_up__blend14"] = output["p_up__blend_candidate"].astype(float)
    output["p_correct__blend14"] = output["p_correct__blend_candidate"].astype(float)
    output["predicted_label__blend14"] = output["predicted_label__blend_candidate"].astype(int)
    return _utc(output)


def _recent_blend60(base: pd.DataFrame) -> pd.DataFrame:
    """Build recent 60-day predictions with the same causal V62 estimator."""
    events = v94._build_events()
    start = pd.Timestamp(base["event_time"].min())
    end = pd.Timestamp(base["event_time"].max()) + pd.Timedelta(minutes=10)
    hist = v62._dynamic_predictions(events, v21.FEATURE_COLUMNS, start, end, "hist", 60)
    lgbm = v62._dynamic_predictions(events, v21.FEATURE_COLUMNS, start, end, "lgbm", 60)
    keys = ["event_time", "symbol"]
    components = hist[keys + ["p_up"]].rename(columns={"p_up": "p_up__dyn_hist_60d14"}).merge(
        lgbm[keys + ["p_up"]].rename(columns={"p_up": "p_up__dyn_lgbm_60d14"}),
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    return _blend60_components(base, components)


def _load_frames() -> dict[str, pd.DataFrame]:
    base_frames = v173._load_segments()
    early, late = v92._split_validation(base_frames["validation_first"])
    frames = {
        "validation_first_early": _utc(early),
        "validation_first_late": _utc(late),
        "validation_second": _utc(base_frames["validation_second"]),
        "old_oos": _utc(base_frames["old_oos"]),
        "recent": _utc(base_frames["recent"]),
    }

    for segment in SEGMENT_ORDER[:-1]:
        source = "validation" if segment.startswith("validation") else "oos"
        path = v62.RESULTS_DIR / f"predictions_{source}_dyn_hist_60d14.csv"
        lgbm_path = v62.RESULTS_DIR / f"predictions_{source}_dyn_lgbm_60d14.csv"
        hist = pd.read_csv(path, parse_dates=["event_time"])
        lgbm = pd.read_csv(lgbm_path, parse_dates=["event_time"])
        components = hist[["event_time", "symbol", "p_up__dyn_hist_60d14"]].merge(
            lgbm[["event_time", "symbol", "p_up__dyn_lgbm_60d14"]],
            on=["event_time", "symbol"],
            how="inner",
            validate="one_to_one",
        )
        frames[segment] = _blend60_components(frames[segment], components)
    frames["recent"] = _recent_blend60(frames["recent"])
    return frames


def _rolling_reliability(
    combined: pd.DataFrame,
    expert: str,
    config: dict,
) -> pd.Series:
    prediction = combined[f"predicted_label__{expert}"].astype(int)
    correct = (prediction == combined["label"].astype(int)).astype(float)
    result = pd.Series(np.nan, index=combined.index, dtype=float)
    group_columns = ["symbol"] if config["scope"] == "asset" else []
    groups = combined.groupby(group_columns, sort=False) if group_columns else [("global", combined)]
    for _, group in groups:
        ordered = group.sort_values(["event_time", "symbol"])
        indexed = ordered.set_index("event_time")
        prior_correct = correct.loc[ordered.index].set_axis(indexed.index)
        count = prior_correct.rolling(
            f"{int(config['window_days'])}D", closed="left", min_periods=1
        ).count()
        total = prior_correct.rolling(
            f"{int(config['window_days'])}D", closed="left", min_periods=1
        ).sum()
        prior = float(config["prior_strength"])
        reliability = (total + prior * 0.5) / (count + prior)
        result.loc[ordered.index] = reliability.to_numpy()
    return result


def _apply_selector(
    frame: pd.DataFrame,
    history: pd.DataFrame,
    config: dict,
) -> pd.DataFrame:
    current = _utc(frame).copy()
    current["__current_row"] = np.arange(len(current), dtype=int)
    previous = _utc(history).copy()
    previous["__current_row"] = -1
    combined = pd.concat([previous, current], ignore_index=True, sort=False)
    combined = combined.sort_values(["event_time", "symbol"]).reset_index(drop=True)

    reliabilities = {
        expert: _rolling_reliability(combined, expert, config) for expert in EXPERTS
    }
    baseline = reliabilities["blend14"].to_numpy(dtype=float)
    alternative = reliabilities["blend60"].to_numpy(dtype=float)
    # Ties stay with the current V189 14-day expert.  This makes the selector
    # deterministic and prevents tiny numerical fluctuations from switching.
    selected = np.where(
        np.isfinite(alternative) & (alternative > baseline + 1e-12), "blend60", "blend14"
    )
    combined["selected_expert"] = selected
    for field in ("p_up", "p_correct", "predicted_label"):
        combined[f"{field}__blend_selected"] = np.where(
            combined["selected_expert"].eq("blend60"),
            combined[f"{field}__blend60"],
            combined[f"{field}__blend14"],
        )
    selected_rows = combined[combined["__current_row"].ge(0)].copy()
    selected_rows = selected_rows.sort_values("__current_row")
    output = frame.copy().sort_values(["event_time", "symbol"]).reset_index(drop=True)
    output["p_up__blend_candidate"] = selected_rows["p_up__blend_selected"].to_numpy()
    output["p_correct__blend_candidate"] = selected_rows["p_correct__blend_selected"].to_numpy()
    output["predicted_label__blend_candidate"] = selected_rows["predicted_label__blend_selected"].astype(int).to_numpy()
    output["selected_expert"] = selected_rows["selected_expert"].to_numpy()
    return output


def _prepare(frame: pd.DataFrame, history: pd.DataFrame, config: dict) -> dict:
    selected = _apply_selector(frame, history, config)
    prepared = v92._prepare(selected, v162.POLICY)
    initial, fallback_times = v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate(frame: pd.DataFrame, history: pd.DataFrame, config: dict):
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _prepare(current, history, config)
    try:
        route_config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
        return v189._simulate(frame, route_config, 0.06)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_frames()
    histories: dict[str, pd.DataFrame] = {}
    previous: list[pd.DataFrame] = []
    for segment in SEGMENT_ORDER:
        histories[segment] = pd.concat(previous, ignore_index=True) if previous else frames[segment].iloc[0:0].copy()
        previous.append(frames[segment])

    rows: list[dict] = []
    for config in CONFIGS:
        row = {"candidate": config["name"], **config}
        for segment in SEGMENT_ORDER:
            stats, _ = _simulate(frames[segment], histories[segment], config)
            row.update(_prefix(segment, stats))
        rows.append(row)

    baseline_config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    frontier = pd.DataFrame(rows)
    capacity_cols = [f"{name}_initial_signals_per_day" for name in HOLDOUTS]
    failure_cols = [f"{name}_failed_campaigns" for name in HOLDOUTS]
    frontier["capacity_ok_all_holdouts"] = frontier[capacity_cols].ge(TARGET_INITIAL_PER_DAY).all(axis=1).astype(int)
    frontier["zero_five_loss_all_holdouts"] = frontier[failure_cols].eq(0).all(axis=1).astype(int)
    frontier["worst_failed_campaigns"] = frontier[failure_cols].max(axis=1)
    frontier["sum_failed_campaigns"] = frontier[failure_cols].sum(axis=1)

    inner = frontier[frontier["validation_first_early_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = inner if not inner.empty else frontier.copy()
    selected = pool.sort_values(
        [
            "validation_first_early_failed_campaigns",
            "validation_first_early_incomplete_campaigns",
            "validation_first_early_first_accuracy",
            "validation_first_early_initial_signals_per_day",
            "candidate",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for segment in HOLDOUTS:
        candidate = frontier[frontier["candidate"].eq(selected_name)].iloc[0]
        # Re-run the frozen baseline on the original V189 frame so the
        # comparison is not affected by selector-only columns.
        baseline_stats, _ = v189._simulate(frames[segment], baseline_config, 0.06)
        outer_rows.append({
            "candidate": selected_name,
            "holdout": segment,
            **{f"candidate_{key}": candidate[f"{segment}_{key}"] for key in baseline_stats},
            **_prefix("baseline_v189", baseline_stats),
        })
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
    outer_guard = bool(capacity_ok and no_worse and strict and zero_five_loss)

    frontier["selected_on_validation_first_early"] = frontier["candidate"].eq(selected_name).astype(int)
    frontier["outer_guard"] = int(outer_guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(outer_guard)

    frontier.to_csv(RESULTS_DIR / "causal_expert_frontier_v250.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v250.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "experts": list(EXPERTS),
        "configs": list(CONFIGS),
        "selection_segment": "validation_first_early",
        "history_is_strictly_prior": True,
        "baseline": "V189 any_after2 margin 0.06",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": outer_guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if outer_guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v250.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m因果模型专家切换审计 V250",
        "",
        "V250在每个当前10m时点只比较两个预先存在的滚动专家：14天HistGB/LGBM融合与60天HistGB/LGBM融合。专家选择只使用当前时点之前已结算的同资产或全局正确率，并用50%强先验收缩。执行仍冻结为V189：单槽一单、等待结算、最多5次总尝试。",
        f"最早验证选择：`{selected_name}`；外层保护：`{'PASS' if outer_guard else 'FAIL'}`；外层五连错全零：`{'PASS' if zero_five_loss else 'FAIL'}`；实际保留：`{selected_name if outer_guard else 'baseline_v189'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿见 `causal_expert_frontier_v250.csv`；专家历史严格按时间更新，未使用当前行标签。",
    ]
    (RESULTS_DIR / "REPORT_V250.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": outer_guard,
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
