#!/usr/bin/env python3
"""V123: causal multi-model consensus filter for initial 10m campaigns.

The V93 execution and retry route are frozen.  This probe only decides
whether a new campaign may start at a slot, using the direction votes and
probability dispersion of the already-causal V118 model-family predictions
(the frozen V93 blend plus logistic/ExtraTrees/RandomForest models).  Once a
campaign starts, retries use the unchanged V93 current-candidate direction.

The filter family is deliberately small and declared before evaluation.  Two
validation halves select a candidate; the old OOS and the newest independent
window are holdout guards.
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

import sequential_10m_model_family_v118 as v118  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_fast_optimizer_v58 as v58  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v123"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
MODEL_NAMES = ("logit_c005", "extra_trees", "random_forest")
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# ``p_base`` is the frozen V93 blend.  The other three probabilities come
# from V118's predeclared, causal model family.  Dispersion is measured on
# p_correct, so a direction disagreement is still visible in the vote rule.
FILTER_SPECS = (
    "none",
    "majority",
    "all",
    "majority_disp_0.05",
    "all_disp_0.05",
    "majority_disp_0.10",
    "all_disp_0.10",
)


def _tail_prediction(
    events: pd.DataFrame,
    model_name: str,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    """Fit one model at the recent-window cutoff and predict only the tail."""
    label_end = events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES)
    train = events[
        events["event_time"].lt(start)
        & label_end.le(start)
        & events["event_time"].ge(start - pd.Timedelta(days=14))
    ].copy()
    evaluation = events[
        events["event_time"].ge(start)
        & label_end.le(end)
    ].copy()
    estimator = v118._make_estimator(model_name)
    estimator.fit(train[v21.FEATURE_COLUMNS], train["label"].astype(int))
    p_up = estimator.predict_proba(evaluation[v21.FEATURE_COLUMNS])[:, 1]
    output = evaluation[
        ["event_time", "symbol", "label", "future_return", "cross_return_diff_48"]
    ].copy()
    output["p_up"] = p_up
    output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label"] = (p_up >= 0.5).astype(int)
    output["model_name"] = model_name
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _load_model_predictions(
    events: pd.DataFrame,
    model_name: str,
    recent_start: pd.Timestamp,
    recent_end: pd.Timestamp,
) -> pd.DataFrame:
    path = v118.RESULTS_DIR / f"predictions_{model_name}_v118.csv"
    output = pd.read_csv(path, parse_dates=["event_time"])
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if output["event_time"].max() < recent_end:
        tail = _tail_prediction(events, model_name, recent_start, recent_end)
        output = pd.concat([output, tail], ignore_index=True)
        output = output.drop_duplicates(["event_time", "symbol"], keep="last")
    return output.sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _compact(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "future_return" not in output.columns:
        output["future_return"] = np.nan
    output["p_base"] = output["p_up__blend_candidate"].astype(float)
    return output[
        ["event_time", "symbol", "label", "future_return", "cross_return_diff_48", "p_base"]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _attach_model_scores(
    base: pd.DataFrame,
    model_predictions: dict[str, pd.DataFrame],
) -> pd.DataFrame:
    output = base.copy()
    keys = ["event_time", "symbol"]
    for model_name, prediction in model_predictions.items():
        output = output.merge(
            prediction[keys + ["p_up"]].rename(columns={"p_up": f"p_{model_name}"}),
            on=keys,
            how="inner",
            validate="one_to_one",
        )
    probability_columns = ["p_base"] + [f"p_{name}" for name in MODEL_NAMES]
    probabilities = output[probability_columns].astype(float)
    votes = probabilities.ge(0.5).sum(axis=1)
    output["vote_count_up"] = votes.astype(int)
    output["majority_ok"] = votes.ge(3) | votes.le(1)
    output["all_ok"] = votes.eq(0) | votes.eq(len(probability_columns))
    score_frame = probabilities.apply(lambda column: np.maximum(column, 1.0 - column))
    output["score_dispersion"] = score_frame.max(axis=1) - score_frame.min(axis=1)
    return output


def _filter_mask(frame: pd.DataFrame, name: str) -> np.ndarray:
    if name == "none":
        return np.ones(len(frame), dtype=bool)
    if name == "majority":
        return frame["majority_ok"].to_numpy(dtype=bool)
    if name == "all":
        return frame["all_ok"].to_numpy(dtype=bool)
    if name.startswith("majority_disp_"):
        cutoff = float(name.rsplit("_", 1)[-1])
        return (
            frame["majority_ok"].to_numpy(dtype=bool)
            & frame["score_dispersion"].le(cutoff).to_numpy(dtype=bool)
        )
    if name.startswith("all_disp_"):
        cutoff = float(name.rsplit("_", 1)[-1])
        return (
            frame["all_ok"].to_numpy(dtype=bool)
            & frame["score_dispersion"].le(cutoff).to_numpy(dtype=bool)
        )
    raise ValueError(name)


def _filtered_initial_candidates(
    context: v58.FastContext,
    score: np.ndarray,
    mask: np.ndarray,
) -> np.ndarray:
    """Apply the frozen V93 threshold schedule plus a causal row filter."""
    result = np.full(context.n_times, -1, dtype=np.int32)
    gate_mask = context.gate_mask("blend_candidate", "symbol_same_direction")
    symbols = context.symbols
    hour_blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    thresholds = POLICY["initial_thresholds"]
    for time_index in range(context.n_times):
        lo, hi = context.starts[time_index], context.ends[time_index]
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) != int(hour_blocks[time_index]):
                continue
            row_thresholds[
                symbols[lo:hi] == str(adjustment["symbol"])
            ] += float(adjustment["delta"])
        eligible = (
            gate_mask[lo:hi]
            & mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & score[lo:hi].ge(row_thresholds)
            if isinstance(score[lo:hi], pd.Series)
            else gate_mask[lo:hi]
            & mask[lo:hi]
            & np.isfinite(score[lo:hi])
            & (score[lo:hi] >= row_thresholds)
        )
        candidates = np.flatnonzero(eligible)
        if len(candidates):
            result[time_index] = lo + int(candidates[np.argmax(score[lo:hi][candidates])])
    return result


def _prepare(frame: pd.DataFrame, filter_name: str) -> dict:
    work = frame.copy()
    p_up = work["p_base"].astype(float)
    work["p_up__blend_candidate"] = p_up
    work["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    work["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    prepared = v92._prepare(work, POLICY)
    mask = _filter_mask(work, filter_name)
    prepared["initial_candidates"] = _filtered_initial_candidates(
        prepared["context"], prepared["scores"], mask
    )
    return prepared


def _stats(frame: pd.DataFrame, filter_name: str) -> tuple[dict, pd.DataFrame]:
    return v70._simulate(
        _prepare(frame, filter_name),
        ("current",) * 4,
        with_routes=True,
    )


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _split_sets(
    frame: pd.DataFrame,
    validation_start: pd.Timestamp,
    old_start: pd.Timestamp,
    old_end: pd.Timestamp,
    recent_start: pd.Timestamp,
    recent_end: pd.Timestamp,
) -> dict[str, pd.DataFrame]:
    return {
        "validation": frame[
            frame["event_time"].ge(validation_start) & frame["event_time"].lt(old_start)
        ].reset_index(drop=True),
        "old_oos": frame[
            frame["event_time"].ge(old_start) & frame["event_time"].le(old_end)
        ].reset_index(drop=True),
        "recent": frame[
            frame["event_time"].ge(recent_start) & frame["event_time"].le(recent_end)
        ].reset_index(drop=True),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    recent_meta = json.loads(v94.RECENT_MANIFEST.read_text(encoding="utf-8"))
    recent_start = pd.Timestamp(recent_meta["start_time_utc"])
    recent_end = pd.Timestamp(recent_meta["end_time_utc"])

    validation_components, old_components = v77._load()
    bases = {
        "validation": _compact(
            v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
        ),
        "old_oos": _compact(
            v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
        ),
        "recent": _compact(
            pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"])
        ),
    }
    validation_start = bases["validation"]["event_time"].min()
    old_start = bases["old_oos"]["event_time"].min()
    old_end = bases["old_oos"]["event_time"].max()
    events = v94._build_events()
    model_predictions = {
        name: _load_model_predictions(events, name, recent_start, recent_end)
        for name in MODEL_NAMES
    }

    model_sets: dict[str, dict[str, pd.DataFrame]] = {}
    for set_name, base_frame in bases.items():
        model_sets[set_name] = {}
        for name, prediction in model_predictions.items():
            if set_name == "validation":
                start, end = validation_start, old_start
            elif set_name == "old_oos":
                start, end = old_start, old_end
            else:
                start, end = recent_start, recent_end
            subset = prediction[
                prediction["event_time"].ge(start) & prediction["event_time"].le(end)
            ].reset_index(drop=True)
            model_sets[set_name][name] = subset

    merged_sets = {
        set_name: _attach_model_scores(base_frame, model_sets[set_name])
        for set_name, base_frame in bases.items()
    }
    validation_first, validation_second = v92._split_validation(bases["validation"])
    first_times = set(validation_first["event_time"])
    second_times = set(validation_second["event_time"])
    merged_sets["validation_first"] = merged_sets["validation"][
        merged_sets["validation"]["event_time"].isin(first_times)
    ].reset_index(drop=True)
    merged_sets["validation_second"] = merged_sets["validation"][
        merged_sets["validation"]["event_time"].isin(second_times)
    ].reset_index(drop=True)

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for filter_name in FILTER_SPECS:
        row = {"filter": filter_name, "model_inputs": "+".join(("v93",) + MODEL_NAMES)}
        for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
            stats, audit = _stats(merged_sets[set_name], filter_name)
            row.update(_prefix(set_name, stats))
            audits[(filter_name, set_name)] = audit
        rows.append(row)
        print(
            json.dumps(
                {
                    "status": "filter",
                    "filter": filter_name,
                    "old_failures": int(row["old_oos_failed_campaigns"]),
                    "recent_failures": int(row["recent_failed_campaigns"]),
                    "recent_per_day": float(row["recent_initial_signals_per_day"]),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["filter"].eq("none")].iloc[0]
    eligible = frontier[
        frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    eligible["validation_worst_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].max(axis=1)
    eligible["validation_sum_failures"] = eligible[
        ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
    ].sum(axis=1)
    chosen = (
        eligible.sort_values(
            ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy"],
            ascending=[True, True, False],
        ).iloc[0]
        if not eligible.empty
        else baseline
    )
    guard = frontier[
        frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(baseline["old_oos_failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(baseline["recent_failed_campaigns"]))
    ]
    promoted = str(chosen["filter"]) if str(chosen["filter"]) in set(guard["filter"]) else "none"
    frontier["selected_on_validation"] = frontier["filter"].eq(str(chosen["filter"])).astype(int)
    frontier["passed_holdout_guard"] = frontier["filter"].isin(set(guard["filter"])).astype(int)
    frontier["promoted"] = frontier["filter"].eq(promoted).astype(int)
    frontier.to_csv(RESULTS_DIR / "consensus_filter_frontier_v123.csv", index=False, encoding="utf-8-sig")
    for set_name in ("validation_first", "validation_second", "old_oos", "recent"):
        audit = audits[(promoted, set_name)].copy()
        audit.insert(0, "filter", promoted)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{set_name}_v123.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        "# 严格10m多模型初始一致性过滤 V123",
        "",
        "V93的初始门槛、同向门控、当前方向补仓和五笔状态机保持不变；仅用V93概率与V118三个因果模型的方向投票/置信度分歧决定是否开启新战役。",
        "",
        f"validation选择：`{chosen['filter']}`；留出保护后保留：`{promoted}`。",
        "",
        pd.DataFrame([frontier[frontier["filter"].eq(promoted)].iloc[0]]).to_markdown(index=False, floatfmt=".4f"),
        "",
        f"通过留出保护候选数：{len(guard)}；基线旧OOS五连错 {int(baseline['old_oos_failed_campaigns'])}，最新窗口五连错 {int(baseline['recent_failed_campaigns'])}。",
        "",
        "过滤器只改变初始战役候选，未增加补仓次数；未通过保护的过滤器不进入推荐。",
    ]
    (RESULTS_DIR / "REPORT_V123.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v123.json").write_text(
        json.dumps(
            {
                "policy": POLICY,
                "model_inputs": ["frozen_v93", *MODEL_NAMES],
                "filter_specs": list(FILTER_SPECS),
                "selected_on_validation": str(chosen["filter"]),
                "promoted": promoted,
                "guard_count": int(len(guard)),
                "recent_manifest": str(v94.RECENT_MANIFEST),
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected": str(chosen["filter"]),
                "promoted": promoted,
                "guard_count": int(len(guard)),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
