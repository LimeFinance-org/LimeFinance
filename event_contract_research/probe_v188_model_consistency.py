#!/usr/bin/env python3
"""V188: predeclared multi-model consistency gate audit.

V188 tests only a small, causal family built from already-fitted V62/V179
components.  It keeps V167's one-order-per-slot controller, V166's fixed
high-confidence initial fallback, V167's fixed opposite retry fallback and
the five-total-attempt cap.  Component agreement is evaluated only at the
decision time; no future label is used to build a gate.

The earliest validation segment chooses one candidate.  The later validation
segment, old OOS and recent window are outer guards.  A candidate is promoted
only if all four segments retain at least 40 initial campaigns/day, never
increase five-loss or incomplete campaigns, and strictly reduce at least one
five-loss count.  Otherwise the frozen V167 baseline is retained.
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

import sequential_10m_capacity_replenish_v166 as v166  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v188"
TARGET_INITIAL_PER_DAY = 40.0
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
COMPONENTS = (
    "dyn_hist_exp14",
    "dyn_lgbm_exp14",
    "dyn_hist_60d14",
    "dyn_lgbm_60d14",
)
MODEL_VARIANTS = ("baseline75", "equal_exp", "equal4", "window60")
GATES = ("pair", "support3", "support4", "component_pair3", "component_pair4")
BASELINE_KEY = "baseline75__pair"


def _read_component(path: Path, name: str, p_column: str | None = None) -> pd.DataFrame:
    frame = pd.read_csv(path, parse_dates=["event_time"])
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    target = f"p_up__{name}"
    source = p_column or target
    if source != target:
        frame = frame.rename(columns={source: target})
    return frame[["event_time", "symbol", target]].copy()


def _load_components(segments: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    frames: dict[str, pd.DataFrame] = {}
    for segment, base in segments.items():
        source = "validation" if segment.startswith("validation") else (
            "oos" if segment == "old_oos" else "recent"
        )
        output = base.copy()
        for name in COMPONENTS:
            column = f"p_up__{name}"
            if column in output.columns:
                continue
            if source in {"validation", "oos"}:
                source_path = (
                    MODULE_DIR
                    / "results_v62"
                    / f"predictions_{source}_{name}.csv"
                )
                component = _read_component(source_path, name)
            elif name.endswith("exp14"):
                recent_path = (
                    MODULE_DIR
                    / "results_v179"
                    / "predictions_recent_components_v179.csv"
                )
                component = _read_component(recent_path, name)
            else:
                kind = "hist" if name.startswith("dyn_hist") else "lgbm"
                recent_path = (
                    MODULE_DIR
                    / f"results_v188_recent_{kind}_60d_tmp.csv"
                )
                component = _read_component(recent_path, name, "p_up")
            output = output.merge(
                component,
                on=["event_time", "symbol"],
                how="left",
                validate="one_to_one",
            )
        for name in COMPONENTS:
            column = f"p_up__{name}"
            if output[column].isna().any():
                missing = int(output[column].isna().sum())
                raise RuntimeError(f"{segment}: {column} has {missing} missing rows")
            output[f"pred__{name}"] = (
                output[column].astype(float) >= 0.5
            ).astype(int)
        frames[segment] = output
    return frames


def _variant_frame(frame: pd.DataFrame, variant: str) -> pd.DataFrame:
    output = frame.copy()
    p = output[[f"p_up__{name}" for name in COMPONENTS]].astype(float)
    if variant == "baseline75":
        value = 0.75 * p["p_up__dyn_hist_exp14"] + 0.25 * p["p_up__dyn_lgbm_exp14"]
    elif variant == "equal_exp":
        value = 0.50 * p["p_up__dyn_hist_exp14"] + 0.50 * p["p_up__dyn_lgbm_exp14"]
    elif variant == "equal4":
        value = p.mean(axis=1)
    elif variant == "window60":
        value = 0.75 * p["p_up__dyn_hist_60d14"] + 0.25 * p["p_up__dyn_lgbm_60d14"]
    else:
        raise ValueError(variant)
    output["p_up__blend_candidate"] = value.to_numpy()
    output["p_correct__blend_candidate"] = np.maximum(value, 1.0 - value).to_numpy()
    output["predicted_label__blend_candidate"] = (value >= 0.5).astype(int).to_numpy()
    return output


def _consistency_gate(context, gate: str) -> np.ndarray:
    frame = context.frame
    blend_pred = frame["predicted_label__blend_candidate"].astype(int).to_numpy()
    component_preds = [
        frame[f"pred__{name}"].astype(int).to_numpy() for name in COMPONENTS
    ]
    result = np.zeros(len(frame), dtype=bool)
    for time_index in range(context.n_times):
        lo = int(context.starts[time_index])
        hi = min(int(context.ends[time_index]), len(frame))
        if hi - lo < 2:
            continue
        if len(set(blend_pred[lo:hi].tolist())) != 1:
            continue
        if gate == "pair":
            allowed = True
        elif gate in {"support3", "support4"}:
            votes = np.sum(
                np.vstack(
                    [component[lo:hi] == blend_pred[lo:hi] for component in component_preds]
                ),
                axis=0,
            )
            allowed = bool(np.all(votes >= (3 if gate == "support3" else 4)))
        elif gate in {"component_pair3", "component_pair4"}:
            pair_votes = sum(
                bool(np.all(component[lo:hi] == blend_pred[lo:hi]))
                for component in component_preds
            )
            allowed = pair_votes >= (3 if gate == "component_pair3" else 4)
        else:
            raise ValueError(gate)
        if allowed:
            result[lo:hi] = True
    return result


def _prepare_factory(gate: str, state: dict) :
    policy = v162.POLICY

    def prepare(frame: pd.DataFrame) -> dict:
        prepared = v92._prepare(frame, policy)
        context = prepared["context"]
        score = prepared["scores"]
        symbols = context.symbols
        allowed = _consistency_gate(context, gate)
        initial = np.full(context.n_times, -1, dtype=np.int32)
        hours = [timestamp.hour // 4 for timestamp in context.times]
        for time_index in range(context.n_times):
            lo = int(context.starts[time_index])
            hi = min(int(context.ends[time_index]), len(score))
            thresholds = np.asarray(
                [
                    float(policy["initial_thresholds"][str(symbol)])
                    for symbol in symbols[lo:hi]
                ],
                dtype=float,
            )
            for adjustment in policy["adjustments"]:
                if int(adjustment["hour_block_utc"]) == int(hours[time_index]):
                    thresholds[
                        symbols[lo:hi] == str(adjustment["symbol"])
                    ] += float(adjustment["delta"])
            eligible = np.flatnonzero(
                allowed[lo:hi]
                & np.isfinite(score[lo:hi])
                & (score[lo:hi] >= thresholds)
            )
            if len(eligible):
                initial[time_index] = lo + int(
                    eligible[np.argmax(score[lo:hi][eligible])]
                )
        prepared["initial_candidates"] = initial
        initial, fallback_times = v166._fallback_candidates(prepared)
        prepared["initial_candidates"] = initial
        prepared["fallback_times"] = fallback_times
        state["fallback_times"] = fallback_times
        return prepared

    return prepare


def _simulate(frame: pd.DataFrame, gate: str) -> tuple[dict, pd.DataFrame, set[pd.Timestamp]]:
    state: dict = {"fallback_times": set()}
    old_prepare = v162._prepare
    old_choose = v162._choose
    v167.LAST_RETRY_FALLBACK_TIMES = set()
    v162._prepare = _prepare_factory(gate, state)
    v162._choose = v167._choose_with_opposite_fallback
    try:
        stats, audit = v162._simulate(frame, v167.ROUTE, with_routes=True)
        retry_fallback_times = set(v167.LAST_RETRY_FALLBACK_TIMES)
        return stats, audit, retry_fallback_times
    finally:
        v162._prepare = old_prepare
        v162._choose = old_choose


def _annotate(
    audit: pd.DataFrame,
    initial_fallback_times: set[pd.Timestamp],
    retry_fallback_times: set[pd.Timestamp],
) -> pd.DataFrame:
    output = audit.copy()
    output.insert(
        1,
        "initial_selection",
        np.where(
            pd.to_datetime(output["initial_time"], utc=True).isin(initial_fallback_times),
            "high_confidence_single_asset_fallback",
            "model_consistency_primary",
        ),
    )
    output["retry_fallback_used"] = output["route_times"].map(
        lambda value: int(
            any(
                pd.Timestamp(item) in retry_fallback_times
                for item in str(value).split(";")
                if item
            )
        )
    )
    return output


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = v167._load_segments()
    frames = _load_components(segments)
    rows: list[dict] = []
    audits: dict[str, pd.DataFrame] = {}

    for variant in MODEL_VARIANTS:
        for gate in GATES:
            key = f"{variant}__{gate}"
            candidate = {segment: _variant_frame(frames[segment], variant) for segment in SEGMENTS}
            row = {"candidate": key, "model_variant": variant, "gate": gate}
            for segment in SEGMENTS:
                stats, audit, retry_fallback_times = _simulate(candidate[segment], gate)
                row.update(_prefix(segment, stats))
                prep_state: dict = {"fallback_times": set()}
                # Recreate only the fixed initial fallback timestamps for the
                # audit labels; simulation itself already used the same rule.
                _prepare_factory(gate, prep_state)(candidate[segment])
                audits[f"{key}__{segment}"] = _annotate(
                    audit,
                    set(prep_state["fallback_times"]),
                    retry_fallback_times,
                )
            rows.append(row)

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["candidate"].eq(BASELINE_KEY)].iloc[0]
    validation_pool = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    if validation_pool.empty:
        validation_pool = frontier.copy()
    chosen = validation_pool.sort_values(
        [
            "validation_first_failed_campaigns",
            "validation_first_incomplete_campaigns",
            "validation_first_first_accuracy",
            "validation_first_initial_signals_per_day",
        ],
        ascending=[True, True, False, False],
    ).iloc[0]

    capacity_ok = all(
        float(chosen[f"{segment}_initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in SEGMENTS
    )
    no_worse = all(
        int(chosen[f"{segment}_failed_campaigns"])
        <= int(baseline[f"{segment}_failed_campaigns"])
        and int(chosen[f"{segment}_incomplete_campaigns"])
        <= int(baseline[f"{segment}_incomplete_campaigns"])
        for segment in SEGMENTS
    )
    strict_improvement = any(
        int(chosen[f"{segment}_failed_campaigns"])
        < int(baseline[f"{segment}_failed_campaigns"])
        for segment in SEGMENTS
    )
    outer_guard = bool(capacity_ok and no_worse and strict_improvement)
    promoted = str(chosen["candidate"]) if outer_guard else BASELINE_KEY
    frontier["selected_on_validation"] = frontier["candidate"].eq(chosen["candidate"]).astype(int)
    frontier["promoted"] = frontier["candidate"].eq(promoted).astype(int)
    frontier["capacity_ok"] = int(capacity_ok)
    frontier["no_worse"] = int(no_worse)
    frontier["strict_improvement"] = int(strict_improvement)
    frontier.to_csv(RESULTS_DIR / "model_consistency_frontier_v188.csv", index=False, encoding="utf-8-sig")
    for segment in SEGMENTS:
        audits[f"{promoted}__{segment}"].to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v188.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        "# 严格10m多模型一致性探针 V188",
        "",
        "只使用已经因果拟合的四个 V62/V179 模型组件；一致性门控和模型组合均在运行前预声明。",
        "执行保持一槽一单、等待结算、V166初始回退、V167补仓回退及最多5次总尝试。",
        "",
        f"validation_first 选择：`{chosen['candidate']}`；外层保护：`{'PASS' if outer_guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        pd.DataFrame([chosen, baseline]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整候选前沿：`model_consistency_frontier_v188.csv`；逐战役审计为 `signal_audit_*_v188.csv`。",
        "硬一致性门控若容量低于40/天或任何留出窗口五连错增加，不能升级。",
    ]
    (RESULTS_DIR / "REPORT_V188.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v188.json").write_text(
        json.dumps(
            {
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "selection_segment": "validation_first",
                "outer_guard_segments": list(SEGMENTS),
                "components": list(COMPONENTS),
                "model_variants": list(MODEL_VARIANTS),
                "gates": list(GATES),
                "validation_selected_candidate": str(chosen["candidate"]),
                "outer_guard": outer_guard,
                "promoted_candidate": promoted,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "validation_selected_candidate": str(chosen["candidate"]),
                "outer_guard": outer_guard,
                "promoted_candidate": promoted,
                "baseline": {
                    segment: {
                        "signals_per_day": float(baseline[f"{segment}_initial_signals_per_day"]),
                        "failures": int(baseline[f"{segment}_failed_campaigns"]),
                        "incomplete": int(baseline[f"{segment}_incomplete_campaigns"]),
                    }
                    for segment in SEGMENTS
                },
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
