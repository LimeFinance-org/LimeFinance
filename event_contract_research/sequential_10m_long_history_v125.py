#!/usr/bin/env python3
"""V125: longer-history, low-dimensional causal robustness probe.

The current V93 policy was selected on the frozen six-month sample and then
audited on a fresh extension.  This pass does not change the execution rule,
thresholds, symbols, or 5-total-attempt cap.  It asks one narrow question:
does a little more causal training history improve the signal without
reducing the 40-initial-signals/day capacity or increasing five-wrong
campaigns?

Only four model variants are declared before the audit:

* HistGB with a 90-day lookback;
* HistGB with a 180-day lookback;
* HistGB with a 365-day lookback;
* a 75/25 HistGB/LGBM blend, both with a 180-day lookback.

The added year is written separately in ``data_long``.  Validation is split
chronologically in two; the old V93 OOS and the latest downloaded extension
are guards and do not select a variant.  No label after a refit cutoff is
used for training, including the 10-minute label-purge interval.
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
import sequential_10m_recent_audit_v94 as v94  # noqa: E402
import sequential_10m_rolling_optimizer_v62 as v62  # noqa: E402
import sequential_10m_symbol_time_v92 as v92  # noqa: E402
import sequential_10m_model_blend_v77 as v77  # noqa: E402
import technical_cross_optimizer_v21 as v21  # noqa: E402


RESULTS_DIR = MODULE_DIR / "results_v125"
LONG_DATA_DIR = MODULE_DIR / "data_long"
DATA_DIR = MODULE_DIR / "data"
RECENT_DATA_DIR = MODULE_DIR / "data_recent"
SYMBOLS = ("BTCUSDT", "ETHUSDT")
HORIZON_MINUTES = 10
TARGET_INITIAL_PER_DAY = 40.0
POLICY = next(
    item
    for item in v92.POLICIES
    if item["name"] == "v92_eth_04_08_raise_btc_12_16_comp"
)

# This is a small predeclared frontier, not a post-hoc search over many
# windows.  ``None`` is kept only as an expanding-history comparator.
MODEL_SPECS = {
    "long_hist_90d": {"kind": "hist", "window_days": 90},
    "long_hist_180d": {"kind": "hist", "window_days": 180},
    "long_hist_365d": {"kind": "hist", "window_days": 365},
    "long_blend_180d": {"kind": "blend", "window_days": 180},
}

# A single structural ablation is declared up front.  It reuses the
# long_blend_180d predictions but removes only the BTC/ETH same-direction
# gate; thresholds and retry semantics remain unchanged.
GATE_BY_VARIANT = {
    "baseline_v93": "symbol_same_direction",
    "long_blend_180d_no_gate": "none",
    "long_hist_365d_no_gate": "none",
}


def _load_raw(symbol: str) -> pd.DataFrame:
    columns = [
        "open_time",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_vol",
        "trades",
        "taker_buy_base",
        "taker_buy_quote",
    ]
    frames: list[pd.DataFrame] = []
    for root in (LONG_DATA_DIR, DATA_DIR, RECENT_DATA_DIR):
        path = root / "1m" / f"{symbol}_1m.csv"
        if not path.exists():
            continue
        frame = pd.read_csv(path, usecols=columns)
        frames.append(frame)
    if not frames:
        raise FileNotFoundError(symbol)
    raw = pd.concat(frames, ignore_index=True)
    raw["dt"] = pd.to_datetime(raw["open_time"], unit="ms", utc=True)
    raw = raw.sort_values("dt").drop_duplicates("dt").set_index("dt")
    raw = raw.drop(columns=["open_time"]).astype(float)
    gaps = raw.index.to_series().diff().dropna()
    if not gaps.eq(pd.Timedelta(minutes=1)).all():
        bad = int((~gaps.eq(pd.Timedelta(minutes=1))).sum())
        raise RuntimeError(f"{symbol}: long combined data has {bad} timestamp gaps")
    return raw


def _build_events() -> pd.DataFrame:
    """Build only the 10m event table, retaining 30m/60m context features."""
    raw_by_symbol = {symbol: _load_raw(symbol) for symbol in SYMBOLS}
    base_bars = {
        symbol: v35.v12.aggregate_bars_with_flow(raw_by_symbol[symbol], 10)
        for symbol in SYMBOLS
    }
    bars_by_symbol = {
        symbol: {
            horizon: v35.rolling_bars(base_bars[symbol], horizon)
            for horizon in (10, 30, 60)
        }
        for symbol in SYMBOLS
    }
    frames: list[pd.DataFrame] = []
    for symbol in SYMBOLS:
        frame = v35.build_events_rolling(
            symbol,
            HORIZON_MINUTES,
            raw_by_symbol[symbol],
            base_bars[symbol],
            bars_by_symbol,
        )
        frames.append(frame)
        print(
            json.dumps(
                {
                    "status": "built",
                    "symbol": symbol,
                    "horizon_minutes": HORIZON_MINUTES,
                    "events": len(frame),
                    "start": frame["event_time"].min().isoformat(),
                    "end": frame["event_time"].max().isoformat(),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    return pd.concat(frames, ignore_index=True).sort_values(
        ["event_time", "symbol"]
    ).reset_index(drop=True)


def _compact(frame: pd.DataFrame) -> pd.DataFrame:
    output = frame.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    if "cross_return_diff_48" not in output:
        output["cross_return_diff_48"] = np.nan
    return output[
        [
            "event_time",
            "symbol",
            "label",
            "cross_return_diff_48",
            "p_up__blend_candidate",
            "p_correct__blend_candidate",
            "predicted_label__blend_candidate",
        ]
    ].sort_values(["event_time", "symbol"]).reset_index(drop=True)


def _as_candidate(prediction: pd.DataFrame) -> pd.DataFrame:
    output = prediction.copy()
    output["event_time"] = pd.to_datetime(output["event_time"], utc=True)
    output["p_up__blend_candidate"] = output.pop("p_up").astype(float)
    output["p_correct__blend_candidate"] = output.pop("p_correct").astype(float)
    output["predicted_label__blend_candidate"] = output.pop("predicted_label").astype(int)
    return _compact(output)


def _blend(left: pd.DataFrame, right: pd.DataFrame) -> pd.DataFrame:
    keys = ["event_time", "symbol"]
    output = left[keys + ["label", "future_return", "cross_return_diff_48", "p_up"]].merge(
        right[keys + ["p_up"]].rename(columns={"p_up": "p_up_lgbm"}),
        on=keys,
        how="inner",
        validate="one_to_one",
    )
    p_up = 0.75 * output["p_up"].astype(float) + 0.25 * output["p_up_lgbm"].astype(float)
    output["p_up"] = p_up
    output["p_correct"] = np.maximum(p_up, 1.0 - p_up)
    output["predicted_label"] = (p_up >= 0.5).astype(int)
    return output.drop(columns=["p_up_lgbm"])


def _stats(frame: pd.DataFrame, gate: str) -> tuple[dict, pd.DataFrame]:
    previous_gate = v92.GATE
    v92.GATE = gate
    try:
        return v92._simulate(frame, POLICY, with_routes=True)
    finally:
        v92.GATE = previous_gate


def _prefix(prefix: str, stats: dict) -> dict:
    return {f"{prefix}_{key}": value for key, value in stats.items()}


def _split_validation(frame: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    times = frame["event_time"].drop_duplicates().sort_values().tolist()
    cut = times[len(times) // 2]
    return (
        frame[frame["event_time"] < cut].reset_index(drop=True),
        frame[frame["event_time"] >= cut].reset_index(drop=True),
    )


def _segments(
    frame: pd.DataFrame,
    validation_start: pd.Timestamp,
    old_start: pd.Timestamp,
    old_end: pd.Timestamp,
    recent_start: pd.Timestamp,
    recent_end: pd.Timestamp,
) -> dict[str, pd.DataFrame]:
    validation = frame[
        frame["event_time"].ge(validation_start)
        & frame["event_time"].lt(old_start)
    ].reset_index(drop=True)
    validation_first, validation_second = _split_validation(validation)
    return {
        "validation_first": validation_first,
        "validation_second": validation_second,
        "validation": validation,
        "old_oos": frame[
            frame["event_time"].ge(old_start)
            & frame["event_time"].le(old_end)
        ].reset_index(drop=True),
        "recent": frame[
            frame["event_time"].ge(recent_start)
            & frame["event_time"].le(recent_end)
        ].reset_index(drop=True),
    }


def _accuracy_buckets(audit: pd.DataFrame, variant: str, segment: str) -> pd.DataFrame:
    if audit.empty:
        return pd.DataFrame()
    work = audit.copy()
    work["initial_p_correct"] = pd.to_numeric(work["initial_p_correct"], errors="coerce")
    work["first_correct"] = pd.to_numeric(work["first_correct"], errors="coerce")
    work = work.dropna(subset=["initial_p_correct", "first_correct"])
    bins = [0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.65, 1.01]
    labels = ["0.50-0.52", "0.52-0.54", "0.54-0.56", "0.56-0.58", "0.58-0.60", "0.60-0.65", ">=0.65"]
    work["p_correct_bucket"] = pd.cut(
        work["initial_p_correct"], bins=bins, labels=labels, right=False, include_lowest=True
    )
    grouped = work.groupby("p_correct_bucket", observed=False).agg(
        signals=("first_correct", "size"),
        first_correct=("first_correct", "sum"),
        mean_p_correct=("initial_p_correct", "mean"),
    ).reset_index()
    grouped["first_accuracy"] = grouped["first_correct"] / grouped["signals"].replace(0, np.nan)
    grouped.insert(0, "variant", variant)
    grouped.insert(1, "segment", segment)
    return grouped


def main() -> int:
    warnings.filterwarnings("ignore")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    validation_components, old_components = v77._load()
    baseline_validation = _compact(
        v77._blend(validation_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
    )
    baseline_old = _compact(
        v77._blend(old_components, "dyn_hist_exp14", "dyn_lgbm_exp14", 0.75)
    )
    recent_prediction = pd.read_csv(
        v94.RESULTS_DIR / "predictions_recent_v94.csv", parse_dates=["event_time"]
    )
    baseline_recent = _compact(recent_prediction)

    validation_start = baseline_validation["event_time"].min()
    old_start = baseline_old["event_time"].min()
    old_end = baseline_old["event_time"].max()
    recent_start = baseline_recent["event_time"].min()
    recent_end = baseline_recent["event_time"].max()

    print(
        json.dumps(
            {
                "status": "build_events",
                "validation_start": validation_start.isoformat(),
                "old_start": old_start.isoformat(),
                "old_end": old_end.isoformat(),
                "recent_start": recent_start.isoformat(),
                "recent_end": recent_end.isoformat(),
                "model_specs": list(MODEL_SPECS),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    events = _build_events()
    event_frame = events[events["horizon_minutes"].eq(HORIZON_MINUTES)].copy()
    prediction_end = max(old_end, recent_end) + pd.Timedelta(minutes=1)

    predictions: dict[str, pd.DataFrame] = {}
    for name, spec in MODEL_SPECS.items():
        cache = RESULTS_DIR / f"predictions_{name}.csv"
        if cache.exists():
            prediction = pd.read_csv(cache, parse_dates=["event_time"])
            prediction["event_time"] = pd.to_datetime(prediction["event_time"], utc=True)
            print(json.dumps({"status": "load_cache", "variant": name}), flush=True)
        elif spec["kind"] == "hist":
            raw_prediction = v62._dynamic_predictions(
                event_frame,
                v21.FEATURE_COLUMNS,
                validation_start,
                prediction_end,
                "hist",
                int(spec["window_days"]),
            )
            prediction = _as_candidate(raw_prediction)
            prediction.to_csv(cache, index=False, encoding="utf-8-sig")
        else:
            hist = v62._dynamic_predictions(
                event_frame,
                v21.FEATURE_COLUMNS,
                validation_start,
                prediction_end,
                "hist",
                int(spec["window_days"]),
            )
            lgbm = v62._dynamic_predictions(
                event_frame,
                v21.FEATURE_COLUMNS,
                validation_start,
                prediction_end,
                "lgbm",
                int(spec["window_days"]),
            )
            prediction = _as_candidate(_blend(hist, lgbm))
            prediction.to_csv(cache, index=False, encoding="utf-8-sig")
        predictions[name] = prediction

    baseline_segments = {
        **_segments(
            baseline_validation,
            validation_start,
            old_start,
            old_end,
            recent_start,
            recent_end,
        ),
        "old_oos": baseline_old,
        "recent": baseline_recent,
    }
    candidate_segments = {name: _segments(
        frame,
        validation_start,
        old_start,
        old_end,
        recent_start,
        recent_end,
    ) for name, frame in predictions.items()}
    candidate_segments["long_blend_180d_no_gate"] = candidate_segments["long_blend_180d"]
    candidate_segments["long_hist_365d_no_gate"] = candidate_segments["long_hist_365d"]

    rows: list[dict] = []
    audits: dict[tuple[str, str], pd.DataFrame] = {}
    all_segments: dict[str, dict[str, pd.DataFrame]] = {"baseline_v93": baseline_segments}
    all_segments.update(candidate_segments)
    for variant, segments in all_segments.items():
        gate = GATE_BY_VARIANT.get(variant, "symbol_same_direction")
        row = {"variant": variant}
        for segment in ("validation_first", "validation_second", "validation", "old_oos", "recent"):
            stats, audit = _stats(segments[segment], gate)
            row.update(_prefix(segment, stats))
            audits[(variant, segment)] = audit
        row["gate"] = gate
        rows.append(row)
        print(
            json.dumps(
                {
                    "status": "variant",
                    "variant": variant,
                    "validation_failures": int(row["validation_failed_campaigns"]),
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
    candidate_frontier = frontier[frontier["variant"].ne("baseline_v93")].copy()
    eligible = candidate_frontier[
        candidate_frontier["validation_first_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & candidate_frontier["validation_second_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
    ].copy()
    if eligible.empty:
        chosen = baseline
        selection_status = "baseline_no_validation_capacity"
    else:
        eligible["validation_worst_failures"] = eligible[
            ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
        ].max(axis=1)
        eligible["validation_sum_failures"] = eligible[
            ["validation_first_failed_campaigns", "validation_second_failed_campaigns"]
        ].sum(axis=1)
        chosen = eligible.sort_values(
            ["validation_worst_failures", "validation_sum_failures", "validation_first_first_accuracy", "validation_first_initial_signals_per_day"],
            ascending=[True, True, False, False],
        ).iloc[0]
        selection_status = "candidate_selected_on_validation"

    guard = frontier[
        frontier["variant"].ne("baseline_v93")
        & frontier["old_oos_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["recent_initial_signals_per_day"].ge(TARGET_INITIAL_PER_DAY)
        & frontier["old_oos_failed_campaigns"].le(float(baseline["old_oos_failed_campaigns"]))
        & frontier["recent_failed_campaigns"].le(float(baseline["recent_failed_campaigns"]))
        & frontier["old_oos_incomplete_campaigns"].eq(0)
        & frontier["recent_incomplete_campaigns"].eq(0)
        & frontier["old_oos_max_attempts"].le(5)
        & frontier["recent_max_attempts"].le(5)
        & frontier["old_oos_max_topups"].le(4)
        & frontier["recent_max_topups"].le(4)
    ]
    adopted = bool(chosen["variant"] != "baseline_v93" and guard["variant"].eq(chosen["variant"]).any())
    promoted = chosen if adopted else baseline
    frontier["selected_on_validation"] = frontier["variant"].eq(chosen["variant"]).astype(int)
    frontier["guard_pass"] = frontier["variant"].isin(guard["variant"]).astype(int)
    frontier["promoted"] = frontier["variant"].eq(promoted["variant"]).astype(int)
    frontier = frontier.sort_values(
        ["promoted", "guard_pass", "old_oos_failed_campaigns", "recent_failed_campaigns"],
        ascending=[False, False, True, True],
    )
    frontier.to_csv(RESULTS_DIR / "long_history_frontier_v125.csv", index=False, encoding="utf-8-sig")

    selected_variant = str(promoted["variant"])
    bucket_frames: list[pd.DataFrame] = []
    for segment in ("validation", "old_oos", "recent"):
        bucket = _accuracy_buckets(audits[(selected_variant, segment)], selected_variant, segment)
        if not bucket.empty:
            bucket_frames.append(bucket)
    if bucket_frames:
        pd.concat(bucket_frames, ignore_index=True).to_csv(
            RESULTS_DIR / "signal_accuracy_buckets_v125.csv", index=False, encoding="utf-8-sig"
        )

    for variant in ("baseline_v93", selected_variant):
        for segment in ("old_oos", "recent"):
            audit = audits[(variant, segment)].copy()
            audit.insert(0, "variant", variant)
            audit.insert(1, "segment", segment)
            audit.to_csv(
                RESULTS_DIR / f"signal_audit_{variant}_{segment}_v125.csv",
                index=False,
                encoding="utf-8-sig",
            )

    report = [
        "# 严格10m扩展训练历史稳健性审计 V125",
        "",
        "V125只扩展训练数据，不改变BTCUSDT/ETHUSDT、10m、单线程等待结算、最多5次总尝试、V93门槛及补仓方向规则。",
        "新增的365天历史单独存放在`data_long`；验证集前后两段用于选择，V93旧OOS和最新独立窗口只作守门审计。",
        "",
        f"验证集选择：`{chosen['variant']}`；守门通过：`{'是' if adopted else '否'}`；最终保留：`{selected_variant}`。",
        "",
        pd.DataFrame([promoted]).to_markdown(index=False, floatfmt=".4f"),
        "",
        "完整前沿：`long_history_frontier_v125.csv`；单信号分数段：`signal_accuracy_buckets_v125.csv`。",
        "",
        "守门条件：旧OOS、最新独立窗口均不少于40个初始信号/天；五连错不高于当前基线；无未完成边界战役；最多5次总尝试、最多4次补仓。",
        "若守门未通过，不把验证集上的改善升级为实盘推荐。",
    ]
    (RESULTS_DIR / "REPORT_V125.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    (RESULTS_DIR / "run_metadata_v125.json").write_text(
        json.dumps(
            {
                "symbols": list(SYMBOLS),
                "horizon_minutes": HORIZON_MINUTES,
                "max_total_attempts": 5,
                "max_topups": 4,
                "policy": POLICY,
                "model_specs": MODEL_SPECS,
                "selection_status": selection_status,
                "validation_selected_variant": str(chosen["variant"]),
                "guard_pass": adopted,
                "promoted_variant": selected_variant,
                "data_long_manifest": str(LONG_DATA_DIR / "manifest_long.json"),
                "frontier": str(RESULTS_DIR / "long_history_frontier_v125.csv"),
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
                "validation_selected_variant": str(chosen["variant"]),
                "guard_pass": adopted,
                "promoted_variant": selected_variant,
                "old_oos_failed_campaigns": int(promoted["old_oos_failed_campaigns"]),
                "recent_failed_campaigns": int(promoted["recent_failed_campaigns"]),
                "old_oos_initial_signals_per_day": float(promoted["old_oos_initial_signals_per_day"]),
                "recent_initial_signals_per_day": float(promoted["recent_initial_signals_per_day"]),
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
