#!/usr/bin/env python3
"""V193: causal low-dimensional 10m probability residual blend.

V193 tests one independent, deliberately small one-step model against the
frozen V189 campaign controller.  The model is pooled across BTCUSDT and
ETHUSDT, is retrained causally at fixed 14-day cutoffs, and uses only a
predeclared compact feature set.  Its probability is blended into the frozen
V189 probability with a small weight selected on the earliest validation
sub-segment only.

The execution semantics are unchanged: one global order per 10m slot, the
next order is considered only after the previous result is known, and a
campaign has at most five total attempts.  The later validation segment, old
OOS and recent data are holdouts.  A candidate is promoted only if it keeps
at least 40 initial campaigns/day on all holdouts, never increases five-loss
or incomplete campaigns, and strictly improves at least one holdout.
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
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v193"
TARGET_INITIAL_PER_DAY = 40.0
HORIZON_MINUTES = 10
STEP_DAYS = 14
MAX_ATTEMPTS = 5
HOLDOUTS = ("validation_first_late", "validation_second", "old_oos", "recent")

# This set is fixed before inspecting any holdout.  It is intentionally much
# smaller than v21.FEATURE_COLUMNS so that the extra model is a residual
# sanity check, not another high-dimensional search surface.
RAW_FEATURES = (
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "ret_48",
    "rsi_6",
    "rsi_14",
    "z_20",
    "return_vol_12",
    "buy_imbalance_6",
    "path_up_rate_5",
    "path_return_vol_5",
    "ctx_ret_10",
    "ctx_ret_30",
    "ctx_ret_60",
    "tech_macd_hist",
    "tech_adx_14",
    "tech_bb_pos_24",
    "cross_return_diff_6",
    "cross_return_diff_48",
    "cross_corr_24",
    "symbol_is_eth",
)

# A small predeclared family.  alpha=0 is an explicit control and is useful
# for checking that the V189 route is reproduced exactly.
MODEL_KINDS = ("logit", "hist_low")
ALPHAS = (0.00, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30)


def _estimator(kind: str):
    if kind == "logit":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(
                        C=0.25,
                        max_iter=400,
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


def _raw_predictions(events: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, kind: str) -> pd.DataFrame:
    """Fit the independent model only with rows whose labels are known."""
    pieces: list[pd.DataFrame] = []
    cursor = pd.Timestamp(start)
    end = pd.Timestamp(end)
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        train = events[
            (events["event_time"] < cursor)
            & (events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= cursor)
        ]
        evaluation = events[
            (events["event_time"] >= cursor)
            & (events["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES) <= block_end)
        ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            cursor = block_end
            continue
        model = _estimator(kind)
        model.fit(train[list(RAW_FEATURES)], train["label"].astype(int))
        p_up = model.predict_proba(evaluation[list(RAW_FEATURES)])[:, 1]
        output = evaluation[["event_time", "symbol"]].copy()
        output["p_up__raw_model"] = p_up
        pieces.append(output)
        print(
            json.dumps(
                {
                    "status": "raw_rolling_fit",
                    "kind": kind,
                    "cutoff": cursor.isoformat(),
                    "train_rows": int(len(train)),
                    "evaluation_rows": int(len(evaluation)),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        cursor = block_end
    if not pieces:
        raise RuntimeError(f"no raw predictions for {kind} {start} {end}")
    return pd.concat(pieces, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _attach_raw(frame: pd.DataFrame, raw_predictions: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.merge(
        raw_predictions,
        on=["event_time", "symbol"],
        how="left",
        validate="one_to_one",
    )
    missing = int(output["p_up__raw_model"].isna().sum())
    if missing:
        raise RuntimeError(f"raw model predictions missing for {missing} frame rows")
    return output


def _blend(frame: pd.DataFrame, alpha: float) -> pd.DataFrame:
    output = frame.copy()
    base = output["p_up__blend_candidate"].astype(float).to_numpy()
    raw = output["p_up__raw_model"].astype(float).to_numpy()
    p_up = (1.0 - float(alpha)) * base + float(alpha) * raw
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output


def _v189_baseline_config() -> tuple[dict, float]:
    # This is the V189 candidate selected on its earliest validation segment.
    config = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
    return config, 0.06


def _simulate(frame: pd.DataFrame, config: dict, margin: float) -> dict:
    stats, _ = v189._simulate(frame, config, margin)
    return stats


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _candidate_name(kind: str, alpha: float) -> str:
    return f"{kind}_a{alpha:.2f}"


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    segments = v173._load_segments()
    validation_early, validation_late = v92._split_validation(
        segments["validation_first"]
    )
    target_frames = {
        "validation_first_early": validation_early,
        "validation_first_late": validation_late,
        "validation_second": segments["validation_second"],
        "old_oos": segments["old_oos"],
        "recent": segments["recent"],
    }

    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    missing_features = [name for name in RAW_FEATURES if name not in events.columns]
    if missing_features:
        raise RuntimeError(f"raw event features missing: {missing_features}")

    # Each segment is predicted from a model trained causally from the full
    # history before that segment.  The segment-specific model fit is also
    # what makes the outer late/OOS comparisons honest.
    attached: dict[str, dict[str, pd.DataFrame]] = {}
    for segment_name, frame in target_frames.items():
        start = pd.Timestamp(frame["event_time"].min())
        end = pd.Timestamp(frame["event_time"].max()) + pd.Timedelta(minutes=HORIZON_MINUTES)
        attached[segment_name] = {}
        for kind in MODEL_KINDS:
            raw_prediction = _raw_predictions(events, start, end, kind)
            attached[segment_name][kind] = _attach_raw(frame, raw_prediction)

    config, margin = _v189_baseline_config()
    inner_rows: list[dict] = []
    for kind in MODEL_KINDS:
        for alpha in ALPHAS:
            candidate = _blend(attached["validation_first_early"][kind], alpha)
            stats = _simulate(candidate, config, margin)
            inner_rows.append(
                {
                    "candidate": _candidate_name(kind, alpha),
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
    selected_kind = str(selected["kind"])
    selected_alpha = float(selected["alpha"])
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        candidate = _blend(attached[holdout][selected_kind], selected_alpha)
        candidate_stats = _simulate(candidate, config, margin)
        baseline_stats = _simulate(target_frames[holdout], config, margin)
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
    guard = bool(capacity_ok and no_worse and strict)
    zero_five_loss = bool((outer["candidate_failed_campaigns"] == 0).all())

    inner["selected_on_early_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    inner["promoted"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)

    inner.to_csv(RESULTS_DIR / "nested_early_frontier_v193.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v193.csv", index=False, encoding="utf-8-sig")
    metadata = {
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "raw_features": list(RAW_FEATURES),
        "model_kinds": list(MODEL_KINDS),
        "alphas": list(ALPHAS),
        "selection_segment": "earliest half of validation_first",
        "selected_candidate": selected_name,
        "selected_kind": selected_kind,
        "selected_alpha": selected_alpha,
        "outer_guard": guard,
        "zero_five_loss": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
    }
    (RESULTS_DIR / "run_metadata_v193.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m低维因果概率融合探针 V193",
        "",
        "V193在V189冻结的单全局订单、结算等待和最多5次总尝试控制器上，只增加一个低维 pooled 10m 模型。模型每14天因果重训，融合权重只由validation_first最早子段选择；validation_first后半、old OOS和recent均为外层留出。",
        f"最早验证选择：`{selected_name}`；候选数：`{len(inner)}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189_any_after2_m0.06'}`。",
        f"外层是否全部做到5次内至少命中：`{'是' if zero_five_loss else '否'}`。",
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整早期验证前沿见 `nested_early_frontier_v193.csv`；外层比较见 `nested_outer_comparison_v193.csv`。",
        "该探针若外层保护失败，不把局部验证改善升级为执行规则。",
    ]
    (RESULTS_DIR / "REPORT_V193.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "PASS",
                "selected_candidate": selected_name,
                "outer_guard": guard,
                "zero_five_loss": zero_five_loss,
                "promoted": selected_name if guard else "baseline_v189_any_after2_m0.06",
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
