#!/usr/bin/env python3
"""V207: strictly-prior campaign-risk ranking on top of V189.

Earlier risk probes either used the older V167 route or gated out signals,
which could sacrifice the 40/day capacity boundary.  V207 freezes V189's
initial thresholds, fallback, retry route, settlement ordering and five-total-
attempt controller.  It trains a small model on completed V189 campaign
outcomes before each evaluation window, then only ranks the already eligible
BTC/ETH candidates in the same 10m slot by predicted five-loss risk.  Ranking
does not reject a slot, so capacity is unchanged unless the campaign state
itself changes.

The model family is tiny and predeclared (logistic or regularized HistGB); the
late validation half selects the family and later windows are holdouts.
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
import probe_v201_v189_threshold_frontier as v201  # noqa: E402
import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v207"
TARGET_INITIAL_PER_DAY = 40.0
MAX_ATTEMPTS = 5
RETRY_CONFIG = next(item for item in v189.CONFIGS if item["name"] == "any_after2")
RETRY_MARGIN = 0.06
HOLDOUTS = v201.HOLDOUTS
MODEL_KINDS = ("logistic_risk", "hist_low_risk")

# Fixed before the outer windows are inspected.  These are a compact subset
# of completed-bar/1m-path/flow/technical/cross-asset descriptors, plus the
# frozen V189 score and symbol/time state.
RISK_FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "ret_1",
    "ret_3",
    "ret_6",
    "ret_12",
    "ret_24",
    "ret_48",
    "buy_imbalance_6",
    "buy_imbalance_24",
    "buy_ratio_change_3",
    "path_ret_1",
    "path_up_rate_5",
    "path_buy_imbalance_5",
    "path_close_pos_5",
    "path_vwap_gap_5",
    "ctx_ret_10",
    "ctx_ret_30",
    "ctx_ret_60",
    "ctx_vol_10",
    "ctx_vol_30",
    "ctx_vol_60",
    "tech_ema_gap_5_13",
    "tech_macd_hist",
    "tech_adx_14",
    "tech_di_spread_14",
    "tech_bb_pos_24",
    "tech_return_vol_24",
    "tech_up_rate_24",
    "tech_vol_ratio_6_24",
    "cross_corr_24",
    "cross_relative_vol_24",
    "hour_sin",
    "hour_cos",
    "is_btc",
)


def _load_frames() -> dict[str, pd.DataFrame]:
    return v201._frames()


def _enrich(frames: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    raw_features = [
        name
        for name in RISK_FEATURES
        if name not in {
            "p_correct__blend_candidate",
            "p_up__blend_candidate",
            "predicted_label__blend_candidate",
            "cross_return_diff_48",
            "hour_sin",
            "hour_cos",
            "is_btc",
        }
    ]
    missing = [name for name in raw_features if name not in events.columns]
    if missing:
        raise RuntimeError(f"raw risk feature columns missing: {missing}")
    extra = events[["event_time", "symbol", *raw_features]].copy()
    output: dict[str, pd.DataFrame] = {}
    for name, frame in frames.items():
        work = frame.copy()
        work["event_time"] = pd.to_datetime(work["event_time"], utc=True)
        work = work.merge(
            extra,
            on=["event_time", "symbol"],
            how="left",
            validate="one_to_one",
        )
        hours = work["event_time"].dt.hour + work["event_time"].dt.minute / 60.0
        work["hour_sin"] = np.sin(2.0 * np.pi * hours / 24.0)
        work["hour_cos"] = np.cos(2.0 * np.pi * hours / 24.0)
        work["is_btc"] = work["symbol"].eq("BTCUSDT").astype(float)
        missing_rows = int(work[list(RISK_FEATURES)].isna().all(axis=1).sum())
        if missing_rows:
            raise RuntimeError(f"risk features missing on {name}: {missing_rows} rows")
        output[name] = work.sort_values(["event_time", "symbol"]).reset_index(drop=True)
    return output


def _training_rows(frames: list[pd.DataFrame]) -> pd.DataFrame:
    pieces: list[pd.DataFrame] = []
    for frame in frames:
        _, audit = v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
        complete = audit[
            pd.to_numeric(audit["route_complete"], errors="coerce").eq(1)
        ].copy()
        if complete.empty:
            continue
        complete["initial_time"] = pd.to_datetime(complete["initial_time"], utc=True)
        keys = frame[["event_time", "symbol", *RISK_FEATURES]].rename(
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
        raise RuntimeError("no completed V189 campaign rows for risk training")
    return pd.concat(pieces, ignore_index=True)


def _estimator(kind: str):
    if kind == "logistic_risk":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                (
                    "classifier",
                    LogisticRegression(
                        C=0.05,
                        class_weight="balanced",
                        max_iter=2000,
                        random_state=207,
                    ),
                ),
            ]
        )
    if kind == "hist_low_risk":
        return Pipeline(
            [
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "classifier",
                    HistGradientBoostingClassifier(
                        max_iter=100,
                        learning_rate=0.035,
                        max_leaf_nodes=5,
                        min_samples_leaf=80,
                        l2_regularization=8.0,
                        random_state=207,
                    ),
                ),
            ]
        )
    raise ValueError(kind)


def _fit_model(frames: list[pd.DataFrame], kind: str):
    training = _training_rows(frames)
    y = training["campaign_failure_5"].astype(int)
    if y.nunique() < 2 or int(y.sum()) < 2:
        raise RuntimeError(f"insufficient failure labels for {kind}: {int(y.sum())}")
    model = _estimator(kind)
    model.fit(training[list(RISK_FEATURES)], y)
    return model, {
        "train_rows": int(len(training)),
        "train_failures": int(y.sum()),
        "train_failure_rate": float(y.mean()),
    }


def _candidate_indices(prepared: dict) -> np.ndarray:
    """Rebuild all ordinary V92 eligible rows, not just V92's argmax row."""
    context = prepared["context"]
    symbols = context.symbols
    scores = prepared["scores"]
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    thresholds = v162.POLICY["initial_thresholds"]
    hours = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)
    output: list[np.ndarray] = []
    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]], dtype=float
        )
        for adjustment in v162.POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(hours[time_index]):
                row_thresholds[symbols[lo:hi] == str(adjustment["symbol"])] += float(
                    adjustment["delta"]
                )
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= row_thresholds)
        )
        output.append((lo + eligible).astype(np.int32))
    return np.asarray(output, dtype=object)


