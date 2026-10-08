#!/usr/bin/env python3
"""V171: causal campaign-success ranking on top of the frozen V167 route.

The target is the actual campaign outcome: whether the fixed V167 controller
fails all five allowed attempts. A small logistic model is trained only on
earlier completed campaigns. At a new 10m slot it ranks the already eligible
BTC/ETH candidates by estimated campaign-failure risk; it never uses labels
from the current or future window. V167's one-order/settlement/five-attempt
controller and its fixed opposite retry fallback remain unchanged.

This is a deliberately narrow probe. It is promoted only if all four
chronological segments retain at least 40 initial campaigns per day, no
failure or incomplete count increases, and at least one segment improves.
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

import sequential_10m_hedged_retry_v162 as v162  # noqa: E402
import sequential_10m_opposite_retry_fallback_v167 as v167  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v171"
TARGET_INITIAL_PER_DAY = 40.0
SEGMENTS = ("validation_first", "validation_second", "old_oos", "recent")
POLICY = v162.POLICY
RISK_FEATURES = (
    "p_correct__blend_candidate",
    "p_up__blend_candidate",
    "predicted_label__blend_candidate",
    "cross_return_diff_48",
    "ret_1",
    "ret_3",
    "ret_6",
    "path_ret_3",
    "path_ret_10",
    "ctx_ret_10",
    "ctx_ret_30",
    "ctx_ret_60",
    "tech_return_vol_12",
    "tech_direction_run",
    "cross_return_mean_48",
    "hour_sin",
    "hour_cos",
    "is_btc",
)


def _utc(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    return output


def _load_segments() -> dict[str, pd.DataFrame]:
    validation, old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv",
        parse_dates=["event_time"],
    )
    validation, old, recent = map(_utc, (validation, old, recent))
    first, second = v92._split_validation(validation)
    return {
        "validation_first": first.reset_index(drop=True),
        "validation_second": second.reset_index(drop=True),
        "old_oos": old.reset_index(drop=True),
        "recent": recent.reset_index(drop=True),
    }


def _add_causal_features(
    segments: dict[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    events = v94._build_events()
    feature_names = [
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
    extra = events[["event_time", "symbol", *feature_names]].copy()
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


def _campaign_training_rows(frames: list[pd.DataFrame]) -> pd.DataFrame:
    pieces: list[pd.DataFrame] = []
    for frame in frames:
        _, audit, _ = v167._simulate_candidate(frame)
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
        raise RuntimeError("no completed campaign rows for risk training")
    return pd.concat(pieces, ignore_index=True)


def _fit_risk_model(frames: list[pd.DataFrame]) -> tuple[Pipeline, dict]:
    training = _campaign_training_rows(frames)
    y = training["campaign_failure_5"].astype(int)
    if y.nunique() < 2 or int(y.sum()) < 2:
        raise RuntimeError("campaign risk training has too few failure labels")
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
                    random_state=171,
                ),
            ),
        ]
    )
    model.fit(training[list(RISK_FEATURES)], y)
    return model, {
        "train_rows": int(len(training)),
        "train_failures": int(y.sum()),
        "train_failure_rate": float(y.mean()),
    }


def _all_initial_candidates(
    prepared: dict,
    risk: np.ndarray,
) -> np.ndarray:
    context = prepared["context"]
    scores = prepared["scores"]
    symbols = context.symbols
    gate = context.gate_mask("blend_candidate", "symbol_same_direction")
    output = np.full(context.n_times, -1, dtype=np.int32)
    thresholds = POLICY["initial_thresholds"]
    blocks = np.asarray([timestamp.hour // 4 for timestamp in context.times], dtype=int)

    for time_index in range(context.n_times):
        lo, hi = int(context.starts[time_index]), int(context.ends[time_index])
        row_thresholds = np.asarray(
            [float(thresholds[str(symbol)]) for symbol in symbols[lo:hi]],
            dtype=float,
        )
        for adjustment in POLICY["adjustments"]:
            if int(adjustment["hour_block_utc"]) == int(blocks[time_index]):
                row_thresholds[
                    symbols[lo:hi] == str(adjustment["symbol"])
                ] += float(adjustment["delta"])
        eligible = np.flatnonzero(
            gate[lo:hi]
            & np.isfinite(scores[lo:hi])
            & (scores[lo:hi] >= row_thresholds)
        )
        if len(eligible):
            local_risk = risk[lo:hi][eligible]
            local_score = scores[lo:hi][eligible]
            finite = np.isfinite(local_risk)
            if finite.any():
                eligible = eligible[finite]
                local_risk = local_risk[finite]
                local_score = local_score[finite]
                order = np.lexsort((-local_score, local_risk))
                output[time_index] = lo + int(eligible[order[0]])
            else:
                output[time_index] = lo + int(
                    eligible[np.argmax(local_score)]
                )
            continue

        # Preserve V166's only capacity fallback when consensus is absent.
        values = scores[lo:hi]
        if len(values) < 2 or not np.all(np.isfinite(values)):
            continue
        order = np.argsort(values)[::-1]
        best, second = int(order[0]), int(order[1])
        if (
            float(values[best]) >= v167.v166.FALLBACK_MIN_SCORE
            and float(values[best] - values[second])
            >= v167.v166.FALLBACK_MIN_MARGIN
        ):
            output[time_index] = lo + best
    return output


def _prepare_with_risk(frame: pd.DataFrame, model: Pipeline) -> dict:
    prepared = v92._prepare(frame, POLICY)
    context_frame = prepared["context"].frame
    risk = model.predict_proba(context_frame[list(RISK_FEATURES)])[:, 1]
    prepared["risk_failure"] = risk
    prepared["initial_candidates"] = _all_initial_candidates(prepared, risk)
    return prepared


def _simulate_with_risk(
    frame: pd.DataFrame, model: Pipeline
) -> tuple[dict, pd.DataFrame]:
    old_prepare = v162._prepare
    old_choose = v162._choose
    v162._prepare = lambda current: _prepare_with_risk(current, model)
    v162._choose = v167._choose_with_opposite_fallback
    try:
        return v162._simulate(frame, v167.ROUTE, with_routes=True)
    finally:
        v162._prepare = old_prepare
        v162._choose = old_choose


def _stats_row(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    segments = _add_causal_features(_load_segments())
    baseline_stats: dict[str, dict] = {}
    baseline_audits: dict[str, pd.DataFrame] = {}
    for name in SEGMENTS:
        baseline_stats[name], baseline_audits[name], _ = v167._simulate_candidate(
            segments[name]
        )

    risk_stats = dict(baseline_stats)
    risk_audits = dict(baseline_audits)
    metadata: dict[str, dict] = {}
    training_sets = {
        "validation_second": ["validation_first"],
        "old_oos": ["validation_first", "validation_second"],
        "recent": ["validation_first", "validation_second", "old_oos"],
    }
    for target, train_names in training_sets.items():
        model, meta = _fit_risk_model([segments[name] for name in train_names])
        stats, audit = _simulate_with_risk(segments[target], model)
        risk_stats[target] = stats
        risk_audits[target] = audit
        metadata[target] = meta

    rows: list[dict] = []
    for configuration, values in (
        ("v167_frozen_baseline", baseline_stats),
        ("campaign_risk_rank_v171", risk_stats),
    ):
        row = {"configuration": configuration}
        for name in SEGMENTS:
            row.update(_stats_row(name, values[name]))
        rows.append(row)
    comparison = pd.DataFrame(rows)
    capacity_ok = all(
        risk_stats[name]["initial_signals_per_day"] >= TARGET_INITIAL_PER_DAY
        for name in SEGMENTS
    )
    no_worse = all(
        risk_stats[name][metric] <= baseline_stats[name][metric]
        for name in SEGMENTS
        for metric in ("failed_campaigns", "incomplete_campaigns")
    )
    strict = any(
        risk_stats[name][metric] < baseline_stats[name][metric]
        for name in SEGMENTS
        for metric in ("failed_campaigns", "incomplete_campaigns")
    )
    guard = bool(capacity_ok and no_worse and strict)
    comparison["capacity_ok"] = int(capacity_ok)
    comparison["no_worse"] = int(no_worse)
    comparison["strict_improvement"] = int(strict)
    comparison["promoted"] = comparison["configuration"].eq(
        "campaign_risk_rank_v171" if guard else "v167_frozen_baseline"
    ).astype(int)
    comparison.to_csv(
        RESULTS_DIR / "campaign_risk_comparison_v171.csv",
        index=False,
        encoding="utf-8-sig",
    )
    for name, audit in risk_audits.items():
        audit.insert(0, "configuration", "campaign_risk_rank_v171")
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{name}_v171.csv",
            index=False,
            encoding="utf-8-sig",
        )
    report = [
        "# 战役级五笔失败风险排序探针 V171",
        "",
        "训练目标是固定V167路线的实际五笔全错标签；模型只用更早已完成战役训练。新10m时点内，风险模型只在V93/V166已合格候选之间按预计战役失败风险排序，补仓、等待结算、单槽一单和最多5笔均未改变。",
        f"容量保护：`{capacity_ok}`；失败/未完成不增加：`{no_worse}`；严格改善：`{strict}`；外层保护：`{'PASS' if guard else 'FAIL'}`。",
        "",
        comparison.to_markdown(index=False, floatfmt=".4f"),
        "",
        pd.DataFrame(metadata).T.to_markdown(floatfmt=".4f") if metadata else "",
        "",
        "该探针未通过时不得替换V167；战役失败样本很少，任何只在一段验证改善的风险模型都视为过拟合候选。",
    ]
    (RESULTS_DIR / "REPORT_V171.md").write_text(
        "\n".join(report) + "\n", encoding="utf-8"
    )
    (RESULTS_DIR / "run_metadata_v171.json").write_text(
        json.dumps(
            {
                "risk_features": list(RISK_FEATURES),
                "training_sets": training_sets,
                "max_total_attempts": 5,
                "max_topups": 4,
                "guard": {
                    "capacity_ok": capacity_ok,
                    "no_worse": no_worse,
                    "strict_improvement": strict,
                },
                "training_metadata": metadata,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    print(comparison.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
