#!/usr/bin/env python3
"""V192: strict nested campaign-risk gate on the frozen V189 controller.

V171 ranked initial candidates with a campaign-failure model, but its first
holdout was not split finely enough for the late-validation selection used by
the later probes.  V192 fixes that experimental issue: the model used for
``validation_first_late`` is trained only on the earlier half, and every later
window is evaluated with a model trained strictly on data before it.

The gate is deliberately narrow.  It does not change the V189 retry route,
one-order-per-slot rule, settlement wait, or five-total-attempt limit.  It
only rejects a V189 initial candidate when its estimated five-loss campaign
risk is above a predeclared training-set quantile.  A candidate is promoted
only if every outer window keeps at least 40 initial campaigns/day, has zero
five-loss campaigns, does not worsen V189's failure/incomplete counts, and
strictly improves at least one outer metric.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v171_campaign_risk_rank_v167 as v171  # noqa: E402
import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v188_model_consistency as v188  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v192"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
RISK_FEATURES = tuple(v171.RISK_FEATURES)
RISK_QUANTILES = (0.80, 0.85, 0.90, 0.95, 0.98, 1.00)

SEGMENTS = (
    "validation_first_early",
    "validation_first_late",
    "validation_second",
    "old_oos",
    "recent",
)
OUTER_SEGMENTS = SEGMENTS[1:]


def _add_causal_features(
    segments: dict[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    raw_features = [
        name
        for name in RISK_FEATURES
        if name
        not in {
            "p_correct__blend_candidate",
            "p_up__blend_candidate",
            "predicted_label__blend_candidate",
            "cross_return_diff_48",
            "hour_sin",
            "hour_cos",
            "is_btc",
        }
    ]
    extra = events[["event_time", "symbol", *raw_features]].copy()
    extra["event_time"] = pd.to_datetime(extra["event_time"], utc=True)
    output: dict[str, pd.DataFrame] = {}
    for name, frame in segments.items():
        work = frame.merge(
            extra,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        hours = work["event_time"].dt.hour + work["event_time"].dt.minute / 60.0
        work["hour_sin"] = np.sin(2.0 * np.pi * hours / 24.0)
        work["hour_cos"] = np.cos(2.0 * np.pi * hours / 24.0)
        work["is_btc"] = work["symbol"].eq("BTCUSDT").astype(float)
        output[name] = work.sort_values(
            ["event_time", "symbol"]
        ).reset_index(drop=True)
    return output


def _load_segments() -> dict[str, pd.DataFrame]:
    raw = v173._load_segments()
    components = v188._load_components(raw)
    base = {
        name: v188._variant_frame(frame, "baseline75")
        for name, frame in components.items()
    }
    validation_early, validation_late = v92._split_validation(
        base["validation_first"]
    )
    frames = {
        "validation_first_early": validation_early.reset_index(drop=True),
        "validation_first_late": validation_late.reset_index(drop=True),
        "validation_first": base["validation_first"].reset_index(drop=True),
        "validation_second": base["validation_second"].reset_index(drop=True),
        "old_oos": base["old_oos"].reset_index(drop=True),
        "recent": base["recent"].reset_index(drop=True),
    }
    return _add_causal_features(frames)


def _training_rows(frames: list[pd.DataFrame]) -> pd.DataFrame:
    pieces: list[pd.DataFrame] = []
    for frame in frames:
        _, audit = v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
        complete = audit[
            pd.to_numeric(audit["route_complete"], errors="coerce").eq(1)
        ].copy()
        if complete.empty:
            continue
        complete["initial_time"] = pd.to_datetime(
            complete["initial_time"], utc=True
        )
        keys = frame[
            ["event_time", "symbol", *RISK_FEATURES]
        ].rename(
            columns={"event_time": "initial_time", "symbol": "initial_symbol"}
        )
        merged = complete.merge(
            keys,
            on=["initial_time", "initial_symbol"],
            how="inner",
            validate="one_to_one",
        )
        merged["campaign_failure_5"] = pd.to_numeric(
            merged["failure_after_5"], errors="coerce"
        ).astype(int)
        pieces.append(merged[list(RISK_FEATURES) + ["campaign_failure_5"]])
    if not pieces:
        raise RuntimeError("no completed campaign rows for V192 training")
    return pd.concat(pieces, ignore_index=True)


def _fit_model(frames: list[pd.DataFrame]) -> tuple[Pipeline, pd.DataFrame]:
    training = _training_rows(frames)
    target = training["campaign_failure_5"].astype(int)
    if target.nunique() < 2 or int(target.sum()) < 2:
        raise RuntimeError("V192 training has too few failure labels")
    model = Pipeline(
        [
            ("imputer", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
            (
                "classifier",
                LogisticRegression(
                    C=0.10,
                    class_weight="balanced",
                    max_iter=2000,
                    random_state=192,
                ),
            ),
        ]
    )
    model.fit(training[list(RISK_FEATURES)], target)
    return model, training


def _prepare_factory(model: Pipeline, risk_threshold: float):
    policy = v162.POLICY

    def prepare(frame: pd.DataFrame) -> dict:
        prepared = v92._prepare(frame, policy)
        context = prepared["context"]
        scores = prepared["scores"]
        symbols = context.symbols
        risk = model.predict_proba(
            context.frame[list(RISK_FEATURES)]
        )[:, 1]
        gate = context.gate_mask(
            "blend_candidate", "symbol_same_direction"
        )
        initial = np.full(context.n_times, -1, dtype=np.int32)
        hours = [timestamp.hour // 4 for timestamp in context.times]

        for time_index in range(context.n_times):
            lo = int(context.starts[time_index])
            hi = min(int(context.ends[time_index]), len(scores))
            thresholds = np.asarray(
                [
                    float(policy["initial_thresholds"][str(symbol)])
                    for symbol in symbols[lo:hi]
                ],
                dtype=float,
            )
            for adjustment in policy["adjustments"]:
                if int(adjustment["hour_block_utc"]) == int(
                    hours[time_index]
                ):
                    thresholds[
                        symbols[lo:hi] == str(adjustment["symbol"])
                    ] += float(adjustment["delta"])

            eligible = np.flatnonzero(
                gate[lo:hi]
                & np.isfinite(scores[lo:hi])
                & (scores[lo:hi] >= thresholds)
                & np.isfinite(risk[lo:hi])
                & (risk[lo:hi] <= float(risk_threshold))
            )
            if len(eligible):
                local_risk = risk[lo:hi][eligible]
                local_score = scores[lo:hi][eligible]
                order = np.lexsort((-local_score, local_risk))
                initial[time_index] = lo + int(eligible[order[0]])
                continue

            # V189's fixed high-confidence single-asset capacity fallback,
            # now subject to the same predeclared campaign-risk budget.
            values = scores[lo:hi]
            if len(values) < 2 or not np.all(np.isfinite(values)):
                continue
            order = np.argsort(values)[::-1]
            best, second = int(order[0]), int(order[1])
            if (
                float(values[best]) >= float(v173.v166.FALLBACK_MIN_SCORE)
                and float(values[best] - values[second])
                >= float(v173.v166.FALLBACK_MIN_MARGIN)
                and np.isfinite(risk[lo + best])
                and float(risk[lo + best]) <= float(risk_threshold)
            ):
                initial[time_index] = lo + best

        prepared["initial_candidates"] = initial
        prepared["risk_failure"] = risk
        return prepared

    return prepare


def _simulate(
    frame: pd.DataFrame,
    model: Pipeline,
    risk_threshold: float,
) -> tuple[dict, pd.DataFrame]:
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = _prepare_factory(
        model, risk_threshold
    )
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _risk_thresholds(model: Pipeline, training: pd.DataFrame) -> dict[float, float]:
    scores = model.predict_proba(training[list(RISK_FEATURES)])[:, 1]
    return {
        float(quantile): float(np.quantile(scores, quantile))
        for quantile in RISK_QUANTILES
    }


def _select(inner: pd.DataFrame) -> pd.Series:
    eligible = inner[
        inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    pool = eligible if not eligible.empty else inner.copy()
    return pool.sort_values(
        [
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "stats_first_accuracy",
            "stats_initial_signals_per_day",
            "quantile",
        ],
        ascending=[True, True, False, False, False],
    ).iloc[0]


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_segments()

    baseline: dict[str, dict] = {}
    for segment in SEGMENTS:
        baseline[segment], _ = v189._simulate(
            frames[segment], RETRY_CONFIG, RETRY_MARGIN
        )

    # The inner decision is strictly validation_first_late; its training data
    # is only validation_first_early.
    inner_model, inner_training = _fit_model(
        [frames["validation_first_early"]]
    )
    inner_thresholds = _risk_thresholds(inner_model, inner_training)
    inner_rows: list[dict] = []
    for quantile, threshold in inner_thresholds.items():
        stats, _ = _simulate(
            frames["validation_first_late"], inner_model, threshold
        )
        inner_rows.append(
            {
                "candidate": f"campaign_risk_q{quantile:.2f}",
                "quantile": quantile,
                "risk_threshold": threshold,
                **_prefix("stats", stats),
            }
        )
    inner = pd.DataFrame(inner_rows)
    selected_row = _select(inner)
    selected_quantile = float(selected_row["quantile"])
    selected_name = str(selected_row["candidate"])

    # Refit only with information available before each outer target.  The
    # selected quantile is fixed by the inner period, but its numeric risk
    # threshold is recomputed from the current training period.
    training_sets = {
        "validation_second": ["validation_first"],
        "old_oos": ["validation_first", "validation_second"],
        "recent": ["validation_first", "validation_second", "old_oos"],
    }
    outer_rows: list[dict] = []
    selected_outer_rows: list[dict] = []
    training_metadata: dict[str, dict] = {
        "validation_first_late": {
            "train_segments": ["validation_first_early"],
            "train_rows": int(len(inner_training)),
            "train_failures": int(inner_training["campaign_failure_5"].sum()),
            "risk_threshold": float(inner_thresholds[selected_quantile]),
        }
    }
    for target, names in training_sets.items():
        model, training = _fit_model([frames[name] for name in names])
        thresholds = _risk_thresholds(model, training)
        training_metadata[target] = {
            "train_segments": names,
            "train_rows": int(len(training)),
            "train_failures": int(training["campaign_failure_5"].sum()),
            "risk_threshold": float(thresholds[selected_quantile]),
        }
        for quantile, threshold in thresholds.items():
            stats, _ = _simulate(frames[target], model, threshold)
            row = {
                "candidate": f"campaign_risk_q{quantile:.2f}",
                "quantile": quantile,
                "risk_threshold": threshold,
                "segment": target,
                **_prefix("stats", stats),
                **_prefix("baseline", baseline[target]),
            }
            outer_rows.append(row)
            if quantile == selected_quantile:
                selected_outer_rows.append(row)

    selected_outer = pd.DataFrame(selected_outer_rows)
    capacity_ok = bool(
        selected_outer["stats_initial_signals_per_day"].ge(
            TARGET_INITIAL_PER_DAY
        ).all()
    )
    zero_five_loss = bool(
        selected_outer["stats_failed_campaigns"].eq(0).all()
    )
    no_worse = bool(
        (
            selected_outer["stats_failed_campaigns"]
            <= selected_outer["baseline_failed_campaigns"]
        ).all()
        and (
            selected_outer["stats_incomplete_campaigns"]
            <= selected_outer["baseline_incomplete_campaigns"]
        ).all()
    )
    strict = bool(
        (
            selected_outer["stats_failed_campaigns"]
            < selected_outer["baseline_failed_campaigns"]
        ).any()
        or (
            selected_outer["stats_incomplete_campaigns"]
            < selected_outer["baseline_incomplete_campaigns"]
        ).any()
    )
    promotion_guard = bool(
        capacity_ok and zero_five_loss and no_worse and strict
    )

    outer = pd.DataFrame(outer_rows)
    grouped = outer.groupby("candidate", as_index=False).agg(
        outer_min_capacity_per_day=("stats_initial_signals_per_day", "min"),
        outer_max_failed_campaigns=("stats_failed_campaigns", "max"),
        outer_sum_failed_campaigns=("stats_failed_campaigns", "sum"),
        outer_max_incomplete_campaigns=("stats_incomplete_campaigns", "max"),
    )
    grouped["outer_capacity_ok"] = grouped["outer_min_capacity_per_day"].ge(
        TARGET_INITIAL_PER_DAY
    ).astype(int)
    grouped["outer_zero_five_loss"] = grouped["outer_max_failed_campaigns"].eq(
        0
    ).astype(int)
    grouped["outer_hard_target_ok"] = (
        grouped["outer_capacity_ok"].eq(1)
        & grouped["outer_zero_five_loss"].eq(1)
    ).astype(int)
    inner = inner.merge(grouped, on="candidate", how="left")
    inner["selected_on_validation_first_late"] = inner["candidate"].eq(
        selected_name
    ).astype(int)
    outer["selected_candidate"] = outer["candidate"].eq(selected_name).astype(
        int
    )
    promoted = selected_name if promotion_guard else "v189_baseline"
    inner["promotion_guard"] = int(promotion_guard)
    outer["promotion_guard"] = int(promotion_guard)

    inner.to_csv(
        RESULTS_DIR / "nested_inner_frontier_v192.csv",
        index=False,
        encoding="utf-8-sig",
    )
    outer.to_csv(
        RESULTS_DIR / "nested_outer_frontier_v192.csv",
        index=False,
        encoding="utf-8-sig",
    )
    selected_outer.to_csv(
        RESULTS_DIR / "selected_outer_comparison_v192.csv",
        index=False,
        encoding="utf-8-sig",
    )

    metadata = {
        "version": "V192",
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "model_variant": "baseline75",
        "selection_segment": "validation_first_late",
        "training_for_selection": ["validation_first_early"],
        "outer_segments": list(OUTER_SEGMENTS),
        "risk_features": list(RISK_FEATURES),
        "risk_quantiles": list(RISK_QUANTILES),
        "selected_candidate": selected_name,
        "capacity_ok": capacity_ok,
        "zero_five_loss": zero_five_loss,
        "no_worse_than_v189": no_worse,
        "strict_improvement": strict,
        "promotion_guard": promotion_guard,
        "promoted": promoted,
        "training_metadata": training_metadata,
    }
    (RESULTS_DIR / "run_metadata_v192.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    display = selected_outer[
        [
            "segment",
            "stats_initial_signals_per_day",
            "stats_first_accuracy",
            "stats_failed_campaigns",
            "stats_incomplete_campaigns",
            "baseline_initial_signals_per_day",
            "baseline_first_accuracy",
            "baseline_failed_campaigns",
            "baseline_incomplete_campaigns",
        ]
    ].copy()
    report = [
        "# 严格嵌套战役风险门控探针 V192",
        "",
        "V192修正V171的时间切分：validation_first_late的风险模型只用validation_first_early训练；validation_second、old_oos和recent分别只用更早窗口训练。V189的首单候选、any_after2/margin=0.06补仓路线、结算等待、单槽一单和最多5次总尝试全部冻结。风险门只会拒绝预计五连错风险高于训练集分位阈值的首单候选。",
        f"内层选择：`{selected_name}`；外层容量：`{'PASS' if capacity_ok else 'FAIL'}`；外层五连错为零：`{'PASS' if zero_five_loss else 'FAIL'}`；不劣于V189：`{'PASS' if no_worse else 'FAIL'}`；晋级：`{'PASS' if promotion_guard else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        display.to_markdown(index=False, floatfmt=".4f"),
        "",
        "`nested_inner_frontier_v192.csv`只用于内层选参；`nested_outer_frontier_v192.csv`为预声明分位门的外层诊断，不参与选择。若外层没有同时达到40/天和零五连错，不能把门控当作安全保证。",
    ]
    (RESULTS_DIR / "REPORT_V192.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "capacity_ok": capacity_ok,
                "zero_five_loss": zero_five_loss,
                "no_worse_than_v189": no_worse,
                "strict_improvement": strict,
                "promotion_guard": promotion_guard,
                "promoted": promoted,
                "selected_outer": display.to_dict(orient="records"),
            },
            ensure_ascii=False,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
