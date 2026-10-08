#!/usr/bin/env python3
"""V196: causal meta-correctness ranking for the initial BTC/ETH choice.

V193 blended a second directional probability into the executed model and
V194 ranked with that directional probability.  V196 tests a narrower
hypothesis: learn whether the *frozen V189 base signal* is likely to be
correct, then use that probability only to choose between already-qualified
BTCUSDT/ETHUSDT rows in the same 10-minute slot.

The base probability, direction, thresholds, V166 fallback, V189 retry route,
one-global-order controller and five-total-attempt limit are unchanged.  The
meta model is trained only on completed earlier segments, so its target
(`base direction == realized label`) is never available when it scores a
holdout.  Selection uses validation_first_late after training on
validation_first_early; validation_second, old_oos and recent are holdouts.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import probe_v173_asset_diversity_retry as v173  # noqa: E402
import probe_v189_asset_switch_margin as v189  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v196"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_second", "old_oos", "recent")
SELECTION_SEGMENT = "validation_first_late"

# This compact list is fixed before any holdout is evaluated.  It includes
# the frozen model's own confidence plus broad, causal 10m state descriptors.
# The target is correctness, not next-direction probability.
META_FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "rsi_14",
    "z_20",
    "return_vol_12",
    "path_up_rate_5",
    "ctx_ret_30",
    "ctx_ret_60",
    "tech_macd_hist",
    "tech_adx_14",
    "cross_return_diff_6",
    "cross_return_diff_48",
    "cross_corr_24",
    "symbol_is_eth",
)

# Keep the model family and its regularization fixed.  Only a small blend
# weight is selected on the chronological development segment.  alpha=0 is
# an explicit V189 ranking control.
MODEL_KINDS = ("logit", "hist_low")
ALPHAS = (0.00, 0.10, 0.20, 0.30, 0.40, 0.50, 0.70, 1.00)


def _estimator(kind: str):
    if kind == "logit":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(
                        C=0.10,
                        max_iter=500,
                        solver="lbfgs",
                        random_state=17,
                    ),
                ),
            ]
        )
    if kind == "hist_low":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=100,
                        learning_rate=0.04,
                        max_leaf_nodes=7,
                        min_samples_leaf=100,
                        l2_regularization=4.0,
                        random_state=17,
                    ),
                ),
            ]
        )
    raise ValueError(kind)


def _attach_raw(frame: pd.DataFrame, events: pd.DataFrame) -> pd.DataFrame:
    """Attach only causal event-time features; labels remain in ``frame``."""
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    base_names = {
        "p_correct__blend_candidate",
        "p_up__blend_candidate",
        "predicted_label__blend_candidate",
    }
    raw_names = [name for name in META_FEATURES if name not in base_names]
    # V189 already stores cross_return_diff_48.  Avoid a duplicate merge
    # column and keep the value from the frozen prediction frame.
    merge_names = [name for name in raw_names if name not in output.columns]
    raw_columns = ["event_time", "symbol", *merge_names]
    raw = events[raw_columns].copy()
    raw["event_time"] = pd.to_datetime(raw["event_time"], utc=True)
    output = output.merge(raw, on=["event_time", "symbol"], how="left", validate="one_to_one")
    missing = int(output[raw_names].isna().all(axis=1).sum())
    if missing:
        raise RuntimeError(f"causal event features missing for {missing} frame rows")
    return output


def _with_meta_features(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    missing = [name for name in META_FEATURES if name not in output.columns]
    if missing:
        raise RuntimeError(f"meta features missing: {missing}")
    output["meta_target_correct"] = (
        output["predicted_label__blend_candidate"].astype(int)
        == output["label"].astype(int)
    ).astype(int)
    return output


def _fit_predict(train_frames: list[pd.DataFrame], evaluation: pd.DataFrame, kind: str) -> pd.DataFrame:
    """Fit only on rows strictly before evaluation and return p(correct)."""
    target_start = pd.Timestamp(evaluation["event_time"].min())
    train = pd.concat(train_frames, ignore_index=True).copy()
    train["event_time"] = pd.to_datetime(train["event_time"], utc=True)
    train = train[
        (train["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= target_start)
    ].copy()
    if train.empty or train["meta_target_correct"].nunique() < 2:
        raise RuntimeError("meta training set is empty or has one correctness class")
    model = _estimator(kind)
    model.fit(train[list(META_FEATURES)], train["meta_target_correct"].astype(int))
    result = evaluation.copy()
    result["meta_p_correct"] = model.predict_proba(result[list(META_FEATURES)])[:, 1]
    return result


def _ranked_prepare(frame: pd.DataFrame, alpha: float) -> dict:
    """Keep V189 eligibility/fallback; change only same-slot initial rank."""
    prepared = v92._prepare(frame, v173.v162.POLICY)
    context = prepared["context"]
    scores = prepared["scores"]
    meta = context.frame["meta_p_correct"].astype(float).to_numpy()
    rank = (1.0 - float(alpha)) * scores + float(alpha) * meta
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    policy = v173.v162.POLICY
    initial = np.full(context.n_times, -1, dtype=np.int32)
    hours = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)

    for time_index in range(context.n_times):
        lo = int(context.starts[time_index])
        hi = int(context.ends[time_index])
        thresholds = np.asarray(
            [float(policy["initial_thresholds"][str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in policy["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(hours[time_index]):
                thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= thresholds)
            & np.isfinite(rank[lo:hi])
        )
        if len(eligible):
            initial[time_index] = lo + int(eligible[np.argmax(rank[lo:hi][eligible])])

    # V166's fallback remains score-based and therefore does not create a new
    # signal or silently change the frozen fallback identity.
    prepared["initial_candidates"] = initial
    initial, fallback_times = v173.v166._fallback_candidates(prepared)
    prepared["initial_candidates"] = initial
    prepared["fallback_times"] = fallback_times
    return prepared


def _simulate(frame: pd.DataFrame, alpha: float) -> dict:
    if float(alpha) == 0.0 and "meta_p_correct" not in frame.columns:
        stats, _ = v189._simulate(
            frame,
            next(item for item in v189.CONFIGS if item["name"] == "any_after2"),
            0.06,
        )
        return stats
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _ranked_prepare(current, alpha)
    try:
        stats, _ = v189._simulate(
            frame,
            next(item for item in v189.CONFIGS if item["name"] == "any_after2"),
            0.06,
        )
        return stats
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _load_attached() -> dict[str, pd.DataFrame]:
    segments = v173._load_segments()
    early, late = v92._split_validation(segments["validation_first"])
    frames = {
        "validation_first_early": early,
        "validation_first_late": late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    raw_names = [name for name in META_FEATURES if name not in {
        "p_correct__blend_candidate",
        "p_up__blend_candidate",
        "predicted_label__blend_candidate",
    }]
    missing = [name for name in raw_names if name not in events.columns]
    if missing:
        raise RuntimeError(f"event features missing: {missing}")
    attached = {name: _with_meta_features(_attach_raw(frame, events)) for name, frame in frames.items()}
    return attached


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _load_attached()

    train_before = {
        "validation_first_late": [frames["validation_first_early"]],
        "validation_second": [frames["validation_first_early"], frames["validation_first_late"]],
        "old_oos": [
            frames["validation_first_early"],
            frames["validation_first_late"],
            frames["validation_second"],
        ],
        "recent": [
            frames["validation_first_early"],
            frames["validation_first_late"],
            frames["validation_second"],
            frames["old_oos"],
        ],
    }

    # Chronological model fits: the development model is trained on early;
    # each later model gets only segments that ended before its holdout.
    scored: dict[str, dict[str, pd.DataFrame]] = {}
    for target, train_frames in train_before.items():
        scored[target] = {}
        for kind in MODEL_KINDS:
            scored[target][kind] = _fit_predict(train_frames, frames[target], kind)
            print(
                json.dumps(
                    {
                        "status": "meta_fit",
                        "target": target,
                        "kind": kind,
                        "train_rows": int(sum(len(item) for item in train_frames)),
                        "evaluation_rows": int(len(frames[target])),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    inner_rows: list[dict] = []
    for kind in MODEL_KINDS:
        frame = scored[SELECTION_SEGMENT][kind]
        for alpha in ALPHAS:
            stats = _simulate(frame, alpha)
            inner_rows.append(
                {
                    "candidate": f"{kind}_meta_rank_a{alpha:.2f}",
                    "kind": kind,
                    "alpha": float(alpha),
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
            "alpha",
        ],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])
    selected_kind = str(selected["kind"])
    selected_alpha = float(selected["alpha"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _simulate(scored[holdout][selected_kind], selected_alpha)
        baseline = _simulate(frames[holdout], 0.0)
        outer_rows.append(
            {
                "candidate": selected_name,
                "holdout": holdout,
                **_prefix("candidate", candidate),
                **_prefix("baseline_v189", baseline),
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
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())

    inner["selected_on_late_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    inner["promoted"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)

    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v196.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v196.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "base_route": "V189 any_after2 margin 0.06",
        "selection_segment": SELECTION_SEGMENT,
        "training_is_strictly_prior": True,
        "meta_features": list(META_FEATURES),
        "model_kinds": list(MODEL_KINDS),
        "alphas": list(ALPHAS),
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v196.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# 严格10m基准信号正确性元模型排序探针 V196",
        "",
        "V196只预测冻结V189首选信号是否正确，不改变方向、门槛、V166高置信度回退、V189补仓路由或订单状态机。元模型只在同一10分钟槽内的已合格BTC/ETH候选之间排序。",
        f"留出选择：`{selected_name}`；选择段：`{SELECTION_SEGMENT}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"五笔全错外层硬门槛：`{'PASS' if zero_five_loss else 'FAIL'}`。这不是理论保证，只是历史样本检验。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "选择前沿见 `nested_selection_frontier_v196.csv`；外层比较见 `nested_outer_comparison_v196.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V196.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss_on_outer": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189",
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