def _prepare_with_risk(frame: pd.DataFrame, model) -> dict:
    prepared = v92._prepare(frame, v162.POLICY)
    base_initial, fallback_times = v173.v166._fallback_candidates(prepared)
    prepared["fallback_times"] = fallback_times
    if model is None:
        prepared["initial_candidates"] = base_initial
        return prepared

    context = prepared["context"]
    risk = model.predict_proba(context.frame[list(RISK_FEATURES)])[:, 1]
    candidates_by_time = _candidate_indices(prepared)
    initial = base_initial.copy()
    for time_index, eligible in enumerate(candidates_by_time):
        if len(eligible) == 0:
            continue
        local_risk = risk[eligible]
        local_score = prepared["scores"][eligible]
        finite = np.isfinite(local_risk)
        if not finite.any():
            continue
        eligible = eligible[finite]
        local_risk = local_risk[finite]
        local_score = local_score[finite]
        # Lowest predicted campaign-failure risk first; frozen score breaks
        # ties so the control is approached when risk estimates are flat.
        order = np.lexsort((-local_score, local_risk))
        initial[time_index] = int(eligible[order[0]])
    prepared["initial_candidates"] = initial
    prepared["risk_failure"] = risk
    return prepared


def _simulate(frame: pd.DataFrame, model=None) -> tuple[dict, pd.DataFrame]:
    old_prepare = v173.v166._prepare_with_fallback
    v173.v166._prepare_with_fallback = lambda current: _prepare_with_risk(current, model)
    try:
        return v189._simulate(frame, RETRY_CONFIG, RETRY_MARGIN)
    finally:
        v173.v166._prepare_with_fallback = old_prepare


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    frames = _enrich(_load_frames())
    training_sets = {
        "validation_first_late": [frames["validation_first_early"]],
        "validation_second": [
            frames["validation_first_early"],
            frames["validation_first_late"],
        ],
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

    scored: dict[str, dict[str, pd.DataFrame]] = {}
    fit_meta: dict[str, dict] = {}
    for target, train_frames in training_sets.items():
        scored[target] = {}
        fit_meta[target] = {}
        for kind in MODEL_KINDS:
            model, meta = _fit_model(train_frames, kind)
            scored[target][kind] = frames[target]
            fit_meta[target][kind] = {"model": model, **meta}

    inner_rows: list[dict] = []
    control_stats, _ = _simulate(frames["validation_first_late"], None)
    inner_rows.append({"candidate": "control_v189", **_prefix("stats", control_stats)})
    for kind in MODEL_KINDS:
        stats, _ = _simulate(
            scored["validation_first_late"][kind],
            fit_meta["validation_first_late"][kind]["model"],
        )
        inner_rows.append({"candidate": kind, **_prefix("stats", stats)})
    inner = pd.DataFrame(inner_rows)
    eligible = inner[inner["stats_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)].copy()
    pool = eligible if not eligible.empty else inner.copy()
    selected = pool.sort_values(
        ["stats_failed_campaigns", "stats_incomplete_campaigns", "stats_first_accuracy", "stats_initial_signals_per_day", "candidate"],
        ascending=[True, True, False, False, True],
    ).iloc[0]
    selected_name = str(selected["candidate"])

    outer_rows: list[dict] = []
    for holdout in HOLDOUTS:
        if selected_name == "control_v189":
            candidate_stats, _ = _simulate(frames[holdout], None)
        else:
            candidate_stats, _ = _simulate(
                scored[holdout][selected_name],
                fit_meta[holdout][selected_name]["model"],
            )
        baseline_stats, _ = _simulate(frames[holdout], None)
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
    inner["selected_on_late_validation"] = inner["candidate"].eq(selected_name).astype(int)
    inner["outer_guard"] = int(guard)
    outer["capacity_ok"] = int(capacity_ok)
    outer["no_worse"] = int(no_worse)
    outer["strict_improvement"] = int(strict)
    outer["zero_five_loss"] = int(zero_five_loss)
    outer["outer_guard"] = int(guard)
    inner.to_csv(RESULTS_DIR / "nested_selection_frontier_v207.csv", index=False, encoding="utf-8-sig")
    outer.to_csv(RESULTS_DIR / "nested_outer_comparison_v207.csv", index=False, encoding="utf-8-sig")

    public_meta = {
        target: {
            kind: {key: value for key, value in meta.items() if key != "model"}
            for kind, meta in kinds.items()
        }
        for target, kinds in fit_meta.items()
    }
    metadata = {
        "base_route": "V189 any_after2 margin 0.06",
        "ranking_only": True,
        "risk_features": list(RISK_FEATURES),
        "model_kinds": list(MODEL_KINDS),
        "training_is_strictly_prior": True,
        "fit_metadata": public_meta,
        "single_order_per_10m_slot": True,
        "wait_for_previous_result": True,
        "max_total_attempts": MAX_ATTEMPTS,
        "max_topups": MAX_ATTEMPTS - 1,
        "selected_candidate": selected_name,
        "outer_guard": guard,
        "zero_five_loss_on_outer": zero_five_loss,
        "promoted": selected_name if guard else "baseline_v189",
    }
    (RESULTS_DIR / "run_metadata_v207.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, default=str) + "\n",
        encoding="utf-8",
    )
    report = [
        "# 严格10m V189战役风险排序 V207",
        "",
        "V207冻结V189初始门槛、单资产回退、any_after2/margin=0.06补仓、等待结算和最多5次总尝试；风险模型只按更早完整战役训练，并只在同一10m槽内给已经合格的BTC/ETH候选排序，不过滤槽位。",
        f"晚验证选择：`{selected_name}`；外层保护：`{'PASS' if guard else 'FAIL'}`；实际保留：`{selected_name if guard else 'baseline_v189'}`。",
        f"外层四段容量≥40/天：`{'PASS' if capacity_ok else 'FAIL'}`；外层五错全零：`{'PASS' if zero_five_loss else 'FAIL'}`。",
        "",
        inner.to_markdown(index=False, floatfmt=".4f"),
        "",
        outer.to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整选择与外层结果见 `nested_selection_frontier_v207.csv` 和 `nested_outer_comparison_v207.csv`。",
    ]
    (RESULTS_DIR / "REPORT_V207.md").write_text("\n".join(report) + "\n", encoding="utf-8")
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
