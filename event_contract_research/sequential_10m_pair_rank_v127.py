#!/usr/bin/env python3
"""V127: causal pairwise ranking for the one-order-per-slot controller.

The existing classifier predicts BTC and ETH correctness independently and
then picks the larger score.  V127 tests one different, predeclared idea:
train a LightGBM pairwise ranker on the two candidates that share each 10m
timestamp.  The ranker only changes which already-eligible asset is selected;
the V93 model directions, thresholds, same-direction gate, retry rule, and
five-total-attempt controller are frozen.

This directly matches the global-capacity constraint and uses only labels
whose 10-minute outcomes were known at each 14-day refit cutoff.  It is a
single ablation, not a hyperparameter/feature search.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMRanker


MODULE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(MODULE_DIR))

import sequential_10m_empirical_risk_v74 as v74  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_state_policy_v70 as v70  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v127"
HORIZON_MINUTES = 10
STEP_DAYS = 14
TARGET_INITIAL_PER_DAY = 40.0
VARIANT_NAME = "pairwise_lgbm_rank_v127"
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

RANK_FEATURES = list(
    dict.fromkeys(
        [
            *v21.FEATURE_COLUMNS,
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
            "symbol_code",
            "hour_sin_rank",
            "hour_cos_rank",
        ]
    )
)


def _base_prediction_frame(frame: pd.DataFrame, p_up: str, p_correct: str, pred: str) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output["p_up__blend_candidate"] = output[p_up].astype(float)
    output["p_correct__blend_candidate"] = output[p_correct].astype(float)
    output["predicted_label__blend_candidate"] = output[pred].astype(int)
    return output[
        [
            "event_time",
            "symbol",
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ]
    ].drop_duplicates(["event_time", "symbol"])


def _load_base_predictions() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    historical, _, _ = v74._load()
    validation_components, old_components = v77._load()
    validation = v77._blend(
        validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75
    )
    old_oos = v77._blend(
        old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75
    )
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    return (
        _base_prediction_frame(historical, "p_up", "p_correct", "predicted_label"),
        _base_prediction_frame(
            validation,
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ),
        _base_prediction_frame(
            old_oos,
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ),
        _base_prediction_frame(
            recent,
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ),
    )


def _build_frame() -> tuple[pd.DataFrame, dict[str, pd.DataFrame]]:
    historical_p, validation_p, old_p, recent_p = _load_base_predictions()
    events = v94._build_events()
    events = events[events["horizon_minutes"].eq(HORIZON_MINUTES)].copy()
    event_columns = ["event_time", "symbol", "label", "future_return", *v21.FEATURE_COLUMNS]
    event_frame = events[event_columns].copy()
    parts = [historical_p, validation_p, old_p, recent_p]
    predictions = pd.concat(parts, ignore_index=True).drop_duplicates(
        ["event_time", "symbol"], keep="last"
    )
    frame = event_frame.merge(
        predictions,
        on=["event_time", "symbol"],
        how="inner",
        validate="one_to_one",
    ).sort_values(["event_time", "symbol"]).reset_index(drop=True)
    hour = frame["event_time"].dt.hour + frame["event_time"].dt.minute / 60.0
    frame["symbol_code"] = frame["symbol"].eq("BTCUSDT").astype(float)
    frame["hour_sin_rank"] = np.sin(2.0 * np.pi * hour / 24.0)
    frame["hour_cos_rank"] = np.cos(2.0 * np.pi * hour / 24.0)
    missing = [column for column in RANK_FEATURES if column not in frame.columns]
    if missing:
        raise RuntimeError(f"missing rank features: {missing[:10]}")
    validation_start = validation_p["event_time"].min()
    old_start = old_p["event_time"].min()
    old_end = old_p["event_time"].max()
    recent_start = recent_p["event_time"].min()
    recent_end = recent_p["event_time"].max()
    segments = {
        "validation": frame[frame["event_time"].ge(validation_start) & frame["event_time"].lt(old_start)].copy(),
        "old_oos": frame[frame["event_time"].ge(old_start) & frame["event_time"].le(old_end)].copy(),
        "recent": frame[frame["event_time"].ge(recent_start) & frame["event_time"].le(recent_end)].copy(),
    }
    return frame, segments


def _ranker() -> LGBMRanker:
    return LGBMRanker(
        objective="lambdarank",
        metric="ndcg",
        ndcg_at=[1, 2],
        n_estimators=140,
        learning_rate=0.04,
        num_leaves=15,
        min_child_samples=70,
        reg_alpha=0.15,
        reg_lambda=3.0,
        random_state=127,
        n_jobs=1,
        verbosity=-1,
    )


def _fit_predict(frame: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    cursor = start
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        label_end = frame["event_time"] + pd.Timedelta(minutes=HORIZON_MINUTES)
        train = frame[(frame["event_time"] < cursor) & label_end.le(cursor)].copy()
        evaluation = frame[
            frame["event_time"].ge(cursor) & label_end.le(block_end)
        ].copy()
        train_counts = train.groupby("event_time", sort=True).size()
        eval_counts = evaluation.groupby("event_time", sort=True).size()
        train = train[train["event_time"].isin(train_counts[train_counts.eq(2)].index)].copy()
        evaluation = evaluation[
            evaluation["event_time"].isin(eval_counts[eval_counts.eq(2)].index)
        ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            cursor = block_end
            continue
        train = train.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        evaluation = evaluation.sort_values(["event_time", "symbol"]).reset_index(drop=True)
        target = train["predicted_label__blend_candidate"].eq(train["label"]).astype(int)
        groups = train.groupby("event_time", sort=True).size().to_numpy(dtype=int)
        model = _ranker()
        model.fit(train[RANK_FEATURES], target, group=groups)
        evaluation["rank_score"] = model.predict(evaluation[RANK_FEATURES])
        print(
            json.dumps(
                {
                    "status": "rank_fit",
                    "cutoff": cursor.isoformat(),
                    "train_rows": len(train),
                    "train_groups": len(groups),
                    "evaluation_rows": len(evaluation),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        parts.append(evaluation[
            [
                "event_time",
                "symbol",
                "label",
                "future_return",
                "cross_return_diff_48",
                "p_up__blend_candidate",
                "p_correct__blend_candidate",
                "predicted_label__blend_candidate",
                "rank_score",
            ]
        ])
        cursor = block_end
    if not parts:
        raise RuntimeError("pair ranker produced no predictions")
    return pd.concat(parts, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _ranked_candidates(
    context,
    base_score: np.ndarray,
    rank_score: np.ndarray,
    threshold_by_symbol: dict[str, float] | None,
    threshold: float | None,
    adjustments: tuple[dict, ...] = (),
) -> np.ndarray:
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    output = np.full(context.n_times, -1, dtype=np.int32)
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        if threshold_by_symbol is None:
            row_thresholds = np.full(hi - lo, float(threshold), dtype=float)
        else:
            row_thresholds = np.asarray(
                [float(threshold_by_symbol[str(symbol)]) for symbol in context.symbols[lo:hi]],
                dtype=float,
            )
        for adjustment in adjustments:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[context.symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(base_score[lo:hi])
            & (base_score[lo:hi] >= row_thresholds)
            & np.isfinite(rank_score[lo:hi])
        )
        if len(eligible):
            order = np.lexsort((-base_score[lo:hi][eligible], -rank_score[lo:hi][eligible]))
            output[time_index] = lo + int(eligible[order[0]])
    return output


def _simulate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    context = v92._prepare(frame, POLICY)["context"]
    work = context.frame
    base_score = work["p_correct__blend_candidate"].astype(float).to_numpy()
    rank_score = work["rank_score"].astype(float).to_numpy()
    prepared = v92._prepare(frame, POLICY)
    prepared["initial_candidates"] = _ranked_candidates(
        context,
        base_score,
        rank_score,
        POLICY["initial_thresholds"],
        None,
        tuple(POLICY["adjustments"]),
    )
    retry_threshold = min(v92.RETRY_THRESHOLDS.values())
    prepared["retry_candidates"] = _ranked_candidates(
        context,
        base_score,
        rank_score,
        None,
        retry_threshold,
    )
    return v70._simulate(prepared, ("current",) * 4, with_routes=True)


def _stats_with_prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frame, segments = _build_frame()
    prediction_end = max(segment["event_time"].max() for segment in segments.values()) + pd.Timedelta(minutes=1)
    validation_start = segments["validation"]["event_time"].min()
    cache = RESULTS_DIR / "predictions_pair_rank_v127.csv"
    if cache.exists():
        ranked = pd.read_csv(cache, parse_dates=["event_time"])
        ranked["event_time"] = pd.to_datetime(ranked["event_time"], utc=True)
    else:
        ranked = _fit_predict(frame, validation_start, prediction_end)
        ranked.to_csv(cache, index=False, encoding="utf-8-sig")

    ranked_segments = {
        "validation": ranked[ranked["event_time"].lt(segments["old_oos"]["event_time"].min())].copy(),
        "old_oos": ranked[
            ranked["event_time"].ge(segments["old_oos"]["event_time"].min())
            & ranked["event_time"].le(segments["old_oos"]["event_time"].max())
        ].copy(),
        "recent": ranked[
            ranked["event_time"].ge(segments["recent"]["event_time"].min())
            & ranked["event_time"].le(segments["recent"]["event_time"].max())
        ].copy(),
    }
    val_first, val_second = v92._split_validation(ranked_segments["validation"])
    ranked_segments["validation_first"] = val_first
    ranked_segments["validation_second"] = val_second

    base_validation_components, base_old_components = v77._load()
    baseline_segments = {
        "validation": v77._blend(base_validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75),
        "old_oos": v77._blend(base_old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75),
        "recent": pd.read_csv(v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]),
    }
    baseline_segments["validation"]["event_time"] = pd.to_datetime(baseline_segments["validation"]["event_time"], utc=True)
    baseline_segments["old_oos"]["event_time"] = pd.to_datetime(baseline_segments["old_oos"]["event_time"], utc=True)
    baseline_segments["recent"]["event_time"] = pd.to_datetime(baseline_segments["recent"]["event_time"], utc=True)
    b_first, b_second = v92._split_validation(baseline_segments["validation"])
    baseline_segments["validation_first"] = b_first
    baseline_segments["validation_second"] = b_second

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    for variant, source in (("baseline_v93", baseline_segments), (VARIANT_NAME, ranked_segments)):
        row = {"variant": variant}
        for segment in ("validation_first", "validation_second", "validation", "old_oos", "recent"):
            if variant == "baseline_v93":
                stats, audit = v92._simulate(source[segment], POLICY, with_routes=True)
            else:
                stats, audit = _simulate(source[segment])
            row.update(_stats_with_prefix(segment, stats))
            audits[(variant, segment)] = audit
        rows.append(row)
        print(
            json.dumps(
                {
                    "status": "variant",
                    "variant": variant,
                    "old_failures": int(row["old_oos_failed_campaigns"]),
                    "recent_failures": int(row["recent_failed_campaigns"]),
                    "old_per_day": float(row["old_oos_initial_signals_per_day"]),
                    "recent_per_day": float(row["recent_initial_signals_per_day"]),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    frontier = pd.DataFrame(rows)
    baseline = frontier[frontier["variant"].eq("baseline_v93")].iloc[0]
    candidate = frontier[frontier["variant"].eq(VARIANT_NAME)].iloc[0]
    guard_pass = bool(
        candidate["validation_first_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and candidate["validation_second_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and candidate["old_oos_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and candidate["recent_initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        and candidate["old_oos_failed_campaigns"] <= baseline["old_oos_failed_campaigns"]
        and candidate["recent_failed_campaigns"] <= baseline["recent_failed_campaigns"]
        and candidate["old_oos_incomplete_campaigns"] == 0
        and candidate["recent_incomplete_campaigns"] == 0
    )
    frontier["guard_pass"] = [0, int(guard_pass)]
    frontier["promoted"] = [0, int(guard_pass)]
    frontier.to_csv(RESULTS_DIR / "pair_rank_frontier_v127.csv", index=False, encoding="utf-8-sig")
    for segment in ("old_oos", "recent"):
        audit = audits[(VARIANT_NAME, segment)].copy()
        audit.insert(0, "variant", VARIANT_NAME)
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v127.csv",
            index=False,
            encoding="utf-8-sig",
        )

    report = [
        "# 严格10m成对排序探针 V127",
        "",
        "V127只改变同一10m时间点BTC/ETH候选的排序，V93方向、门槛、同向门控、补仓方向和最多5笔控制器均冻结。",
        "成对排序模型按14天因果走步训练，训练标签是当时冻结方向是否正确；旧OOS和最新窗口不参与选择。",
        "",
        f"留出守门通过：`{'是' if guard_pass else '否'}`；最终保留：`{'V127' if guard_pass else 'V93'}`。",
        "",
        pd.DataFrame([baseline, candidate]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`pair_rank_frontier_v127.csv`；逐战役审计：`signal_audit_old_oos_v127.csv`、`signal_audit_recent_v127.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V127.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v127.json").write_text(
        json.dumps(
            {
                "variant": VARIANT_NAME,
                "horizon_minutes": HORIZON_MINUTES,
                "step_days": STEP_DAYS,
                "rank_features": RANK_FEATURES,
                "policy": POLICY,
                "guard_pass": guard_pass,
                "promoted": "V127" if guard_pass else "V93",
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
                "guard_pass": guard_pass,
                "promoted": "V127" if guard_pass else "V93",
                "old_failures": int(candidate["old_oos_failed_campaigns"]),
                "recent_failures": int(candidate["recent_failed_campaigns"]),
                "old_per_day": float(candidate["old_oos_initial_signals_per_day"]),
                "recent_per_day": float(candidate["recent_initial_signals_per_day"]),
                "results_dir": str(RESULTS_DIR),
            },
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
