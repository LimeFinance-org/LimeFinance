#!/usr/bin/env python3
"""V160: causal market-common-direction residual probe for strict 10m.

This is a single predeclared probe.  It keeps V93's initial thresholds,
BTC/ETH consensus gate, retry route, and strict settlement simulator.  The
only new information is a pooled market row made from the contemporaneous
BTCUSDT and ETHUSDT completed 10m feature vectors.  A 14-day causal HistGB
model predicts the sign of the mean future return, and its probability is
mixed into each V93 row at a fixed 20% weight.

There is no parameter scan in this file: the feature list, rolling window,
model family, and 20% weight are frozen before the four-window audit.  A
candidate is promoted only if both validation halves, the old OOS window,
and the recent independent window preserve capacity and five-loss protection.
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

import rolling_start_optimizer_v35 as v35  # noqa: E402
import sequential_10m_cross_horizon_retry_v156 as v156  # noqa: E402
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v160"
HORIZON = 10
WINDOW_DAYS = 14
STEP_DAYS = 14
BASE_WEIGHT = 0.80
MARKET_WEIGHT = 0.20
ASOF_GUARD_MINUTES = 0
TARGET_INITIAL_PER_DAY = 40.0
SYMBOLS = ("BTCUSDT", "ETHUSDT")

# Fixed before fitting.  These are broad common-state descriptors, not a
# failure-selected feature list.  All are computed from completed bars.
MARKET_FEATURES = (
    "tech_ema_gap_3_8",
    "tech_ema_gap_8_21",
    "tech_macd_hist",
    "tech_return_vol_12",
    "tech_return_vol_48",
    "tech_up_rate_12",
    "buy_imbalance_6",
    "cross_return_mean_6",
    "cross_return_mean_48",
    "tech_bb_pos_24",
)

POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)


def _empty_auxiliary() -> pd.DataFrame:
    return pd.DataFrame(
        columns=[
            "event_time",
            "symbol",
            "horizon_minutes",
            "label",
            "p_up",
            "p_correct",
            "predicted_label",
            "direction",
            "future_return",
        ]
    )


def _market_rows(events: pd.DataFrame) -> pd.DataFrame:
    missing = [feature for feature in MARKET_FEATURES if feature not in events.columns]
    if missing:
        raise RuntimeError(f"market features missing: {missing}")
    frame = events[
        ["event_time", "symbol", "label", "future_return", *MARKET_FEATURES]
    ].copy()
    frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)
    frame = frame[frame["symbol"].isin(SYMBOLS)]
    groups = frame.groupby("event_time", sort=True)
    counts = groups["symbol"].nunique()
    output = groups[[*MARKET_FEATURES, "future_return"]].mean()
    # The market label is defined from the mean future return, while the
    # feature row contains only information available at event_time.
    output["label"] = (output["future_return"] > 0.0).astype(int)
    output = output[counts.eq(len(SYMBOLS))]
    output["symbol"] = "MARKET_COMMON"
    output["horizon_minutes"] = HORIZON
    output["event_time"] = output.index
    output = output.reset_index(drop=True)
    output = output.replace([np.inf, -np.inf], np.nan)
    return output[
        [
            "event_time",
            "symbol",
            "horizon_minutes",
            "label",
            "future_return",
            *MARKET_FEATURES,
        ]
    ].sort_values("event_time")


def _market_predictions(
    market: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
) -> pd.DataFrame:
    parts: list[pd.DataFrame] = []
    cursor = pd.Timestamp(start)
    while cursor < end:
        block_end = min(cursor + pd.Timedelta(days=STEP_DAYS), end)
        label_end = market["event_time"] + pd.Timedelta(minutes=HORIZON)
        train = market[
            market["event_time"].lt(cursor)
            & label_end.le(cursor)
            & market["event_time"].ge(cursor - pd.Timedelta(days=WINDOW_DAYS))
        ].copy()
        evaluation = market[
            market["event_time"].ge(cursor)
            & label_end.le(block_end)
        ].copy()
        if train.empty or evaluation.empty or train["label"].nunique() < 2:
            cursor = block_end
            continue
        model = v62._make_estimator("hist")
        model.fit(train[list(MARKET_FEATURES)], train["label"].astype(int))
        p_up = model.predict_proba(evaluation[list(MARKET_FEATURES)])[:, 1]
        output = evaluation[
            ["event_time", "label", "future_return"]
        ].copy()
        output["p_up_market"] = p_up
        parts.append(output)
        print(
            json.dumps(
                {
                    "status": "market_rolling_fit",
                    "cutoff": cursor.isoformat(),
                    "train_rows": int(len(train)),
                    "evaluation_rows": int(len(evaluation)),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        cursor = block_end
    if not parts:
        raise RuntimeError("no market predictions")
    output = pd.concat(parts, ignore_index=True).sort_values("event_time")
    output["p_up_market"] = output["p_up_market"].astype(float)
    return output.reset_index(drop=True)


def _blend(base: pd.DataFrame, market_predictions: pd.DataFrame) -> pd.DataFrame:
    output = base.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output = output.merge(
        market_predictions[["event_time", "p_up_market"]],
        on="event_time",
        how="inner",
        validate="many_to_one",
    )
    p_up = BASE_WEIGHT * output["p_up__blend_candidate"].astype(float) + MARKET_WEIGHT * output[
        "p_up_market"
    ].astype(float)
    output["p_up__blend_candidate"] = p_up
    output["p_correct__blend_candidate"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label__blend_candidate"] = (p_up >= 0.5).astype(int)
    return output.drop(columns=["p_up_market"]).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _strict_simulate(frame: pd.DataFrame) -> tuple[dict, pd.DataFrame]:
    v156._MAP_CACHE.clear()
    return v156._simulate(
        frame,
        _empty_auxiliary(),
        POLICY,
        0.54,
        "baseline_10m",
        with_routes=True,
    )


def _public(stats: dict) -> dict:
    return {key: value for key, value in stats.items() if key != "audit"}


def _ranges(
    baseline_old: pd.DataFrame,
    split: object,
    recent_manifest: dict,
) -> dict[str, tuple[pd.Timestamp, pd.Timestamp]]:
    return {
        "validation": (split.train_end, split.validation_end),
        "old": (
            split.validation_end,
            baseline_old["event_time"].max() + pd.Timedelta(minutes=10),
        ),
        "recent": (
            pd.Timestamp(recent_manifest["start_time_utc"]),
            pd.Timestamp(recent_manifest["end_time_utc"]),
        ),
    }


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    validation, baseline_old = v92._load_frames()
    recent = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    for frame in (validation, baseline_old, recent):
        frame["event_time"] = pd.to_datetime(frame["event_time"], utc=True)

    print(json.dumps({"status": "build_market_events"}), flush=True)
    events = v94._build_events()
    events["event_time"] = pd.to_datetime(events["event_time"], utc=True)
    market = _market_rows(events)
    # Freeze the split to the original six-month sample.  The independent
    # recent extension must not move the validation boundary relative to V93.
    base_events = events[
        events["event_time"].le(baseline_old["event_time"].max())
    ].copy()
    split = v35.base.make_split(base_events)
    recent_manifest = json.loads(
        (MODULE_DIR / "data_recent" / "manifest_recent.json").read_text(encoding="utf-8")
    )
    ranges = _ranges(baseline_old, split, recent_manifest)
    base_segments = {
        "validation": validation,
        "old": baseline_old,
        "recent": recent,
    }
    candidate_segments: dict[str, pd.DataFrame] = {}
    for segment, (start, end) in ranges.items():
        predictions = _market_predictions(market, start, end)
        candidate = _blend(base_segments[segment], predictions)
        candidate_segments[segment] = candidate
        candidate.to_csv(
            RESULTS_DIR / f"predictions_{segment}_v160.csv",
            index=False,
            encoding="utf-8-sig",
        )

    validation_first, validation_second = v92._split_validation(validation)
    candidate_first, candidate_second = v92._split_validation(candidate_segments["validation"])
    baseline_segments = {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "old": baseline_old,
        "recent": recent,
    }
    candidate_by_segment = {
        "validation_first": candidate_first,
        "validation_second": candidate_second,
        "old": candidate_segments["old"],
        "recent": candidate_segments["recent"],
    }

    candidate_stats: dict[str, dict] = {}
    baseline_stats: dict[str, dict] = {}
    for segment, frame in candidate_by_segment.items():
        stats, audit = _strict_simulate(frame)
        candidate_stats[segment] = stats
        audit.insert(0, "configuration", "market_common_v160")
        audit.to_csv(
            RESULTS_DIR / f"signal_audit_{segment}_v160.csv",
            index=False,
            encoding="utf-8-sig",
        )
        baseline_stats[segment] = _strict_simulate(baseline_segments[segment])[0]

    capacity_ok = all(
        float(candidate_stats[segment]["initial_signals_per_day"]) >= TARGET_INITIAL_PER_DAY
        for segment in ("validation_first", "validation_second", "old", "recent")
    )
    no_worse = all(
        int(candidate_stats[segment]["failed_campaigns"])
        <= int(baseline_stats[segment]["failed_campaigns"])
        and int(candidate_stats[segment]["incomplete_campaigns"])
        <= int(baseline_stats[segment]["incomplete_campaigns"])
        for segment in ("validation_first", "validation_second", "old", "recent")
    )
    strict_improvement = any(
        int(candidate_stats[segment]["failed_campaigns"])
        < int(baseline_stats[segment]["failed_campaigns"])
        for segment in ("validation_first", "validation_second", "old", "recent")
    )
    promoted = "market_common_v160" if capacity_ok and no_worse and strict_improvement else "baseline_v93"

    rows: list[dict] = []
    for segment in ("validation_first", "validation_second", "old", "recent"):
        rows.append(
            {
                "configuration": "market_common_v160",
                "segment": segment,
                **_public(candidate_stats[segment]),
            }
        )
        rows.append(
            {
                "configuration": "baseline_v93",
                "segment": segment,
                **_public(baseline_stats[segment]),
            }
        )
    frontier = pd.DataFrame(rows)
    frontier.to_csv(
        RESULTS_DIR / "market_common_frontier_v160.csv",
        index=False,
        encoding="utf-8-sig",
    )
    report = [
        "# 严格10m市场共同方向残差探针 V160",
        "",
        "固定10个共同状态特征、14天滚动HistGB和20%市场模型权重；V93占80%。不扫描特征、权重、阈值或状态机。",
        "",
        f"外层保护：`{'PASS' if capacity_ok and no_worse and strict_improvement else 'FAIL'}`；实际保留：`{promoted}`。",
        "",
        frontier.to_markdown(index=False, floatfmt=".4f"),
        "",
        "严格执行仍是一槽一单、上一笔结算后才允许下一笔、初始1笔+最多4笔补仓。",
        "",
        "该探针不构成未来五笔内100%命中保证。",
    ]
    (RESULTS_DIR / "REPORT_V160.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v160.json").write_text(
        json.dumps(
            {
                "horizon_minutes": HORIZON,
                "single_order_per_10m_slot": True,
                "wait_for_previous_result": True,
                "max_total_attempts": 5,
                "max_topups": 4,
                "market_features": list(MARKET_FEATURES),
                "window_days": WINDOW_DAYS,
                "market_weight": MARKET_WEIGHT,
                "base_weight": BASE_WEIGHT,
                "capacity_ok": capacity_ok,
                "no_worse": no_worse,
                "strict_improvement": strict_improvement,
                "promoted": promoted,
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
                "promoted": promoted,
                "capacity_ok": capacity_ok,
                "no_worse": no_worse,
                "strict_improvement": strict_improvement,
                "candidate": {key: _public(value) for key, value in candidate_stats.items()},
                "baseline": {key: _public(value) for key, value in baseline_stats.items()},
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
